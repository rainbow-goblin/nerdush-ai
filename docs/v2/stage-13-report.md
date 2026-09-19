# Этап 13 — интеграция V2 и программная приёмка

Этап 13 завершён в пределах программной интеграции и проверки паритета,
описанных ниже. Оба обязательных CI прошли на итоговом source commit.
Остановиться перед этапом 14; переход требует отдельного разрешения пользователя.

Ветка: `v2-rebuild`.
Итоговый source commit: [5da53b7](https://github.com/rainbow-goblin/nerdush-ai/commit/5da53b7a7ea30a022dc04f8034125556bca454c9).
Исходный HEAD этого продолжения: `f98c2f08a0ea2d06fe75b11134005c6a980b1c03`.
Предыдущая интеграция этапа 13: `180464155ee3ae7cad14232c849766d008005cf0`.
Замороженный V1/main: `2a56669c17af5a564d0c2936225c3f5112d9affc`.
Закрывающий коммит обновляет только этот отчёт и результаты NLP.

## Результат

- Единая точка запуска V2 связывает catalog, understanding, planning, engines,
  acquisition, composition, memory и Telegram. SQLite checkpoints и recovery
  сохраняют подтверждённые результаты; неопределённое выполнение не повторяется.
- 37 путей чтения охватывают Checkmk, Linux, Junos, pfSense, SNMP, сеть,
  инвентарь и топологию. Шесть NLP actions, две явные команды critical reports
  и параметризованный query action используют общий граф. Таблицы сохраняют
  все допустимые строки и проверенные ссылки на исходные поля.
- Провайдеры OpenAI Responses, Fireworks, Gemini Interactions и Ollama подключены
  через явные адаптеры. Проверяются полные запросы каждого кандидата,
  structured output, неопределённые ошибки, cancellation и фактический usage.
- Discovery работает только с явно настроенными сетями: fping, fast/deep TCP/UDP
  Nmap, TTL каждого хоста, полный XML, фиксированные NSE и недельный scheduler.
  Refresh требует успешного авторитетного каталога Checkmk; Ansible, Junos NETCONF,
  pfSense, LLDP, NVDCT и дополнительные service probes обогащают снимок.
- Неизменяемые поколения инвентаря и топологии публикуются атомарно; доступны
  history, diff, unaccounted, точная идентификация, neighborhood и causal impact.
  DNS связывает адрес только с уже известным Checkmk asset; неоднозначность
  и retired zones остаются явными. Новые наблюдения не получают SSH credentials.
- List/search/fields/compare/evidence/fleet_evidence/group и topology operations
  доступны через `/infra_query` в общем action graph. Зарегистрированные data paths
  доступны обычному understanding. Проверенные колонки можно выбирать и переставлять.
- Tavily использует общий RAG, разрешения, provenance и 300-секундный scoped cache.
  Полные результаты сохраняются как unverified/untrusted данные в F.
- Offline adapter V1 сохраняет подтверждённые incidents и точный текст истории,
  требует явный actor ACL и допускает идемпотентный повтор импорта.
  Исторические документы не создают текущие L1 turns или live evidence.
- SSH password_env и Ansible askpass не записывают пароль в файл или argv;
  host keys проверяются строго. Отмена завершает группу дочерних процессов.
  Фильтр Ansible facts удаляет также SNMP community и PSK, сохраняя публичные host keys.
- Восстановлены `/system_profile` controls, полные файлы профиля и статистика
  запросов, изолированная по thread. Профилирование по умолчанию выключено.

Пять языков Stanza, 1 956 фраз, канонические контракты, A/B/C/D/E/F,
точный текст E и существующие профили E2/E3/E4 сохранены. Новых baselines нет.
В production catalog отсутствуют executable mutation tools.

## Приёмка итогового source commit

| Проверка | Результат |
|---|---|
| GitHub, Python 3.13.15, warnings as errors | [782 теста прошли за 112.991 с, без пропусков](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35463690374). |
| Архитектура | 146 модулей; нет циклов и запрещённых зависимостей. |
| Канонические схемы | 81 versioned contract; fingerprints сохранены. |
| Traceability | G01–G35 и R01–R08 связаны с 77 существующими тестовыми методами; полный suite выполняет эти тесты. |
| Компиляция исходников и проверок | `compileall` прошёл в том же CI. |
| Реальный Stanza, пять языков | [Обязательный CI прошёл](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35463690376): 1 956 правил, 54 positive / 12 negative routes, нет dead rules, cache hit проверен. |

| Язык | Независимые self-matches | Warm median | Warm p95 | Warm max |
|---|---:|---:|---:|---:|
| en | 416 | 154.9 мс | 182.7 мс | 199.0 мс |
| es | 392 | Не измерялось | Не измерялось | Не измерялось |
| he | 403 | Не измерялось | Не измерялось | Не измерялось |
| pt | 394 | Не измерялось | Не измерялось | Не измерялось |
| ru | 351 | 129.9 мс | 166.2 мс | 169.5 мс |

В en и ru использовано по 60 прогретых измерений. Обе медианы ниже 175 мс;
существующие CI-пороги median <250 мс и p95 <350 мс не менялись.
Подготовка моделей: 15.950 с; cold compilation: 291.399 с;
полная NLP-проверка: 627.802 с, 4,116 вызовов parser.
Это измерения изолированного GitHub runner; скорость рабочей среды ими не подтверждается.

Полный машинный результат: [stage-13-nlp-check.json](stage-13-nlp-check.json).
CI artifact: [`v2-nlp-understanding-report`, ID 10590373955](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35463690376/artifacts/10590373955).
SHA-256 загруженного архива: `833c5e0dde2dbcecb2aa4879cfa14b0d72df75c362e0e8e2d99c7de15aedc17b`.

Локальная проверка завершающего исправления: 33 integration/domain tests за 5.142 с.
Ранее полный локальный suite выполнял 777 тестов; два Unix-socket теста были пропущены
из-за запрета AF_UNIX в локальной среде. Итоговый GitHub CI выполнил все 782 теста
без этого ограничения, включая 25 extension tests.

Проверки используют реальные V2 graph/catalog/storage/validation с контролируемыми
сетевыми и модельными портами. Проверены полные выборки на 31 хосте, 71 адресе Nmap,
301 интерфейсе/секции/устройстве и 351 узле impact, сохранение дат при частичном отказе,
отмена без публикации, scoped ACL/cache, восстановление и идемпотентность.

Git tree source commit сверен с исходным HEAD этого продолжения: 17 добавленных
и 20 изменённых файлов, 655 остальных blobs сохранены, удалений нет.
Последнее исправление изменило четыре файла поверх `f3dd003f`; 688 остальных blobs
сохранены. Закрывающие документы не меняют проверенные код, тесты и конфигурацию.

Матрица: [parity.md](parity.md), [parity-matrix.json](parity-matrix.json).
Конфигурация, команды и ограничения: [integration.md](integration.md).
Источники повторно использованного кода: [reused-domains.json](reused-domains.json).

## Граница завершённого этапа

Это программная интеграционная приёмка. Реальные endpoints, credentials, Telegram
и провайдеры моделей не проверялись рабочими запросами. Их эксплуатационная приёмка
необходима до deployment или удаления V1. Main, V1 sources, исходные тесты,
Docker, Redis, credentials и production runtime data не изменялись.

Background discovery и web search по умолчанию выключены. При включении
`knowledge.web` в политике engine compiled turn objective становится поисковым
запросом каждого его хода. Реальная пользовательская история не импортировалась:
нужны отдельный offline export и явный ACL. Автоматического удаления снимков нет.

Preflight моделей — консервативная оценка полного UTF-8 wire payload плюс reserve
1 024, а не точный billing tokenizer; actual usage учитывается отдельно.
Overflow не обрезает evidence. V1 media handler поддерживал text/captions,
без OCR/transcription; V2 сохраняет captions и недоверенные metadata с `not_extracted`.

**Этап 14 — clean cutover и удаление V1 — не начат.**
