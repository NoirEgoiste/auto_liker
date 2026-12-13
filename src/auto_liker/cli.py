import argparse
import asyncio
import os
import sys
import unicodedata
from collections.abc import Sequence
from pathlib import Path

from playwright.async_api import Error as BrowserError

from .application import run_session
from .browser import open_session
from .config import (
    DEFAULT_TG_CHAT, DEFAULT_VK_CHAT, IS_PREMIUM, MATCH_PHRASE, STOP_PHRASE,
    TIMEZONE_NAME, VK_DATING_MATCH_PHRASE,
)
from .console import ask, configure_console
from .domain import AdapterError, ManualCheckRequired, Platform, RunReport, RunStatus, Settings


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Обработать анкеты в Telegram, VK, VK Dating или Twinby Android.")
    parser.add_argument("--platform", choices=[platform.value for platform in Platform],
                        help="площадка (без параметра появится меню выбора)")
    parser.add_argument("--chat", metavar="URL",
                        help="другой бот или диалог VK/TG (по умолчанию Дайвинчик)")
    parser.add_argument("--inspect-buttons", action="store_true",
                        help="прочитать доступные кнопки выбранной площадки без реакций")
    parser.add_argument("--inspect-ui", action="store_true",
                        help="Twinby: сохранить дерево текущего экрана Android для настройки кнопок")
    parser.add_argument("--inspect-interactive", action="store_true",
                        help="Twinby: с --inspect-ui сохранять экраны по Enter в одной Android-сессии; q — выход")
    parser.add_argument("--include-screenshot", action="store_true",
                        help="добавить снимок экрана к --inspect-ui (может содержать личные данные)")
    parser.add_argument("--appium-url", default=os.environ.get("APPIUM_SERVER_URL", "http://127.0.0.1:4723"),
                        help="Twinby: адрес локального Appium (по умолчанию APPIUM_SERVER_URL или http://127.0.0.1:4723)")
    parser.add_argument("--android-udid", help="Twinby: идентификатор устройства из adb devices")
    premium = parser.add_mutually_exclusive_group()
    premium.add_argument("--is-premium", action="store_true", dest="is_premium",
                         help="кнопки TG-бота с премиумом (пока только чтение)")
    premium.add_argument("--no-premium", action="store_false", dest="is_premium",
                         help="кнопки TG-бота без премиума")
    parser.set_defaults(is_premium=IS_PREMIUM)
    parser.add_argument("--match-phrase",
                        help="фраза уведомления: MATCH_PHRASE для бота, VK_DATING_MATCH_PHRASE для Dating; Twinby — явно")
    parser.add_argument("--likes", type=int,
                        help="дополнительное ограничение числа лайков (по умолчанию отсутствует)")
    parser.add_argument("--stop-phrase",
                        help="фраза остановки в сообщении бота (по умолчанию STOP_PHRASE)")
    parser.add_argument("--timezone", default=TIMEZONE_NAME,
                        help=f"часовой пояс для даты лимита (по умолчанию {TIMEZONE_NAME})")
    parser.add_argument("--exclude", action="append", default=[], metavar="СЛОВО",
                        help="стоп-слово или словосочетание, параметр можно повторять")
    parser.add_argument("--like-label", default="❤️", help="текст кнопки лайка бота VK/TG (по умолчанию ❤️)")
    parser.add_argument("--dislike-label", default="👎", help="текст кнопки дизлайка бота VK/TG (по умолчанию 👎)")
    parser.add_argument("--delay", type=float, default=3, help="пауза в секундах до реакции (по умолчанию 3)")
    parser.add_argument("--idle-timeout", type=float, default=120,
                        help="сколько секунд ждать следующую анкету (по умолчанию 120)")
    return parser.parse_args(argv)


async def manual_check(reason: str) -> None:
    print(reason or "Площадка запросила проверку.")
    try:
        await ask("Пройдите проверку в браузере, затем нажмите Enter здесь. ")
    except EOFError as exc:
        raise AdapterError("Ручное подтверждение прервано.") from exc


def show_report(report: RunReport, *, include_notifications: bool = True) -> int:
    descriptions = {
        RunStatus.COMPLETED: "Достигнуто заданное количество лайков.",
        RunStatus.EXHAUSTED: "Доступные анкеты закончились.",
        RunStatus.IDLE: "Истекло время ожидания следующей анкеты.",
        RunStatus.RATE_LIMITED: "Площадка установила ограничение.",
        RunStatus.UNCERTAIN: "Результат последнего нажатия не подтверждён.",
        RunStatus.ERROR: "Обработка диалога остановлена из-за ошибки.",
        RunStatus.INTERRUPTED: "Сеанс остановлен пользователем.",
    }
    print("Работа завершена.", descriptions[report.status])
    if report.detail:
        print(report.detail)
    print(f"Лайков подтверждено: {report.likes}")
    print(f"Дизлайков подтверждено: {report.dislikes}")
    if report.status is RunStatus.UNCERTAIN:
        print("Последнее нажатие в счётчики не включено. Его результат неизвестен.")
    if include_notifications:
        print(f"Входящих уведомлений по фразе: {report.matches}")
    if report.incoming_likes:
        print(f"Сохранено анкет с входящей симпатией: {len(report.incoming_likes)}")
        for index, profile in enumerate(report.incoming_likes, start=1):
            first_line = profile.text.splitlines()[0] if profile.text else "Анкета"
            label = "".join(char for char in first_line if char.isprintable()).strip()
            print(f"Симпатия {index}: {label or 'Анкета'}")
            print(f"Telegram: {profile.telegram_url or 'ссылка пока не предоставлена ботом'}")
            if profile.photo_paths:
                for path in profile.photo_paths:
                    print(f"Фото: {path}")
            else:
                print("Фото: пока недоступно")
    if report.status is RunStatus.INTERRUPTED:
        return 130
    return 0 if report.status in (RunStatus.COMPLETED, RunStatus.EXHAUSTED) else 1


async def execute_twinby(args: argparse.Namespace) -> int:
    """Compose native Android infrastructure with the shared application loop."""
    if args.chat is not None:
        raise ValueError("--chat доступен только для ботов VK и Telegram; Twinby использует Android-приложение.")
    inspecting = args.inspect_buttons or args.inspect_ui
    phrase = "" if args.match_phrase is None else args.match_phrase
    stop_phrase = "" if args.stop_phrase is None else args.stop_phrase
    run_settings = None if inspecting else Settings(
        match_phrase=phrase, stop_phrase=stop_phrase, like_limit=args.likes,
        excluded_words=tuple(args.exclude), reaction_delay=args.delay,
        idle_timeout=args.idle_timeout, timezone_name=args.timezone, require_bot_phrases=False,
    )
    from .android import AndroidSettings, open_android_session

    settings = AndroidSettings(server_url=args.appium_url, udid=args.android_udid,
                               **({"capture_images": True} if not inspecting else {}))
    async with open_android_session(settings) as android:
        await android.activate_app()
        print("Twinby открыт на Android. Вход и первичная настройка выполняются вручную в эмуляторе или на телефоне.")
        if not inspecting:
            from .adapters.twinby import TwinbyAdapter

            async def android_manual_check(reason: str) -> None:
                print(reason or "Twinby запросил ручное действие.")
                try:
                    await ask("Разберите окно в приложении Android, откройте ленту анкет и нажмите Enter здесь. ")
                except EOFError as exc:
                    raise AdapterError("Ручное подтверждение Twinby прервано.") from exc

            adapter = TwinbyAdapter(android, match_phrase=phrase, stop_phrase=stop_phrase)
            if run_settings.like_limit is None:
                print("Обрабатываю ленту Twinby. Ctrl+C останавливает сеанс.")
            else:
                print(f"Цель — {run_settings.like_limit} лайк(ов). Ctrl+C останавливает сеанс.")
            print("Неизвестные окна требуют ручного разбора. Используется обычный лайк.")
            report = await run_session(adapter, run_settings, on_manual_check=android_manual_check)
            result = show_report(report, include_notifications=False)
            if phrase.strip():
                print(f"Взаимных симпатий по заданной фразе: {report.matches}")
            return result

        async def inspect_screen() -> int:
            if args.inspect_buttons:
                buttons = await android.inspect_buttons()
                for button in buttons:
                    state = "недоступна" if button.disabled else "доступна"
                    print(f"{button.label} | {button.kind} | {state}")
                print(f"Прочитано кнопок: {len(buttons)}")
                if not buttons and not args.inspect_ui:
                    return 1
            if args.inspect_ui:
                project = Path(__file__).resolve().parents[2]
                root = project if (project / "pyproject.toml").is_file() else Path.cwd()
                artifacts = await android.capture_inspection(root / ".private" / "twinby" / "inspection",
                                                            include_screenshot=args.include_screenshot)
                print(f"Дерево экрана: {artifacts.xml_path}")
                print(f"Элементы интерфейса: {artifacts.nodes_path}")
                if artifacts.screenshot_path is not None:
                    print(f"Снимок экрана: {artifacts.screenshot_path}")
            return 0

        if not args.inspect_interactive:
            return await inspect_screen()
        print("Откройте нужный экран Twinby вручную. Enter сохраняет текущий экран, q завершает осмотр.")
        while True:
            try:
                command = (await ask("Enter — сохранить экран, q — выйти: ")).strip().casefold()
            except EOFError:
                return 0
            if command == "q":
                return 0
            if command:
                print("Нажмите Enter для сохранения экрана или введите q для выхода.")
                continue
            await inspect_screen()


async def execute(args: argparse.Namespace) -> int:
    if type(args.is_premium) is not bool:
        raise ValueError("IS_PREMIUM должен быть True или False.")
    choice = args.platform
    if choice is None:
        choice = (await ask("Выберите площадку (1 — Telegram, 2 — VK, 3 — VK Dating, 4 — Twinby): ")).lower()
        choice = {"1": "telegram", "2": "vk", "3": "vk_dating", "4": "twinby"}.get(choice, choice)
    try:
        platform = Platform(choice)
    except ValueError as exc:
        raise ValueError("Выберите Telegram, VK, VK Dating или Twinby.") from exc
    if args.inspect_interactive and (platform is not Platform.TWINBY or not args.inspect_ui):
        raise ValueError("--inspect-interactive доступен только для Twinby вместе с --inspect-ui.")
    if args.include_screenshot and not args.inspect_ui:
        raise ValueError("--include-screenshot используется только вместе с --inspect-ui для Twinby.")
    if platform is Platform.TWINBY:
        return await execute_twinby(args)
    if args.inspect_ui or args.include_screenshot or args.android_udid is not None:
        raise ValueError("Параметры Android и --inspect-ui доступны только для Twinby.")
    dating = platform is Platform.VK_DATING
    if args.chat is not None:
        if dating:
            raise ValueError("--chat доступен только для ботов VK и Telegram; VK Dating использует https://vk.ru/dating.")
        if not args.chat.strip():
            raise ValueError("--chat должен содержать непустую ссылку на бота или диалог.")
    phrase = (VK_DATING_MATCH_PHRASE if dating else MATCH_PHRASE) if args.match_phrase is None else args.match_phrase
    stop_phrase = ("" if dating else STOP_PHRASE) if args.stop_phrase is None else args.stop_phrase
    if not args.inspect_buttons and not dating and not phrase.strip():
        raise ValueError("Укажите фразу мэтча в MATCH_PHRASE или через --match-phrase.")
    settings = None
    if not args.inspect_buttons:
        settings = Settings(match_phrase=phrase, like_limit=args.likes, excluded_words=tuple(args.exclude),
                            reaction_delay=args.delay, idle_timeout=args.idle_timeout,
                            stop_phrase=stop_phrase, timezone_name=args.timezone,
                            require_bot_phrases=not dating)
    def button_label(value: str) -> str:
        text = unicodedata.normalize("NFKC", value).replace("\ufe0e", "").replace("\ufe0f", "")
        return " ".join(text.split())

    like, dislike = ("❤️", "👎") if dating else (button_label(args.like_label), button_label(args.dislike_label))
    if not like or not dislike or like == dislike:
        raise ValueError("Подписи кнопок лайка и дизлайка должны быть непустыми и различаться.")
    if platform is Platform.TELEGRAM and args.is_premium and not args.inspect_buttons:
        raise ValueError("Клавиатура бота с Premium пока не поддержана. "
                         "Доступно чтение кнопок через --inspect-buttons.")
    async with open_session(platform, like, dislike, phrase, stop_phrase=stop_phrase,
                            timezone_name=args.timezone, is_premium=args.is_premium) as messenger:
        print("Ожидаю вход. Если нужна авторизация, QR-код со страницы сервиса появится в консоли. "
              "Дополнительный пароль и коды вводятся в открывшемся браузере.")
        try:
            await messenger.login()
        except ManualCheckRequired as exc:
            await manual_check(str(exc))
            await messenger.confirm_manual_check()
        if dating:
            link = "https://vk.ru/dating"
            print("Открываю VK Dating.")
        else:
            link = args.chat.strip() if args.chat is not None else (
                DEFAULT_VK_CHAT if platform is Platform.VK else DEFAULT_TG_CHAT)
            print(f"Открываю диалог: {link}. При первом посещении запустите бота и откройте показ анкет.")
        try:
            await messenger.open_chat(link)
        except ManualCheckRequired as exc:
            await manual_check(str(exc))
            await messenger.confirm_manual_check()
        if args.inspect_buttons:
            buttons = await messenger.inspect_buttons()
            if not buttons:
                print("Видимых кнопок VK Dating не найдено." if dating else
                      "Видимых кнопок бота в текущем диалоге не найдено.")
                return 1
            for button in buttons:
                state = "недоступна" if button.disabled else "доступна"
                print(f"{button.label} | {button.kind} | {state}")
            print(f"Прочитано кнопок: {len(buttons)}")
            return 0
        if settings.like_limit is None:
            if dating:
                print("Работаю до ограничения VK Dating или окончания доступных анкет. "
                      "Остановить сеанс можно через Ctrl+C.")
            else:
                print(f"Работаю до сообщения с фразой «{settings.stop_phrase}». "
                      "Остановить сеанс можно через Ctrl+C.")
        else:
            print(f"Цель — {settings.like_limit} лайк(ов). Остановить сеанс можно через Ctrl+C.")
        report = await run_session(messenger, settings, on_manual_check=manual_check)
        result = show_report(report, include_notifications=not dating)
        if dating:
            print(f"Взаимных симпатий: {report.matches}")
        return result


def main(argv: Sequence[str] | None = None) -> int:
    configure_console()
    args = parse_args(argv)
    try:
        return asyncio.run(execute(args))
    except (EOFError, KeyboardInterrupt):
        print("\nРабота завершена пользователем.", file=sys.stderr)
        return 130
    except (AdapterError, ValueError, OSError) as exc:
        print(f"Работа завершена. {exc}", file=sys.stderr)
        return 2
    except BrowserError:
        print("Работа завершена. Проверьте соединение и открытое окно мессенджера.", file=sys.stderr)
        return 2
