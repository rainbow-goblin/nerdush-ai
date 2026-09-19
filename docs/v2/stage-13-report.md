# Этап 13 — интеграция V2, промежуточная приёмка

**Статус: интеграционная сборка реализована и опубликована; полный паритет V1 пока не закрыт. К этапу 14 не переходить.**

Рабочая ветка: `v2-rebuild`. Исходный HEAD этапа 12:
`634305321a693d7ff69b71d0b94e8fedf697e5bc`.
Коммит реализации:
[`180464155ee3ae7cad14232c849766d008005cf0`](https://github.com/rainbow-goblin/nerdush-ai/commit/180464155ee3ae7cad14232c849766d008005cf0).
Замороженный V1: `2a56669c17af5a564d0c2936225c3f5112d9affc`.

## Что собрано

- Единая сборка приложения: capability catalog → authority → acquisition → память → understanding/planning → общий граф → composition/validation → Telegram.
- 29 путей чтения Checkmk, Linux, Junos, pfSense, сети/SNMP, оборудования и топологии. Шесть NLP actions подключены к реальным рецептам; два дополнительных действия обслуживают `/live_crit [host]`.
- Четыре протокола моделей: OpenAI Responses, Fireworks, Gemini Interactions и Ollama. Сохранены заданные модели и порядок E2/E3/E4; ключи поступают через существующие переменные окружения.
- Долговечные SQLite checkpoints и восстановление подтверждённого результата после перезапуска. Неопределённый исход исполнения или доставки остаётся заблокированным для автоматического повтора.
- Полные исходные данные и типизированные таблицы. Проверены 31 строка группы/парка, 301 запись журнала/интерфейс, одинаковые данные при deterministic/adaptive запросах, сохранение hardware columns и неизвестного статуса виртуализации.
- Цитаты и вложенный контекст передаются в F как недоверенные данные; E сохраняет исходную реплику. Граф, understanding, канонические контракты и утверждённые planning/composition/linguistics policy не изменены.
- Явные команды запуска `check`, `recover`, `run`; `check` готовит конфигурацию и пять языков, но не утверждает доступность реальных источников.

Подробности и эксплуатационные ограничения: [integration.md](integration.md).
Происхождение повторно использованных модулей: [reused-domains.json](reused-domains.json).

## Проверки

| Проверка | Результат |
|---|---|
| Локальный Python 3.12 | 757 тестов за 78.459 с: 755 passed, два Unix-socket теста пропущены из-за запрета AF_UNIX в среде. |
| GitHub Python 3.13.15 | [757 passed за 91.650 с](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35453157263), без пропусков; оба Unix-socket теста выполнены. |
| Архитектура | 133 модуля V2; нет запрещённых импортов или циклов. |
| Контракты | 81 версия схемы; fingerprint gate пройден. |
| Golden traceability | Все G01–G35 связаны с 52 существующими тестовыми методами; методы выполнены общим CI. Это не 35 дополнительных независимых live испытаний. |
| Компиляция | `compileall` для `src`, `scripts`, `tests` прошёл. |
| Реальные модели Stanza, пять языков | [Пройдено](https://github.com/rainbow-goblin/nerdush-ai/actions/runs/35453157307): 1 956 правил, 54 positive / 12 negative routes, подтверждённый cache hit, нет dead rules. |

Все пять языков прошли независимый self-match: en — 416, es — 392, he — 403,
pt — 394, ru — 351. Подготовка моделей заняла 15.397 с, компиляция — 283.616 с;
полный NLP gate — 611.557 с. Эти значения отделены от warm request latency.

| Язык | Warm samples | Median | p95 | Maximum |
|---|---:|---:|---:|---:|
| en | 60 | 149.9 мс | 177.5 мс | 180.3 мс |
| ru | 60 | 127.0 мс | 163.0 мс | 164.9 мс |

Исходные результаты сохранены в [stage-13-nlp-check.json](stage-13-nlp-check.json).
Оба обязательных source CI gate завершены успешно на коммите реализации.

Матрица сценариев: [parity.md](parity.md); машинная версия: [parity-matrix.json](parity-matrix.json).
Controlled integration использует реальные V2 компоненты с контролируемыми source,
understanding/model и Telegram портами. Успех этих тестов не означает проверку доступа
к рабочей инфраструктуре или качества решений реального LLM.

## Что ещё требуется в этапе 13

| Оставшаяся область | Текущая граница |
|---|---|
| Automatic discovery и обновление inventory | Используется явно заданный inventory и датированные hardware snapshots. Background discovery V1 ещё не перенесён. |
| Полная топология | Есть canonical graph текущего Checkmk snapshot. История, diff, blast radius и unaccounted views ещё не перенесены. |
| Generic infrastructure query | Есть типизированные зарегистрированные пути и фиксированные таблицы. Все произвольные query operations V1 ещё не заменены. |
| External web search | Адаптер отсутствует в V2 catalog. |
| Legacy operational knowledge/history | Новый scoped RAG подключён. Перенос существующих записей/истории не выполнялся. |
| Проверка реальных источников и providers | Рабочие endpoints, SSH/NETCONF/SNMP, inventory и модели в этой сессии не вызывались. Password-only SSH assets ещё не поддержаны этим OpenSSH adapter. |
| Provider budget counters | Сейчас полный UTF-8 wire-size + framing reserve; это консервативная оценка, не точный tokenizer/billing counter. Exact counter допускается через injection. |
| Команды и media | `/system_profile` показывает конфигурацию моделей; старые profiler controls не перенесены. Поддержаны captions/metadata, без OCR и транскрипции media bytes. |

Эти пробелы записаны явно; полный V1-parity и готовность к clean cutover не объявляются.
Следующее продолжение — оставшаяся работа этапа 13, а не удаление V1 в этапе 14.

## Сохранность и границы изменений

Коммит реализации изменяет/добавляет 44 файла V2. Все 628 baseline blobs вне этого
списка сохранены с прежними SHA и modes; V1 `sources/`, его тесты и прочие данные не
менялись. Дерево строилось поверх подтверждённого GitHub baseline; продвижение ветки —
без force. Запрещённых дополнительных root paths и удалений нет.

Main не изменён. Развёртывание, Docker build/restart, реальные Telegram send/poll,
запросы к production инфраструктуре/моделям, изменение credentials, Redis и runtime
данных не выполнялись. В production catalog нет executable mutation tools; approval
restart проверен только на синтетической тестовой capability.
