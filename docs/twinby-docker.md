# Twinby в Docker на Linux с KVM

Для Windows с Docker Desktop используйте [запуск через scrcpy](twinby-desktop.md).
Он открывает отдельное окно Android и передаёт нажатия без VNC. Инструкция
ниже описывает отдельный Docker Engine в Linux и резервный вариант noVNC.

Стенд содержит три сервиса: Android 15 с Google Play, Appium и Python-клиент.
Android доступен в браузере через noVNC. Аккаунты и состояние устройства
сохраняются в томе `android_data`, отдельная пара ADB-ключей — в `adb_keys`.

Клиент поддерживает обычный запуск ленты Twinby с лайками и дизлайками,
а также отдельный режим чтения кнопок и сбора экранов. Вход и открытие
ленты проверены в реальном приложении; первый пилот рекомендуется
ограничить одним лайком.

## Требования

- Linux x86_64 с работающим `/dev/kvm`, Docker Engine и Docker Compose.
- Для Debian WSL команды выполняются внутри дистрибутива Linux.
- Для Android выделено 2560 MiB гостевой RAM; QEMU и графике нужна
  дополнительная память. Контейнер Android ограничен 4 GiB. Проверяйте
  свободную память перед первым запуском.
- Эмулятору выделены четыре виртуальных CPU; для стенда нужен хост с
  достаточным запасом процессорных ресурсов.
- Принятые [условия Android SDK](https://developer.android.com/studio/terms).

Docker Engine устанавливается по [официальной инструкции Debian](https://docs.docker.com/engine/install/debian/).
В примерах команды Docker выполняются через `sudo`; добавление пользователя
в группу `docker` не требуется.

Само наличие Windows или WSL не гарантирует доступность ускорения. Нужен
реальный `/dev/kvm` в Linux, где работает Docker Engine. Стенд проверяет
ускорение и завершает запуск с объяснением, если KVM не работает. Программная
эмуляция CPU автоматически не включается.
[Требования контейнера Android](https://github.com/google/android-emulator-container-scripts#requirements).

### Память WSL

При первом запуске эмулятор 37.3.10 поднял объём гостевой памяти с 2048 до
2560 MiB. При лимите WSL около 4 GiB, одновременно работающих приложениях
и заполненном swap загрузка завершилась аварийно. Уменьшение только
`MEMORY_MIB` не устраняет ограничение этого эмулятора.

Для такого стенда подготовлен вариант `%USERPROFILE%\.wslconfig`:

```ini
[wsl2]
memory=6GB
swap=4GB
```

Это общие лимиты WSL, поэтому изменение согласуется с владельцем компьютера.
Оно применяется после перезапуска WSL. Сохраните работу и закройте Linux-приложения;
пользователь затем выполняет `wsl --shutdown` из Windows PowerShell и снова
открывает Debian. Проект автоматически WSL или Windows не перезапускает.

## Сборка и запуск

Из корня проекта в Linux, после принятия лицензии Android SDK:

```bash
umask 077
mkdir -p .private/twinby/inspection
printf 'KVM_GID=%s\nACCEPT_ANDROID_SDK_LICENSES=yes\n' "$(stat -c '%g' /dev/kvm)" > .private/twinby/docker.env
sudo docker compose --env-file .private/twinby/docker.env -f compose.twinby.yaml config --quiet
sudo docker compose --env-file .private/twinby/docker.env -f compose.twinby.yaml --profile tools build
sudo docker compose --env-file .private/twinby/docker.env -f compose.twinby.yaml up -d --no-build --wait --wait-timeout 600
```

Флаг `ACCEPT_ANDROID_SDK_LICENSES=yes` — явное подтверждение оператора.
Без него образы с SDK не собираются. Устанавливаются только нужные пакеты
SDK и их лицензии. Браузерные профили VK/TG и каталог `.private` исключены
из контекста сборки.

Откройте [экран Android](http://127.0.0.1:6080/vnc.html?autoconnect=true&resize=scale).
Войдите в Google Play, установите официальный Twinby (`com.twinby`), затем
войдите в Twinby и завершите настройку профиля вручную.

Снаружи доступен только интерфейс Android на `127.0.0.1:6080`. Appium и ADB
работают внутри сети Compose. Контейнеры запускаются без `privileged` и
без подключения Docker socket. Эмулятору передаётся только `/dev/kvm`.

У сети проекта включён IPv6. В эмуляторе 37.3.10 виртуальный модем
подключается через `::1`, а QEMU использует `AI_ADDRCONFIG`: одного адреса
loopback недостаточно. IPv6-адрес контейнера устраняет ошибку
`Unable to connect character device modem`. Docker самостоятельно выделяет
частную IPv6-подсеть; настройки сетевого стека хоста менять не требуется.
[Настройка сети Compose](https://docs.docker.com/reference/compose-file/networks/#enable_ipv6),
[выделение IPv6-подсети](https://docs.docker.com/engine/daemon/ipv6/#dynamic-ipv6-subnet-allocation).

## Обычный запуск Twinby

После входа вручную откройте ленту анкет. При обновлении кода пересоберите
образ клиента. Для первого пилота задайте один лайк:

```bash
sudo docker compose --env-file .private/twinby/docker.env -f compose.twinby.yaml --profile tools build client
sudo docker compose --env-file .private/twinby/docker.env -f compose.twinby.yaml run --rm client --platform twinby --android-udid android:5555 --likes 1
```

Явные параметры заменяют стандартную команду осмотра сервиса `client`.
`--likes N` ограничивает число обычных лайков. `--exclude` можно повторять:
совпадение со словом или словосочетанием в видимом тексте анкеты выбирает
обычный дизлайк. Дизлайки не входят в лимит лайков. Задержка до реакции
по умолчанию — **3 секунды**, её задаёт `--delay`. Пример с фильтрами:

```bash
sudo docker compose --env-file .private/twinby/docker.env -f compose.twinby.yaml run --rm client --platform twinby --android-udid android:5555 --likes 1 --exclude "стоп-слово" --exclude "другое словосочетание" --delay 3
```

Адаптер выбирает только точные кнопки обычного лайка `profileFeed-Button-Like`
и дизлайка `profileFeed-Button-Dislike` текущей анкеты. Суперлайки не используются.
После нажатия программа ждёт подтверждения перехода до **60 секунд**.
Нажатие засчитывается, когда следующая распознанная анкета имеет
изменившиеся **и видимый текст, и SHA-256 основного фото**. Подтверждение
относится к смене интерфейса; серверный результат реакции отдельно не
проверяется.

Счётчики отчёта **«Лайков подтверждено»** и **«Дизлайков подтверждено»**
учитывают только реакции с такой подтверждённой сменой анкеты. При
неоднозначном результате (`uncertain`) последнее нажатие в счётчики не
включается, а сеанс завершается без повторного нажатия. Во время работы
не переключайте анкеты вручную.

При распознанном экране **«You've seen everyone nearby»** программа сразу
завершает просмотр со статусом `exhausted` и отчётом **«Доступные анкеты
закончились.»**, без ожидания `--idle-timeout`. Это окончание доступных анкет
при выбранных радиусе и фильтрах. По этому экрану дневной лимит лайков
определить нельзя. Настройки поиска сохраняются; измените их вручную перед
новым запуском, если хотите продолжить просмотр.

Появление этого экрана после нажатия без подтверждённой следующей анкеты
оставляет результат реакции `uncertain`. Одного исчезновения последней
карточки недостаточно для увеличения счётчика лайков.

Неизвестные окна требуют ручного разбора в Android. Экраны мэтча и лимита
ещё не изучены; `--match-phrase` и `--stop-phrase` применяются только при
явном указании проверенных фраз Twinby. Ботовые `MATCH_PHRASE` и `STOP_PHRASE`
для Twinby не используются.

Обычный запуск автоматически включает получение PNG в памяти для отпечатков
фото (`capture_images=True`), без записи изображений на диск. Для сохранения
снимка используйте режим осмотра с `--include-screenshot`.

## Сбор интерфейса Twinby

Когда в приложении открыт нужный экран:

```bash
sudo docker compose --env-file .private/twinby/docker.env -f compose.twinby.yaml run --rm client
```

При первом подключении Appium устанавливает служебные APK. Создание сессии
может ожидать до 240 секунд; после подключения обычные команды имеют тайм-аут
30 секунд. Установка сервера UiAutomator2 допускает 120 секунд.

Enter сохраняет XML/JSON текущего экрана, `q` завершает осмотр. Одна сессия
позволяет последовательно собрать ленту, рекламу, мэтч и сообщение о лимите.
Файлы появляются в `.private/twinby/inspection` на хосте.
Клиент работает с UID/GID `1000:1000`; этот каталог должен быть доступен
ему для записи. На текущем хосте пользователь имеет те же UID/GID.

Одно сохранение со снимком экрана:

```bash
sudo docker compose --env-file .private/twinby/docker.env -f compose.twinby.yaml run --rm client --platform twinby --inspect-ui --include-screenshot --android-udid android:5555
```

Значения полей ввода скрываются в XML/JSON. Снимок экрана записывается в файл
только при явном `--include-screenshot` и содержит текущее изображение приложения.

## Диагностика и остановка

```bash
sudo docker compose --env-file .private/twinby/docker.env -f compose.twinby.yaml ps
sudo docker compose --env-file .private/twinby/docker.env -f compose.twinby.yaml logs --tail 100 android appium
sudo docker compose --env-file .private/twinby/docker.env -f compose.twinby.yaml exec appium adb devices -l
sudo docker compose --env-file .private/twinby/docker.env -f compose.twinby.yaml stop
```

Для подробного журнала Appium можно добавить `APPIUM_LOG_LEVEL=debug`
в `.private/twinby/docker.env` и пересоздать сервис `appium`. По умолчанию
используется `warn`. Проверка готовности допускает ожидание Android до
600 секунд; успешно запустившийся сервер считается готовым сразу.

`stop` сохраняет контейнеры и тома. Для следующего запуска используйте
ту же команду `up`. Том с Android и том с ADB-ключами нужно сохранять вместе;
неполная пара ключей или повреждённый AVD не перезаписываются автоматически.

После прерванного завершения эмулятор может оставить PID-маркеры
`snapshot.lock.lock` и `hardware-qemu.ini.lock`. При повторном использовании
PID внутри контейнера эмулятор ошибочно считает старую операцию активной
и останавливается с `A snapshot operation ... is pending` даже с `-no-snapshot`.
Перед запуском helper проверяет владение маркерами, состояние процесса и
эксклюзивный доступ к существующему `multiinstance.lock` через обе семьи
Linux-блокировок. Только подтверждённые устаревшие маркеры переименовываются
в `.stale-*`; их содержимое сохраняется. Данные Android, ключи и снимки не
перезаписываются. Занятое или неоднозначное состояние прерывает запуск.
На одном томе поддерживается один эмулятор Compose; запуск другого эмулятора
в обход этого порядка не поддерживается.

Статус `healthy` у Android означает завершение загрузки системы, у Appium —
готовность сервера после подключения к устройству. Вход в Google Play/Twinby
выполняется отдельно через интерфейс Android.
