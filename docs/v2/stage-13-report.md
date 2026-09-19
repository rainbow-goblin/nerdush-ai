# Этап 13 — интеграция V2 и оставшиеся области паритета

Статус этой версии отчёта: программные пробелы предыдущего checkpoint реализованы;
обязательная приёмка нового source commit в GitHub Actions ещё выполняется.
К этапу 14 не переходить.

Ветка: `v2-rebuild`. Исходный HEAD продолжения:
`f98c2f08a0ea2d06fe75b11134005c6a980b1c03`.
Предыдущая интеграция: `180464155ee3ae7cad14232c849766d008005cf0`.
Замороженный V1: `2a56669c17af5a564d0c2936225c3f5112d9affc`.

## Что добавлено

- Discovery по явно настроенным сетям: fping, fast/deep TCP/UDP Nmap, TTL каждого хоста,
  полный XML, фиксированные NSE и еженедельный scheduler. Полный refresh требует
  успешного авторитетного каталога Checkmk; Ansible, Junos NETCONF, pfSense, LLDP,
  NVDCT и дополнительные service probes обогащают снимок.
- Неизменяемые поколения инвентаря и топологии с атомарной публикацией, историей,
  diff, unaccounted, точной идентификацией и causal blast radius. DNS только связывает
  адрес с уже известным Checkmk asset; retired zones и неоднозначность не скрываются.
- Параметризованные list/search/fields/compare/evidence/fleet_evidence/group и topology
  операции через `/infra_query` в общем action graph. Зарегистрированные data paths
  доступны обычному understanding. Разрешены подмножества и порядок проверенных колонок
  таблиц; исходные строки и поля остаются в evidence.
- Tavily подключён к общему RAG: scope, разрешения, provenance, 300-секундный cache,
  полные результаты и недоверенный F. Внешний поиск не даёт live evidence или tool authority.
- Offline adapter исторических записей V1: подтверждённые incidents и точный текст
  истории, явный actor ACL, идемпотентность; только historical_record, без записи в L1.
- SSH password_env через askpass без пароля в файлах/argv; строгая проверка host keys.
  При отмене прекращается группа процессов. Восстановлены `/system_profile` controls,
  сохранение профиля и изолированная по thread статистика запросов.

Контуры моделей, шесть NLP actions, 1 956 фраз, пять языков Stanza, канонические
контракты, A/B/C/D/E/F и существующие профили E2/E3/E4 сохранены. Новых baselines нет.
В catalog теперь 37 путей чтения и девять actions, три из которых имеют явный командный
вход без дополнительных NLP datasets. Mutation tools в production catalog отсутствуют.

## Проверки до публикации

- Полный локальный suite: 777 тестов за 80.449 с; 775 passed, два Unix-socket теста
  пропущены из-за запрета AF_UNIX в этой среде.
- После завершающих изменений отдельно прошли все 25 extension tests; пять из них
  добавлены после того полного прогона. Новый общий CI должен выполнить 782 теста.
- 146 модулей: архитектурный gate без циклов и нарушений зависимостей.
- 81 версия канонических схем: fingerprints сохранены.
- G01–G35 и восемь дополнительных областей R01–R08 связаны с 77 тестовыми методами.
  Traceability checker не подменяет выполнение этих тестов.
- `compileall` прошёл. Итоговые ссылки CI и новый отчёт Stanza добавляются после приёмки.

Матрица: [parity.md](parity.md), [parity-matrix.json](parity-matrix.json).
Описание интеграции, конфигурации и команд: [integration.md](integration.md).
Проверенные источники повторно использованного кода: [reused-domains.json](reused-domains.json).

## Границы приёмки

Проверки используют реальные V2 graph/catalog/storage/validation с контролируемыми
сетевыми и модельными портами. Рабочие endpoints, credentials и Telegram не вызывались.
Background discovery и web search по умолчанию выключены; включение явно задаётся
конфигурацией. История реального пользователя не импортировалась.

Preflight моделей остаётся консервативной оценкой полного wire payload, а не точным
billing tokenizer; actual usage учитывается отдельно. Overflow не обрезает evidence.
Проверка V1 media handler подтвердила поддержку текста/captions без OCR/transcription;
V2 сохраняет captions и недоверенные metadata с явным not_extracted.

Это программная интеграционная приёмка. Проверка реальных источников и эксплуатационный
cutover остаются отдельной работой перед удалением V1. Main, V1 sources и исходные тесты,
Docker, Redis, credentials и production runtime data не изменялись.
