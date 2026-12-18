# Local Bot API: подготовка без переключения production

Подготовка приложения, установка Local Bot API и перенос production-сессии —
отдельные шаги. Перед переносом проверьте совместимость приложения, артефакта и среды.

## Конфигурация TCD

Отсутствующий `TCD_TELEGRAM_API_MODE` или значение `cloud` сохраняет Cloud endpoint
и прежнее поведение. Для возврата после миграции установите
`TCD_TELEGRAM_KEEP_PENDING_UPDATES=1`, чтобы сохранить ожидающие обновления.

Явное `local` включает PTB local mode на фиксированном `127.0.0.1:8081`.
Оба HTTP-клиента игнорируют прокси из окружения. Ожидающие обновления сохраняются
всегда. Токен скрывается в журналах Local, ошибочный запуск не переключает
приложение на Cloud. Неверные настройки отклоняются без вывода их значений.

Готовый HTML отправляется из открытого файла прежним потоковым способом.
Службе Local API для этого не нужен доступ к каталогу HTML. Если позднее
используется file URI, права на чтение и проход по каталогам настраиваются отдельно.

## Подготовленная версия и сборка

Официальный [tdlib/telegram-bot-api](https://github.com/tdlib/telegram-bot-api),
Bot API **10.3**, commit `e3e9dd8e5b3d7ab8537cd5a10dc31d5ffa8f82d1`.
TDLib gitlink: `bc9c263e2bfee06aaab41e82db51a103376030bc`.
Все вложенные submodules берутся по gitlinks закреплённого дерева и записываются
в `upstream-revisions.txt`. Плавающие master/latest для сборки не используются.

Workflow [Build Local Bot API](../.github/workflows/build-local-bot-api.yml)
работает на GitHub-hosted **Ubuntu 24.04 x86_64**, не на Oracle. PR-trigger
проверяет только связанные пути; после появления workflow в main доступен ручной
workflow_dispatch. Нет production environment, secrets, SSH, deployment или
pull_request_target. GITHUB_TOKEN имеет только contents:read; checkout не
сохраняет credential. Официальные actions закреплены SHA.

Сборка `deploy/local-bot-api/build.sh` использует Clang, CMake/Ninja, OpenSSL,
zlib, gperf, Release, два параллельных задания. Проверяются точные source/gitlink,
ELF x86-64, `ldd` без missing libraries, `--help`, `--version`, используемые
флаги и SHA256. Реальные api_id/hash или bot token не используются. CI проверяет
shell syntax/ShellCheck и `systemd-analyze verify`, но не активирует службу.

Из успешного run скачать artifact
`telegram-bot-api-10.3-ubuntu24.04-x86_64` через GitHub Actions UI или `gh run download`.
Проверить репозиторий/run/head SHA и build-info.txt; после распаковки на
совместимом Linux выполнить `sha256sum --check SHA256SUMS`, `file telegram-bot-api`,
`ldd telegram-bot-api`, затем `chmod u+x telegram-bot-api` и `./telegram-bot-api --help`
(ZIP artifact не сохраняет executable bit). Сохранить SHA256/run ID
в записи будущей установки: artifact хранится 30 дней. Checksums выявляют
повреждение, но не заменяют доверие к проверенному workflow и происхождению.

`runtime-dependencies.txt` и build-info.txt содержат фактические библиотеки и
версии пакетов сборочного образа. На Oracle нужны совместимые runtime библиотеки
Ubuntu 24.04, прежде всего OpenSSL 3, zlib, libc/libstdc++ по `ldd`; компилятор,
gperf, CMake и dev packages не нужны. Зависимости и glibc baseline сверить перед
установкой: одинаковая ОС не заменяет проверки библиотек. Никакие пакеты на
Oracle этим workflow не устанавливаются. Бинарник в Git не коммитится.

## Установка по согласованной процедуре

Образец: [tdb-local-bot-api.service](../deploy/systemd/tdb-local-bot-api.service).
Планируемые места: binary `/usr/local/libexec/tdb-local-bot-api/telegram-bot-api`,
unit `/etc/systemd/system/tdb-local-bot-api.service`, state/files/tmp под
`/var/lib/tdb-bot-api`. Отдельный системный user/group `tdb-bot-api`, без login/sudo.
StateDirectory создаёт каталоги 0700; temp находится на диске, не в tmpfs.
Unit запускается с `--local`, bind **127.0.0.1:8081**, без statistics listener.
Никаких Nginx upstream, публичных портов или изменений firewall не требуется.

Root-owned `/etc/tdb-local-bot-api/api.env` (0600, защищённый parent) должен позже
содержать только `TELEGRAM_API_ID` и `TELEGRAM_API_HASH` владельца. Это Telegram
application credentials, не Twitch credentials и не bot token. Сейчас файла и
значений не создаём и не запрашиваем. Systemd читает EnvironmentFile до sandbox;
сам каталог скрыт от процесса. Не передавать secrets через ExecStart/CLI,
не использовать весь TCD .env. Bot token в этот файл не нужен: его позже передаст
TCD в запросе при отдельно согласованной миграции. State TDLib тоже чувствителен.

ProtectHome скрывает TCD .env, SQLite, backup/offsite и SSH в /home. Root filesystem
read-only; запись разрешена в StateDirectory и private tmp. HTML root read-only.
Root/binary/unit нельзя отдавать на запись service user. Loopback не защищает от
других локальных процессов: token и state должны оставаться закрытыми.

Если отправка по file URI будет внедрена для HTML, предоставьте службе минимальное **чтение/проход**, например
через отдельную группу/ACL с наследованием для новых публикаций после проверки
реальных mode/ownership. Не добавлять пользователя в ubuntu/sudo и не делать
HTML world-readable. ReadOnlyPaths не предоставляет недостающие Unix-права и
сам по себе не ограничивает чтение всех остальных общедоступных системных файлов.
Службе не нужен доступ на запись к результатам, БД, Nginx или backup.

Unit не связан с TCD через PartOf/Requires/BindsTo и не меняет boot recovery:
backup должен штатно останавливать TCD, не перезапуская Local API. Restart при
сбое ограничен тремя попытками за пять минут. SIGTERM завершает upstream штатно;
после 120 секунд systemd не посылает SIGKILL: зависшую остановку разбирать вручную,
не удалять state и не запускать вторую инстанцию. API stdout/stderr отключены,
чтобы исключить запись URL с токеном/TDLib dumps; доступны systemd lifecycle,
exit status, cgroup counters. Расширенная диагностика требует отдельного плана
редактирования/защиты логов, не включать verbosity с production-токеном вслепую.

## Готовность и отказ

До использования production-бота отдельно проверить user/permissions, целостность
binary, зависимости, незанятость порта, синтаксис unit, наличие credentials,
ограничения доступа, штатный SIGTERM и restart на безопасном стенде. Если есть
уже разрешённый тестовый бот, проверить его отдельно; не создавать credentials
автоматически. `--help` не запускает рабочую TDLib bot session и не измеряет её RAM.

Будущая readiness имеет два уровня: служба active и listener исключительно
127.0.0.1 (проверка `ss`), затем успешный getMe и приём updates **только после
разрешённого входа соответствующего бота**. Открытый TCP-порт не доказывает
работоспособность Telegram. Не вызывать getMe с production-токеном при подготовке:
это может авторизовать бота на новом сервере до cloud logOut.

При отказе проверять exit status, restart budget, OOM counters, свободный диск,
зависимости, права credentials/state и listener; не печатать environ или api.env.
Не удалять TDLib session, не вызывать logOut/close, не переключаться автоматически
в cloud и не повторять отправки после неопределённого сетевого исхода. Полная
миграция/rollback здесь намеренно не автоматизированы. Действующий Oracle deployment
не устанавливает эту службу; будущую однократную установку согласовать отдельно.

## Ограничения и следующий этап

MemoryHigh=128M, MemoryMax=256M, MemorySwapMax=64M, CPUQuota=50%, TasksMax=128 —
начальные предохранители для наблюдаемых испытаний, не измеренная потребность и
не гарантия загрузки 2000 MiB. На Oracle всего около 1 GiB RAM. До переключения
нужны реальные idle/authenticated/transfer memory, CPU/disk/network measurements,
проверки OOM/ENOSPC/обрывов и влияния на TCD. Пределы при необходимости пересмотреть
только по результатам и с разрешения владельца. Не ставить компиляторы на Oracle.

## Отправка готовых HTML

«Получить файлы» отправляет зарегистрированный HTML по multipart из открытого
дескриптора. Для Cloud действуют 50 000 000 байт, для Local — 2 000 000 000
байт. При отправке в Local TCD резервирует на диске Bot API два размера
файла на multipart и возможную копию TDLib. Две одновременные отправки
суммируют резервы. На общем диске остаётся как минимум 19 ГиБ для допуска
видео. Если у видеоспула отдельная файловая система, на диске Bot API
сохраняется действующий резерв видео для этого диска. Бюджет backup не меняется.

В пределах одного процесса TCD локальная отправка HTML и работа видеозагрузчика
не используют диск одновременно. При активном видео или
неподтверждённой доставке бот предлагает повторить отправку HTML позже. Новое видео и возобновление откладываются,
пока HTML держит резерв. Ошибка или отмена освобождает резерв после завершения
клиентского запроса. В следующем расчёте занятые файлы Bot API учитываются
по фактически свободному месту. [Лимиты Telegram Bot API](https://core.telegram.org/bots/api#sending-files)

Для ручной приёмки после выпуска в Local режиме откройте уже готовый результат
VOD 2959471111 и нажмите «Получить файлы». Ожидается существующий HTML на
79 881 460 байт. Повторную обработку VOD и тестовую видеозагрузку не запускайте.
Проверьте получение и открытие документа в Telegram. Если размер или версия
готового результата изменились, сравните ответ Telegram с текущим файлом.

## Переключение и возврат

1. Установите проверенный бинарник и unit, проверьте loopback, права и ограничения.
   Владелец настраивает Telegram application credentials. До Cloud `logOut` не
   проверяйте endpoint с production-токеном: это может открыть локальную сессию.
   Измерьте idle и, если доступен тестовый бот, авторизованное состояние.
2. Выпустите совместимый код через [штатный workflow](oracle-deployment.md) с Cloud
   endpoint. До его первого запуска установите `TCD_TELEGRAM_KEEP_PENDING_UPDATES=1`.
   Выполните preflight, maintenance и проверенный snapshot по действующей процедуре. Подтвердите остановку Cloud polling перед Cloud `logOut`. После
   успешного выхода включите `TCD_TELEGRAM_API_MODE=local` и запустите единственный
   poller. Проверьте readiness, updates и отправку готового HTML.
3. При сбое остановите локальный polling и зафиксируйте результат `logOut` и
   состояние локальной сессии. После успешного Cloud `logOut` возврат возможен
   минимум через 10 минут. Перед возвратом штатно завершите локальную сессию,
   если она открылась, и запустите совместимый TCD с `cloud` и
   `TCD_TELEGRAM_KEEP_PENDING_UPDATES=1`. При неясном состоянии сессии остановите
   переключение и разберите его по recovery. [Правила logOut](https://core.telegram.org/bots/api#logout).
4. При отправке синтетического большого видео измерьте RAM и диск. Каталоги TDLib
   и её temp остаются под управлением процесса. Следите за объёмом и свободным
   местом. Удаляйте только собственные временные видео TCD после завершения всех
   обращений к ним. Не удаляйте внутренние файлы TDLib по возрасту.

**Offsite budget сейчас 1,5 млрд байт.** Будущий почти 2 GiB HTML не обязан сжаться
до этого бюджета; рост snapshot size/time и локальных копий требует отдельного
решения по backup. Резерв 10 GiB, backup/offsite timeouts и доступное место также
перепроверить. Ни backup/recovery, ни его лимиты данным PR не изменяются.
