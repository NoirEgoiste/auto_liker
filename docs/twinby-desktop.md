# Android через scrcpy в Docker Desktop

Android и Appium работают в Linux-контейнерах Docker Desktop. Для ручного
управления используется отдельное Windows-окно scrcpy: браузер и VNC
не участвуют в передаче изображения и нажатий.

Docker Desktop должен работать в режиме Linux с WSL 2, а `/dev/kvm` —
быть доступен именно его движку. На этом компьютере это проверено:
группа устройства — `992`, контекст Windows — `desktop-linux`.
Требуется Docker Compose с поддержкой `!override` (2.24.4 или новее).

Сохранённое устройство и ADB-ключи перенесены вместе в тома
`auto-liker-twinby_android_data` и `auto-liker-twinby_adb_keys`.
Резервные копии находятся в `.private/twinby/migration`; исходные тома
старого движка сохраняются отдельно. Эти данные не входят в образы.

Из корня проекта в Windows PowerShell запустите подготовленный стенд:

```powershell
$tools = .\scripts\twinby-desktop.cmd Inspect | ConvertFrom-Json
$docker = $tools.Docker
& $docker --context desktop-linux compose --env-file .private\twinby\docker.env -f compose.twinby.yaml -f compose.twinby.scrcpy.yaml up -d --no-build --wait --wait-timeout 600
```

В `.private/twinby/docker.env` задан `TWINBY_INSPECTION_DIR` — абсолютный
путь Windows к каталогу диагностических файлов. На этом компьютере это
`C:/Users/Noir/AppData/Local/AutoLiker/Twinby/inspection`; каталог создан
с доступом только владельцу. Такой bind не требует WSL-интеграции Debian.
Папка должна существовать до запуска клиента.

Для первой сборки образов на другом компьютере используйте те же файлы
Compose и `--profile tools build` после принятия лицензии SDK.
[Общие требования и SDK](twinby-docker.md).

После загрузки Android откройте его экран:

```powershell
.\scripts\twinby-desktop.cmd Inspect
.\scripts\twinby-desktop.cmd StartView
```

Двойной щелчок по `scripts/twinby-desktop.cmd` тоже открывает экран.
CMD запускает только helper проекта с `ExecutionPolicy Bypass` для своего
дочернего PowerShell-процесса; глобальная политика Windows не меняется.
При разрешённом запуске PS1 можно вызвать `twinby-desktop.ps1` напрямую.

`Inspect` проверяет пути и устройство, затем выводит диагностику. `StartView`
открывает Android и остаётся активным до закрытия окна scrcpy. Обе команды
выбирают контекст `desktop-linux` явно; текущий контекст Docker не меняется.

Файл `compose.twinby.scrcpy.yaml` запускает эмулятор с `-no-window`:
Xvfb, окно Qt, Openbox, VNC и websockify в этом режиме не запускаются.
Порт noVNC заменён на локальный порт ADB. Режим по базовому Compose-файлу
остаётся доступным для Linux/noVNC.

По умолчанию helper использует:

- `%LOCALAPPDATA%\AutoLiker\Twinby\scrcpy\scrcpy-win64-v5.0.1\scrcpy.exe`
  и `adb.exe` рядом с ним;
- отдельную пару ADB-ключей в `%LOCALAPPDATA%\AutoLiker\Twinby\adb-keys`;
- ADB-сервер Windows на локальном порту `5038`;
- Android по адресу `127.0.0.1:5558`, опубликованному только на хосте.

Для другого расположения передайте `-ToolRoot`, `-ScrcpyExecutable`,
`-DockerExecutable` или `-KeyDirectory`. Helper ничего не устанавливает.

Видео передаётся в H.264 с длинной стороной до 1024 пикселей, частотой до
15 кадров/с и битрейтом 2 Мбит/с. Звук отключён. Частоту ограничили, чтобы
снизить нагрузку видеопотока на CPU. Параметры запуска:

```text
--serial=127.0.0.1:5558 --max-size=1024 --max-fps=15
--video-bit-rate=2M --video-codec=h264 --no-audio
```

Через `-MaxFps` можно выбрать от 1 до 60 кадров/с, например оставить
15 или явно вернуть 30:

```powershell
.\scripts\twinby-desktop.cmd StartView -MaxFps 15
.\scripts\twinby-desktop.cmd StartView -MaxFps 30
```

Перед запуском проверяются готовность именно контейнера проекта и локальная
публикация ADB. Если порт `5038` занят другим процессом, helper завершается
с объяснением. Существующие серверы ADB не останавливаются.

Настройки ключей и соединения действуют только в процессе запуска. Глобальные
Windows-ключи, `PATH` и настройки Docker не меняются. При закрытии окна
Android продолжает работать в контейнере.

Для команд из Debian используйте Windows `docker.exe --context desktop-linux`
через WSL interop или вызов Linux CLI с `sudo` и явным endpoint Desktop.
Обычный Linux CLI без интеграции не имеет доступа к сокету Desktop.
Права на сокеты и группы пользователя для этого стенда не менялись.

## Обычный запуск Twinby

В окне scrcpy войдите в Twinby и откройте ленту анкет. Вход и открытие ленты
проверены в реальном приложении; для первого пилота рекомендуется **один лайк**.
При обновлении кода пересоберите образ клиента, затем запустите его в том же
контексте Desktop с обоими файлами Compose:

```powershell
& $docker --context desktop-linux compose --env-file .private\twinby\docker.env -f compose.twinby.yaml -f compose.twinby.scrcpy.yaml --profile tools build client
& $docker --context desktop-linux compose --env-file .private\twinby\docker.env -f compose.twinby.yaml -f compose.twinby.scrcpy.yaml run --rm client --platform twinby --android-udid android:5555 --likes 1
```

Адрес `android:5555` используется клиентом внутри Compose. Для окна scrcpy
сохраняется адрес Windows `127.0.0.1:5558`.

`--likes N` ограничивает число обычных лайков. Повторяемый `--exclude`
задаёт слова или словосочетания в видимом тексте анкеты: совпадение выбирает
обычный дизлайк, который не входит в лимит лайков. Задержка до реакции —
**3 секунды** по умолчанию; её меняет `--delay`. Например, к команде запуска
можно добавить `--exclude "стоп-слово" --exclude "другое словосочетание" --delay 3`.

Используются только точные кнопки `profileFeed-Button-Like` и
`profileFeed-Button-Dislike` текущей анкеты. Суперлайки не используются.
После нажатия программа ждёт подтверждения перехода до **60 секунд**.
Нажатие засчитывается после появления следующей распознанной анкеты с
изменившимися **и текстом, и SHA-256 основного фото**. Подтверждение относится
к смене интерфейса; серверный результат реакции отдельно не проверяется.

Счётчики отчёта **«Лайков подтверждено»** и **«Дизлайков подтверждено»**
учитывают только реакции с такой подтверждённой сменой анкеты. При
неоднозначном результате (`uncertain`) последнее нажатие в счётчики не
включается, а сеанс завершается без повторного нажатия. Во время сеанса
не переключайте анкеты вручную.

Экран **«You've seen everyone nearby»** означает, что доступные анкеты при
выбранных радиусе и фильтрах закончились. После распознавания программа
сразу завершает просмотр со статусом `exhausted` и отчётом **«Доступные анкеты
закончились.»**, без ожидания `--idle-timeout`. Радиус и фильтры сохраняются;
для продолжения измените их вручную и запустите новый сеанс. По этому экрану
дневной лимит лайков определить нельзя.

Если экран окончания анкет появился после нажатия, а следующая анкета не
была подтверждена, результат реакции остаётся `uncertain`. Исчезновение
последней карточки само по себе не увеличивает счётчик лайков.

Неизвестное окно разбирается вручную в Android. Экраны мэтча и лимита ещё
не изучены. `--match-phrase` и `--stop-phrase` работают только с явно
заданными фразами Twinby; ботовые `MATCH_PHRASE` и `STOP_PHRASE` не применяются.

Для отпечатков фото обычный запуск автоматически получает PNG в памяти
(`capture_images=True`), без записи изображений на диск. Осмотр интерфейса
остаётся отдельным режимом:

```powershell
& $docker --context desktop-linux compose --env-file .private\twinby\docker.env -f compose.twinby.yaml -f compose.twinby.scrcpy.yaml run --rm client --platform twinby --android-udid android:5555 --inspect-ui --inspect-interactive
```

Enter сохраняет XML/JSON в подготовленный каталог диагностики, `q` завершает
осмотр. Для записи снимков на диск явно добавьте `--include-screenshot`;
они содержат текущий экран Android. Значения полей ввода скрываются в XML/JSON.

## Остановка

Остановка с сохранением устройства:

```powershell
& $docker --context desktop-linux compose --env-file .private\twinby\docker.env -f compose.twinby.yaml -f compose.twinby.scrcpy.yaml stop
```

Если само приложение Android перестало отвечать, замена VNC на scrcpy не
устранит причину зависания: проверьте журналы Android и загрузку хоста.

Если перед реакцией появляется системное окно **«System UI isn't responding»**,
обработка анкет приостанавливается для ручного действия. В окне scrcpy
нажмите **Wait**, дождитесь восстановления Twinby и нажмите Enter в консоли
клиента для продолжения. Если такие зависания (ANR) повторяются, проверьте
свободную память, загрузку хоста и журналы Android.
