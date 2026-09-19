# Этап 14 — подготовка переключения V2

**Статус: подготовка выполнена и проверена. Этап 14 целиком не завершён:
live cutover и удаление V1 ожидают приёмки в реальной среде.**

Ветка: `v2-rebuild`. Исходный HEAD: `7d82f764a52eb71ed27386b35d96d0ee9f0ab963`.
Проверяемый source commit: [98098e3](https://github.com/rainbow-goblin/nerdush-ai/commit/98098e3b816e26cf5ca1e97d2d5d9ed13a913c00).
Пользователь разрешил начать этап 14 после отчёта этапа 13.
Условие сохранено: удаление V1 допускается только после приёмки в реальной среде.

## Подготовлено

- `Dockerfile.v2`: изолированный кандидат с единым Python entry point, полным
  набором зависимостей и системных клиентов. Пользователь процесса остаётся root.
- `deploy/v2/`: явные mounts для политик, credentials, моделей, V2 state и Livestatus.
  Отдельное состояние; отсутствует автоматический запуск/изменение V1.
- `preflight`: проверка конфигурации, ACL, зависимостей, файлов и presence credentials
  без SQLite, NLP inference или сетевых запросов.
- `verify-connections`: чтение авторитетного Checkmk inventory и Telegram identity/
  webhook metadata без polling, отправки сообщений и model inference.
- Блокировка `application.lock` теперь получается до открытия stores и NLP cache,
  в том числе для `check`. Второй процесс отказывается от инициализации.
- CI сборки контейнера и реального offline startup/restart с пятью языками Stanza.
- [Пошаговое переключение и откат](cutover.md), включая обязательную live-матрицу.

## Проверки

| Проверка | Результат |
|---|---|
| GitHub Python 3.13, warnings as errors | [798 тестов за 116.181 с, без пропусков](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35467005834). |
| Архитектура | 149 модулей; нет циклов или запрещённых зависимостей. |
| Контракты | 81 versioned contract; fingerprints сохранены. |
| Traceability | 35 сценариев + 8 областей замены, 77 существующих тестовых методов; полный suite выполнил их. |
| Компиляция | `compileall` прошёл в том же CI. |
| Stanza | [Прошла](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35467005889): 1 956 правил, пять языков, 54 positive / 12 negative routes, нет dead rules, cache hit подтверждён. |
| Docker build и offline startup/restart | [Прошли](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35467005870): настоящий образ, entry point, Compose, два запуска с пятью языками Stanza, без исходящих соединений. |

Локально полный suite: 797 тестов за 79.769 с, три пропуска из-за запрета AF_UNIX.
Последующее исправление связывания lock/configuration проверено отдельным прогоном
13 тестов (один такой же пропуск). GitHub выполнил итоговые 798 тестов без пропусков.

Container smoke вернул `status=passed`, `stanza_languages=5`, `startup_checks=2`,
`outbound_connections=0`, `deployment_accepted=false`. Образ собирался и проверялся
на GitHub runner, но не публиковался в registry. CI image digest:
`sha256:7f87c5aa479d5c8b64e63485c8a486ccb6a0f44a62955225697a94f3ed4a32ed`.
На сервере требуется собрать кандидат из проверенного commit и сохранить его digest.

NLP: подготовка 15.465 с, cold compilation 290.672 с, полный gate 627.375 с;
4 116 вызовов parser. Независимые self-matches: en 416, es 392, he 403, pt 394, ru 351.

| Язык | Warm median | Warm p95 | Warm max |
|---|---:|---:|---:|
| en, 60 измерений | 154.5 мс | 181.9 мс | 190.5 мс |
| ru, 60 измерений | 129.6 мс | 166.8 мс | 168.0 мс |

Обе измеренные медианы ниже 175 мс. Порог CI не менялся. Это измерения GitHub runner;
латентность рабочей среды не проверялась. В остальных трёх языках замеров latency нет.
Машинный отчёт: [CI artifact 10592120469](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35467005889/artifacts/10592120469).

Git tree проверен относительно исходного HEAD: 13 добавленных и 8 изменённых файлов,
684 остальных blobs сохранены; удалений нет. Узкое уточнение архитектурного gate
разрешает `app` читать только `importlib.metadata.version`; динамическая загрузка,
loader modules и discovery plugins остаются запрещены и проверены тестами.
Завершающий checkpoint меняет только этот отчёт и примеры live-приёмки в runbook;
проверенные source, tests, конфигурация и Docker остаются идентичны `98098e3`.

## Оставшаяся граница

В текущей сессии отсутствуют Docker daemon, `/opt/nerdush` и доступ к рабочему серверу.
Не проверены deployed HEAD, рабочие mounts/credentials, реальные endpoints и Telegram
delivery. Программные tests и offline container smoke не заменяют эксплуатационную
приёмку. Для полного завершения нужны результаты шагов 3–5 runbook на рабочей среде.

`main`, V1 sources/tests, исходный Dockerfile, container files, Redis и production data
сохранены. Credentials не удалялись и не переписывались. Этап 14 не объявляется
завершённым до приёмки, фактического переключения и заключительного удаления V1.
