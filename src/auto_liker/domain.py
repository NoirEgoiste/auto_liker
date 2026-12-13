from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import math
import re
import unicodedata
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class Platform(str, Enum):
    TELEGRAM = "telegram"
    VK = "vk"
    VK_DATING = "vk_dating"
    TWINBY = "twinby"


class Reaction(str, Enum):
    LIKE = "like"
    DISLIKE = "dislike"


class AdapterError(Exception):
    """The chat cannot continue. The exception text can be shown to the operator."""

    def __init__(self, detail: str = "", *, messages: tuple["Message", ...] = (),
                 incoming_likes: tuple["IncomingLikeProfile", ...] = ()):
        super().__init__(detail)
        self.messages = messages
        self.incoming_likes = incoming_likes


class ManualCheckRequired(AdapterError):
    """The operator must resolve a challenge. No reaction was submitted."""


class RateLimited(AdapterError):
    """The service has imposed a limit. End the session."""


class FeedExhausted(AdapterError):
    """The service explicitly reports no profiles in the selected search."""


class ActionUncertain(AdapterError):
    """A reaction may have been submitted. Repeating it is unsafe."""


class ActionNotSent(AdapterError):
    """The adapter proved that no activation or external action occurred.

    Use only when activation never began or was explicitly blocked before it
    could take effect. Missing confirmation alone does not establish this.
    The session may safely observe the chat again before choosing an action.
    """


@dataclass(frozen=True)
class Message:
    id: str
    text: str
    has_photo: bool = False
    incoming: bool = True
    actionable: bool = False
    sent_at: datetime | None = None
    force_like: bool = False
    # Bot adapters can verify a limit against an actual navigation dispatch.
    # None keeps calendar-based behavior for adapters without that evidence.
    stop_confirmed: bool | None = None
    # Native feeds verify profiles separately from service notifications.
    # Keep bot behavior by default; profile biographies are never notices.
    is_profile: bool = False


@dataclass(frozen=True)
class Continuation:
    id: str
    label: str
    kind: str = "profiles"


@dataclass(frozen=True)
class IncomingLikeProfile:
    id: str
    text: str = ""
    telegram_url: str = ""
    photo_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class Batch:
    messages: tuple[Message, ...]
    card: Message | None
    continuation: Continuation | None = None
    incoming_likes: tuple[IncomingLikeProfile, ...] = ()
    incoming_like_pending: bool = False


@dataclass(frozen=True)
class ButtonInfo:
    label: str
    kind: str
    disabled: bool = False


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


@dataclass(frozen=True)
class Settings:
    match_phrase: str
    like_limit: int | None = None
    excluded_words: tuple[str, ...] = ()
    reaction_delay: float = 3.0
    idle_timeout: float = 120.0
    poll_interval: float = 0.5
    stop_phrase: str = ""
    timezone_name: str = "Europe/Moscow"
    require_bot_phrases: bool = True
    _match_key: str = field(init=False, repr=False)
    _stop_key: str = field(init=False, repr=False)
    _filter: re.Pattern | None = field(init=False, repr=False)
    _timezone: ZoneInfo = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if type(self.require_bot_phrases) is not bool:
            raise ValueError("Параметр require_bot_phrases должен быть True или False.")
        if not isinstance(self.match_phrase, str) or (self.require_bot_phrases and not self.match_phrase.strip()):
            raise ValueError("Задайте непустую фразу входящего уведомления.")
        if self.like_limit is not None and (type(self.like_limit) is not int or self.like_limit < 1):
            raise ValueError("Количество лайков должно быть положительным целым числом.")
        if not isinstance(self.stop_phrase, str):
            raise ValueError("Фраза остановки должна быть строкой.")
        if self.require_bot_phrases and self.like_limit is None and not self.stop_phrase.strip():
            raise ValueError("Задайте фразу остановки или количество лайков.")
        if not isinstance(self.timezone_name, str) or not self.timezone_name.strip():
            raise ValueError("Укажите название часового пояса.")
        try:
            timezone = ZoneInfo(self.timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Не удалось найти указанный часовой пояс.") from exc
        for value in (self.reaction_delay, self.idle_timeout, self.poll_interval):
            if type(value) not in (int, float) or not 0 < value < math.inf:
                raise ValueError("Интервалы ожидания должны быть конечными числами больше нуля.")
        if isinstance(self.excluded_words, str) or not all(
            isinstance(word, str) for word in self.excluded_words
        ):
            raise ValueError("Стоп-слова задаются списком строк.")
        terms = [re.escape(_normalize(word)) for word in self.excluded_words if word.strip()]
        pattern = re.compile(r"(?<!\w)(?:" + "|".join(terms) + r")(?!\w)") if terms else None
        object.__setattr__(self, "_match_key", _normalize(self.match_phrase))
        object.__setattr__(self, "_stop_key", _normalize(self.stop_phrase))
        object.__setattr__(self, "_filter", pattern)
        object.__setattr__(self, "_timezone", timezone)

    def is_match(self, text: str) -> bool:
        return bool(self._match_key and self._match_key in _normalize(text))

    def is_stop(self, text: str) -> bool:
        return bool(self._stop_key and self._stop_key in _normalize(text))

    def is_current_stop(self, message: Message, now: datetime) -> bool:
        if message.is_profile or not message.incoming or not self.is_stop(message.text):
            return False
        if message.stop_confirmed is not None:
            return message.stop_confirmed is True
        sent_at = message.sent_at
        if not isinstance(sent_at, datetime) or sent_at.utcoffset() is None:
            return True
        if not isinstance(now, datetime) or now.utcoffset() is None:
            return True
        return sent_at.astimezone(self._timezone).date() >= now.astimezone(self._timezone).date()

    def reaction_for(self, text: str) -> Reaction:
        if self._filter and self._filter.search(_normalize(text)):
            return Reaction.DISLIKE
        return Reaction.LIKE


class RunStatus(str, Enum):
    COMPLETED = "completed"
    EXHAUSTED = "exhausted"
    IDLE = "idle"
    RATE_LIMITED = "rate_limited"
    UNCERTAIN = "uncertain"
    ERROR = "error"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class RunReport:
    likes: int
    dislikes: int
    matches: int
    status: RunStatus
    detail: str = ""
    incoming_likes: tuple[IncomingLikeProfile, ...] = ()
