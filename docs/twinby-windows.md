# Twinby: Android-эмулятор в Windows

Эмулятор и Appium работают в Windows. Скрипт проекта
`scripts/twinby-windows.ps1` использует отдельный каталог
`%LOCALAPPDATA%\AutoLiker\Twinby` и AVD `AutoLiker_Twinby`.

Скрипт не меняет системный `PATH`, политики PowerShell, компоненты Windows,
правила брандмауэра или существующие AVD. Команды установки и запуска
выполняются только через явно выбранный `-Action`.

## Диагностика

В Windows PowerShell из каталога проекта:

```powershell
.\scripts\twinby-windows.ps1 -Action Inspect
```

Результат содержит пути и версии Node/npm, Java, Android SDK, ADB, эмулятора,
Appium и UiAutomator2, наличие выделенного AVD и состояние WHPX.
Диагностика не читает пароли, аккаунты или содержимое приложения.

Для этой конфигурации используются:

| Компонент | Версия / расположение |
|---|---|
| Node.js | Node 20.x с 20.19, 22.x с 22.12 или 24+; рекомендуется portable Node 24 |
| npm | 10 или новее, рядом с выбранным Node |
| Java | portable JDK 21 в `Twinby\java` |
| Android SDK | `Twinby\android-sdk` |
| Appium | **3.9.1**, локально в `Twinby\appium` |
| UiAutomator2 | **8.7.3**, в отдельном `Twinby\appium-home` |
| AVD | Google Play, Android API 35, x86_64; 2048 MiB RAM при запуске |

Node 20.18.1 не подходит. Можно явно передать portable Node и JDK:

```powershell
.\scripts\twinby-windows.ps1 -Action Inspect `
  -NodeExecutable 'D:\Tools\node-v24\node.exe' -JavaHome 'D:\Tools\jdk-21'
```

Не подставляйте Appium/драйвер `latest`: совместимость проверена для указанной
пары. Её версии проверяются скриптом перед запуском сервера.
[Требования Appium 3.9.1](https://github.com/appium/appium/blob/appium%403.9.1/packages/appium/package.json),
[зависимости UiAutomator2 8.7.3](https://github.com/appium/appium-uiautomator2-driver/blob/v8.7.3/package.json).

## SDK и лицензии

Сначала ознакомьтесь с [условиями Android SDK](https://developer.android.com/studio/terms)
и установите официальные [SDK Command-Line Tools](https://developer.android.com/studio#command-tools).
Java и Node должны находиться в указанных выше каталогах или передаваться флагами.
Компонент Windows Hypervisor Platform может потребовать отдельного включения и
перезагрузки. Скрипт только сообщает его состояние; он не включает компонент и
не перезагружает компьютер.

Только после прочтения и принятия лицензий SDK установите через SDK Manager:

```text
platform-tools
emulator
platforms;android-35
build-tools;35.0.0
system-images;android-35;google_apis_playstore;x86_64
```

SDK Manager предлагает принятие недостающих лицензий интерактивно. Ответы
на эти вопросы скриптом не передаются. `CreateAvd` не скачивает SDK или образы:
если образ отсутствует, выполнение завершится с объяснением.
[SDK Manager](https://developer.android.com/tools/sdkmanager),
[AVD Manager](https://developer.android.com/tools/avdmanager).

## Установка Appium и запуск

```powershell
.\scripts\twinby-windows.ps1 -Action InstallAppium
.\scripts\twinby-windows.ps1 -Action CreateAvd
```

При повторном `CreateAvd` существующий AVD сохраняется. Если AVD Manager спросит
про изменение аппаратного профиля, ответьте в этом окне самостоятельно.

В одном терминале запустите эмулятор:

```powershell
.\scripts\twinby-windows.ps1 -Action StartEmulator
```

Во втором терминале запустите Appium:

```powershell
.\scripts\twinby-windows.ps1 -Action StartServer
```

Сервер доступен только по `http://127.0.0.1:4723`, без insecure-функций и
плагинов. Остановка — `Ctrl+C` в его терминале. Из Python в Windows используйте
этот адрес. Для Python в WSL он подходит только при соответствующем доступе
к Windows localhost, например в mirrored networking. В обычном NAT-режиме
выберите Windows Python; открывать Appium на всех сетевых интерфейсах и
отключать брандмауэр не требуется.

В эмуляторе войдите в Google Play и установите официальный
[Twinby — `com.twinby`](https://play.google.com/store/apps/details?id=com.twinby).
Вход и первоначальную настройку Twinby выполните самостоятельно. Команды
Python для чтения интерфейса приведены в основном README проекта.

## Отдельный Python для Windows

Если проект находится в WSL, запустите клиент Twinby из Windows PowerShell.
Тогда клиент и Appium используют один Windows localhost. Linux-окружение
проекта остаётся отдельным от Windows-окружения.

Из каталога проекта в Windows PowerShell, при наличии Windows Python 3.12 и `uv`:

```powershell
$TwinbyProject = (Get-Location).ProviderPath
$TwinbyTools = Join-Path $env:LOCALAPPDATA 'AutoLiker\Twinby'
$env:UV_PROJECT_ENVIRONMENT = Join-Path $TwinbyTools 'python-env'
$env:UV_CACHE_DIR = Join-Path $TwinbyTools 'uv-cache'
uv sync --project $TwinbyProject --locked --extra twinby --python 3.12 --no-python-downloads
if ($LASTEXITCODE -ne 0) { throw 'Не удалось подготовить Windows Python для Twinby.' }
$TwinbyPython = Join-Path $env:UV_PROJECT_ENVIRONMENT 'Scripts\python.exe'
& $TwinbyPython (Join-Path $TwinbyProject 'run.py') --help
```

В переменных задаются только настройки текущей консоли. `--no-python-downloads`
выбирает уже установленный Python; если подходящего интерпретатора нет,
`uv` сообщит об этом. Не используйте Linux `.venv` с Windows Python.
[Путь окружения uv](https://docs.astral.sh/uv/concepts/projects/config/#project-environment-path).

После запуска Appium, установки Twinby и завершения входа:

```powershell
& $TwinbyPython (Join-Path $TwinbyProject 'run.py') --platform twinby --inspect-ui --inspect-interactive
```

Откройте нужный экран в эмуляторе и нажмите Enter в консоли для сохранения
дерева интерфейса. Повторяйте для ленты, рекламы, мэтча и ограничения;
`q` завершает осмотр. Снимок экрана добавляется только флагом
`--include-screenshot`. Если подключено несколько Android-устройств,
передайте `--android-udid` со значением из `adb devices`.

Если политика PowerShell запрещает запуск `.ps1`, скрипт её не изменяет и
не пытается обойти. Используйте разрешённый вашей политикой способ запуска
локального скрипта; сохраните сообщение об ошибке для диагностики.
