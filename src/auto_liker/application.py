import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Protocol

from .domain import (
    ActionNotSent, ActionUncertain, AdapterError, Batch, FeedExhausted, IncomingLikeProfile, ManualCheckRequired, RateLimited,
    Reaction, RunReport, RunStatus, Settings,
)


class ChatPort(Protocol):
    async def poll(self) -> Batch: ...

    async def react(self, message_id: str, reaction: Reaction) -> None: ...

    async def advance(self, continuation_id: str, label: str) -> None: ...

    async def confirm_manual_check(self) -> None: ...


async def run_session(
    port: ChatPort,
    settings: Settings,
    *,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_manual_check: Callable[[str], Awaitable[None]] | None = None,
) -> RunReport:
    likes = dislikes = 0
    notifications: set[str] = set()
    incoming_likes: dict[str, IncomingLikeProfile] = {}
    reacted: set[str] = set()
    continued: set[str] = set()
    waiting_since = clock()
    pending_action = None
    first_seen = waiting_since
    sending = False
    sending_continuation = False
    unsent_attempts = 0
    stop_seen = False

    def stop_detail() -> str:
        return f"Получено сообщение с фразой «{settings.stop_phrase}». Работа остановлена."

    def report(status: RunStatus, detail: str = "") -> RunReport:
        if status is RunStatus.RATE_LIMITED and stop_seen:
            detail = stop_detail()
        return RunReport(likes, dislikes, len(notifications), status, detail,
                         tuple(incoming_likes.values()))

    def record_profiles(profiles) -> None:
        for profile in profiles:
            if not profile.id:
                continue
            previous = incoming_likes.get(profile.id)
            paths = (previous.photo_paths if previous else ()) + profile.photo_paths
            incoming_likes[profile.id] = IncomingLikeProfile(
                profile.id,
                (previous.text if previous else "") or profile.text,
                (previous.telegram_url if previous else "") or profile.telegram_url,
                tuple(dict.fromkeys(path for path in paths if path)),
            )

    def record(messages) -> None:
        nonlocal stop_seen
        now = wall_clock()
        for message in messages:
            if message.incoming and not message.is_profile:
                if message.id and settings.is_match(message.text):
                    notifications.add(message.id)
                if settings.is_current_stop(message, now):
                    stop_seen = True

    def record_error(error: BaseException | None) -> None:
        seen: set[int] = set()
        for _ in range(8):
            if error is None or id(error) in seen:
                break
            seen.add(id(error))
            record(getattr(error, "messages", ()) or ())
            record_profiles(getattr(error, "incoming_likes", ()) or ())
            # asyncio.wait_for wraps a cancelled poll in TimeoutError. Keep the
            # data read before that cancellation, including through adapter wrappers.
            error = error.__cause__ or error.__context__

    async def observe() -> Batch:
        nonlocal stop_seen
        batch = await port.poll()
        record(batch.messages)
        record_profiles(batch.incoming_likes)
        if batch.card and settings.is_current_stop(batch.card, wall_clock()):
            stop_seen = True
        return batch

    async def drain_notifications(detail: str) -> str:
        try:
            await asyncio.wait_for(observe(), timeout=min(settings.idle_timeout, 2.0))
        except (Exception, asyncio.CancelledError, KeyboardInterrupt) as exc:
            record_error(exc)
            detail += " Не удалось дочитать последние уведомления."
        return detail.strip()

    try:
        while True:
            try:
                # Read events delivered during the last click before reporting.
                batch = await observe()
                if stop_seen:
                    return report(RunStatus.RATE_LIMITED)
                now = clock()
                at_like_limit = settings.like_limit is not None and likes >= settings.like_limit
                continuation = batch.continuation
                card = None if continuation else batch.card
                continuation_ready = bool(continuation and continuation.id and continuation.label
                                          and continuation.id not in continued)
                card_ready = bool(card and card.id and card.incoming and card.actionable
                                  and card.id not in reacted and (card.is_profile or (
                                      not settings.is_match(card.text) and not settings.is_stop(card.text))))
                if at_like_limit:
                    # Finish read-only collection and reveal navigation already in progress,
                    # but never exceed the operator's reaction budget.
                    if (not batch.incoming_like_pending or card_ready
                            or (continuation and continuation.kind != "incoming_likes")):
                        return report(RunStatus.COMPLETED)
                    card_ready = False
                if continuation_ready or card_ready:
                    waiting_since = now
                    action_key = (("continuation", continuation.id) if continuation_ready
                                  else ("reaction", card.id))
                    if pending_action != action_key:
                        pending_action = action_key
                        first_seen = now
                    remaining = settings.reaction_delay - (now - first_seen)
                    if remaining <= 0:
                        sending = True
                        sending_continuation = continuation_ready
                        if continuation_ready:
                            await port.advance(continuation.id, continuation.label)
                            continued.add(continuation.id)
                        else:
                            reaction = Reaction.LIKE if card.force_like else settings.reaction_for(card.text)
                            await port.react(card.id, reaction)
                            reacted.add(card.id)
                            if reaction is Reaction.LIKE:
                                likes += 1
                            else:
                                dislikes += 1
                        sending = False
                        unsent_attempts = 0
                        waiting_since = clock()
                        continue
                else:
                    pending_action = None
                    remaining = settings.idle_timeout - (now - waiting_since)
                    if remaining <= 0:
                        return report(RunStatus.COMPLETED if at_like_limit else RunStatus.IDLE)
                await sleep(min(settings.poll_interval, remaining))
            except ActionNotSent as exc:
                sending = False
                record_error(exc)
                if stop_seen:
                    return report(RunStatus.RATE_LIMITED)
                unsent_attempts += 1
                if unsent_attempts >= 3:
                    return report(RunStatus.ERROR,
                                  f"Действие не отправлено после 3 попыток синхронизации: {exc}")
                pending_action = None
                waiting_since = clock()
                await sleep(settings.poll_interval)
            except ManualCheckRequired as exc:
                sending = False
                record_error(exc)
                if stop_seen:
                    return report(RunStatus.RATE_LIMITED)
                if on_manual_check:
                    await on_manual_check(str(exc))
                await port.confirm_manual_check()
                pending_action = None
                waiting_since = clock()
    except FeedExhausted as exc:
        record_error(exc)
        return report(RunStatus.EXHAUSTED, str(exc))
    except RateLimited as exc:
        record_error(exc)
        return report(RunStatus.RATE_LIMITED, str(exc))
    except ActionUncertain as exc:
        record_error(exc)
        detail = str(exc)
    except AdapterError as exc:
        record_error(exc)
        if stop_seen:
            return report(RunStatus.RATE_LIMITED)
        return report(RunStatus.ERROR, str(exc))
    except (asyncio.CancelledError, KeyboardInterrupt) as exc:
        record_error(exc)
        detail = ""
        if sending:
            detail = ("Подтверждение последнего перехода не получено." if sending_continuation
                      else "Подтверждение последней реакции не получено.")
            detail = await drain_notifications(detail)
        return report(RunStatus.INTERRUPTED, detail)
    except Exception as exc:
        record_error(exc)
        # Browser errors can include message text and account URLs.
        detail = f"Ошибка при обращении к диалогу ({type(exc).__name__})."
        if not sending:
            return report(RunStatus.ERROR, detail)

    # After an uncertain click only read notifications. Never send another reaction.
    detail = await drain_notifications(detail)
    if stop_seen:
        detail = f"{detail} {stop_detail()}".strip()
    return report(RunStatus.UNCERTAIN, detail)
