# Nerdush AI: анализ реальных DevOps-диалогов из Microsoft Teams

Дата анализа: 2026-09-15

## 1. Executive summary

Корпус подтверждает, что наиболее востребованный сотрудниками сервис — не общий «чат с DevOps» и не только мониторинг хостов. Это единая точка поддержки исследовательских workload'ов: пользователь сообщает ссылку на Airflow run, путь, ошибку Docker, имя GPU pool, screenshot или короткое «опять не работает», а поддержка должна восстановить контекст, определить затронутую среду, собрать данные из нескольких систем и либо объяснить причину, либо выполнить изменение.

Nerdush AI способен снять значительную часть этой нагрузки, но не как полностью автономный DevOps-инженер. Наиболее реалистичная целевая роль — **evidence-driven L1/L1.5 support**:

- самостоятельно отвечать на read-only вопросы о статусе, доступности, очередях, лицензиях, storage, DAG/pod, CI/CD и известных процедурах;
- проводить корреляцию и выдавать доказательную первичную диагностику;
- собирать полноценный handoff для человека, если требуется изменение;
- выполнять только заранее определённые, одобренные и аудируемые действия через HITL-контур.

Главный продуктовый вывод: текущую host-centric модель нужно расширить до **employee → project → environment → workload/service → infrastructure**. В диалогах объектом вопроса существенно чаще является не хост, а DAG/run/task, pod, GPU pool, storage path, cloud environment, Docker image, pipeline или license feature.

Если реализовать предложенные интеграции, рабочая гипотеза для планирования такова:

- 50–70% коммуникационной нагрузки первой линии можно автоматизировать или радикально сократить;
- 25–40% кейсов потенциально можно закрывать end-to-end без изменения инфраструктуры;
- остальные кейсы можно ускорять за счёт готовой диагностики и безопасного handoff, но человек останется владельцем решений о ресурсах, доступах, удалении данных, установках, рестартах и изменениях production.

Эти диапазоны — **гипотеза**, а не измеренный KPI: в экспорте нет надёжной разметки root cause, фактически выполненных действий и подтверждённого результата.

## 2. Корпус и методика

Проанализировано 6 Teams-транскриптов за период с апреля 2024 по сентябрь 2026 года:

- 7 870 распознанных сообщений;
- 1,17 MB текста;
- 551 приблизительная support-сессия, выделенная по разрыву более 6 часов;
- 475 сессий содержат ответ участника поддержки в том же временном окне.

Языковой профиль запросов сотрудников:

| Тип сообщения | Доля |
|---|---:|
| Hebrew-dominant | ~64% |
| English-dominant | ~31% |
| Реальное смешение Hebrew/English | ~5% |

На практике code-switching встречается шире: даже ивритские предложения содержат английские имена продуктов, команды, пути, URL, exception'ы и идентификаторы workload'ов.

Операционные особенности корпуса:

- 429 URL;
- 460 ссылок на вложения/screenshots;
- 141 quoted block;
- более 1 000 абсолютных Unix path-like фрагментов;
- многочисленные IP/email/credential-like значения, включая потенциальные токены.

Следовательно, архив нельзя напрямую индексировать как обычный RAG-корпус или использовать как необработанные few-shot примеры.

### Ограничения измерений

Сессии и темы выделялись эвристически; одна сессия могла получить несколько тематических меток. Поэтому частоты показывают направление спроса, а не точное число Jira-инцидентов. Короткие ответы вроде «готово» или «попробуй сейчас» не позволяют установить, что именно было изменено и была ли первоначальная гипотеза верной.

## 3. Области реального интереса сотрудников

Ниже — multi-label частоты по 551 приблизительной сессии. Сумма долей больше 100%, потому что один кейс часто включает, например, Airflow, GPU, Docker и storage одновременно.

| Область | Сессии | Доля | Типовой пользовательский смысл |
|---|---:|---:|---|
| Containers, environments, dependencies | 402 | 73% | Почему image не строится; что установлено; как добавить package; какая версия совместима |
| Storage, mounts, files, permissions | 273 | 50% | Нет mount; permission denied; path/file отсутствует; место закончилось; копирование между средами |
| Application/runtime debugging | 270 | 49% | Почему упало приложение; что означает traceback; проблема кода или инфраструктуры |
| Cloud, GPU, compute | 246 | 45% | Какая GPU свободна; почему job не получает GPU; какой machine type нужен; GCP auth/instance |
| Network, DNS, endpoint, web | 237 | 43% | URL не открывается; 502; DNS/certificate/FTP/SFTP/connectivity |
| Git, build, deploy, registry | 225 | 41% | Pipeline завис; deploy failed; push/clone/permissions; registry/GCR stage |
| Pipelines, jobs, schedulers | 221 | 40% | Почему DAG/task/pod не стартует; зависла ли работа; очередь или ошибка |
| Access and identity | 198 | 36% | Нет доступа; какой account/key использовать; SSH/MobaXterm/gcloud auth |
| Scientific stack and datasets | 164 | 30% | Установка и эксплуатация научных tools/models/databases, совместимость PyTorch/CUDA |
| Capacity and performance | 121 | 22% | OOMKilled; медленно; CPU/RAM/storage contention; слишком большой template |
| Commercial licenses | 41 | 7% | Сколько лицензий свободно; почему feature недоступен; как распределить license pool |

### Сквозные паттерны

1. **Запрос начинается не с host identity.** Часто сотрудник даёт Airflow/GitLab URL, path, screenshot, run name или название проекта.
2. **Один инцидент пересекает несколько control planes.** Например, Airflow task ожидает pod, pod — GPU, а запуск блокируется лицензией или storage I/O.
3. **Контекст фрагментирован.** Вопрос и технические данные приходят несколькими короткими сообщениями; местоимения «это», «там», «снова» ссылаются на предыдущий run или вложение.
4. **Пользователь хочет не только исправление, но и понимание.** Регулярно задаются вопросы «почему», «как ты это увидел», «нужно ли делать это каждый раз».
5. **Поддержка фактически является knowledge broker.** Люди спрашивают URL среды, расположение central datasets, правильную команду, owner'а, ограничения pool и принятый в компании способ работы.

## 4. Что Nerdush AI уже покрывает и где находятся пробелы

Сопоставление ниже основано на предоставленном snapshot архитектуры версии 0.9.43, а не на live-аудите текущего `main`.

| Реальная потребность | Текущее покрытие | Недостающая часть |
|---|---|---|
| Host/service monitoring | Сильная база: Check_MK/Livestatus, host passport, evidence contract | Нужна привязка host evidence к user workload и business service |
| Свободен ли GPU / почему job ждёт | Частичное hardware/host evidence | Scheduler, Kubernetes, Airflow, GPU allocation, quota и pool collectors |
| Почему DAG/task/pod упал | Общий tool loop и context planning | Workload resolver, Airflow/Kubernetes adapters и детерминированный investigation playbook |
| Mount/path/permission/space | Частичный filesystem monitoring | Path resolver, mount graph, effective ACL, quota, existence, latency и storage ownership |
| Сколько лицензий доступно | Не отражено в snapshot | License server/feature/pool inventory, current checkout и reservation policy |
| Pipeline/build/deploy failure | Не отражено | GitLab/GitHub CI, runner, registry и artifact evidence adapters |
| Docker/package/version problem | LLM может объяснять, но без authoritative state | Image manifest/SBOM, lockfiles, registry metadata, compatibility knowledge |
| GCP environment/access/resources | Косвенное покрытие через topology | Cloud project/resource/IAM/monitoring/quotas read-only integration |
| URL/DNS/502/TLS | Возможны отдельные network facts | Service catalog плюс DNS/TLS/HTTP probes и endpoint ownership |
| Screenshot-based problem | Не видно в snapshot | Secure multimodal ingestion, OCR/error extraction и attachment-to-turn binding |
| «Попробуй сейчас», restart, ACL fix, pool change | HITL graph существует как безопасный контур, production write actions отсутствуют | Reviewed ActionDefinitions, RBAC, approval, revalidation, idempotency, audit и rollback plan |

### Критический архитектурный разрыв: host passport недостаточен

Нужны дополнительные типы паспортов:

- **service passport** — endpoint, owner, environment, dependencies, health sources, runbook;
- **workload passport** — DAG/run/task/pod/job, requested resources, scheduler state, logs, retry history;
- **storage passport** — namespace/path/bucket, mounts, backend, owner, ACL model, quota/capacity;
- **compute pool passport** — GPU/CPU pool, node types, slots, quotas, allocations, queue;
- **license passport** — product/feature, server, total/in-use/reserved, consumers and policy;
- **build passport** — repository, branch/commit, pipeline, runner, image, registry artifact.

`resolve_target` должен эволюционировать в typed `resolve_entity`, а `plan_context` — планировать сбор evidence не только по host data paths, но и по service/workload/resource passports.

## 5. Какие сервисы следует добавить

### 5.1 Workload Investigator — максимальный ROI

Вход: Airflow URL, DAG/run/task ID, pod/job name или разговорное «эта работа».

Детерминированная цепочка:

1. извлечь entity из URL/текста и восстановить project/environment;
2. получить Airflow run/task state и scheduler reason;
3. связать task с pod/job;
4. получить pod events, termination reason, bounded logs и resource requests;
5. проверить GPU/CPU/memory pool, storage и license dependencies;
6. классифицировать: waiting, quota/capacity, OOM, image pull, mount, permission, application exit, external dependency;
7. вернуть timestamped facts, вероятную причину, confidence и следующий безопасный шаг.

Это напрямую закрывает большое число повторяющихся вопросов «почему не стартует», «зависло ли», «ждёт ли свободный компьютер» и «почему killed».

### 5.2 Storage Access Investigator

Вход: path, bucket, mount name, host/workload и при необходимости user identity.

Проверки:

- canonical path и environment;
- существует ли объект;
- backend и mount propagation;
- доступность NFS/ZFS/cloud storage;
- effective read/write/execute access без раскрытия лишних ACL;
- quota/capacity/inodes;
- latency и текущая нагрузка;
- recent relevant incidents;
- безопасная команда для самостоятельной проверки.

Write-операции — ACL change, copy/delete, remount — только через отдельный HITL workflow или ticket handoff.

### 5.3 GPU/Capacity Broker

Сервис должен отвечать на вопросы о pool/slot/queue на основании scheduler evidence, а не общего состояния host'а:

- сколько ресурсов физически и логически доступно;
- почему запрошенное сочетание GPU/memory невозможно;
- кто/что использует pool, в пределах разрешённой видимости;
- является ли ожидание нормальным;
- оценка времени старта с явно указанной неопределённостью;
- какой поддерживаемый template подходит workload'у.

Изменение pool size или resource template является state change и требует approval.

### 5.4 License Availability Service

Read-only Action DSL intents:

- `license_status(product, feature, environment)`;
- `license_availability(...)`;
- `license_usage_summary(...)`;
- `explain_license_denial(job_ref)`.

Распределение лицензий между командами — бизнес-решение. Бот может показать факты и подготовить запрос, но не перераспределять capacity без владельца политики.

### 5.5 Build, Deploy and Image Investigator

Нужны интеграции с CI/CD, runner'ами и registry:

- pipeline/job/stage status;
- failed log signature и bounded evidence;
- commit/image digest provenance;
- runner health и certificate/DNS/registry dependencies;
- Dockerfile/Compose/lockfile/SBOM context;
- различение benign warning и реального blocker;
- воспроизводимая команда или безопасный handoff.

### 5.6 Internal Service Catalog and Runbook RAG

Каталог должен хранить только проверенные, versioned сведения:

- environment aliases и URL;
- project/service owner и escalation route;
- central dataset locations и policy;
- approved installation/build/auth procedures;
- resource templates и ограничения;
- known error signatures и verified runbooks.

Это не должно смешиваться с incident memory. Стабильная процедура, текущий live fact и исторический incident — разные классы знания.

### 5.7 Secure screenshot and link ingestion

460 attachment markers показывают, что текстового интерфейса недостаточно. Нужны:

- привязка вложения к конкретному сообщению и thread;
- OCR traceback/error text;
- распознавание UI context без хранения лишнего изображения;
- secret/PII redaction до передачи модели;
- переход от Airflow/GitLab/GCP URL к typed entity через allow-listed parsers.

## 6. Может ли Nerdush AI отвечать лучше человека

### Где ответ потенциально будет точнее

- состояние job/pod/pool/license/path можно собирать одновременно из нескольких источников и указывать точное время;
- одинаковая ошибка будет диагностироваться по одному playbook, а не по памяти конкретного инженера;
- бот может явно отделять факт, inference и рекомендацию;
- ответ может содержать root cause confidence, evidence gaps и критерий успешной проверки;
- multilingual explanation может быть на языке сотрудника при сохранении оригинальных code/error fragments;
- каждый совет и выполненное действие можно записывать в audit trail.

### Где человек пока сильнее

- неформальная информация о текущих договорённостях между командами;
- выбор приоритета дефицитных GPU или коммерческих лицензий;
- понимание исследовательского замысла, если он не описан;
- поддержка laptop/IDE/desktop, когда нет endpoint telemetry;
- рискованные, destructive или production-wide изменения;
- ситуации, где истинный результат известен только после разговора с владельцем приложения.

### Качество текущего человеческого сервиса

В эвристически выделенных сессиях медиана первого ответа — около 3,1 минуты, 74% ответов приходят за 15 минут, P90 — около 49 минут. Это уже быстрый сервис; ценность бота не следует обосновывать только временем ответа.

При этом медианное сообщение поддержки содержит около 6 слов, а примерно 29% сообщений — не более 3 слов. Форматы «проверяю», «готово», «попробуй сейчас» удобны в живом диалоге, но часто не передают:

- установленную причину;
- какие данные проверены;
- что именно изменилось;
- область воздействия;
- как избежать повторения;
- как подтвердить восстановление.

Nerdush AI может улучшить прозрачность и обучающую ценность ответа. Он не должен имитировать многословие: оптимальный ответ остаётся коротким, но содержит status, evidence, conclusion и next step.

## 7. Как использовать диалоги для улучшения бота

### 7.1 Не загружать raw export в RAG

В корпусе присутствуют внутренние URL, пути, IP/email-like данные, credential-related fragments и token-like строки. Raw retrieval создаст риски утечки, устаревших инструкций и неверного переноса контекста между сотрудниками/проектами.

Дополнительная проблема: ответ сотрудника поддержки не всегда является подтверждённой причиной. Иногда за коротким «исправлено» скрыто действие, которого нет в транскрипте. Поэтому нельзя обучать модель правилу `question → last support reply` как ground truth.

### 7.2 Создать четыре производных датасета

1. **Routing and slot extraction**  
   Анонимизированная реплика → intent, language, entities, references, ambiguity. Особенно важны Hebrew, mixed HE/EN, typos, URL/path/log-heavy input и короткие follow-up реплики.

2. **Diagnostic cases**  
   Нормализованный symptom + authoritative evidence snapshot → verified cause, safe checks, outcome. Включать только подтверждённые DevOps cases.

3. **Runbook knowledge**  
   Стабильная процедура с owner, scope, prerequisites, version, review date и source of truth.

4. **Response style examples**  
   Структурированные facts/outcome → краткий дружелюбный ответ. Содержание инфраструктуры в этих примерах должно быть синтетическим или полностью обезличенным.

### 7.3 Рекомендуемая схема записи

```yaml
case_id: opaque
conversation_id: opaque
message_sequence: 0
speaker_role: requester | support
language: he | en | mixed
text_redacted: "..."
intent: workload_failure
entities:
  - type: airflow_run
    value: normalized_ref
environment: normalized_alias
requested_operation: read | explain | write
evidence_refs: []
root_cause: null
root_cause_status: unknown | hypothesized | verified
action_taken: null
action_authority: none | user | approved_operator
outcome: unknown | mitigated | resolved | not_resolved
privacy_labels: []
reviewed_by: null
```

### 7.4 Pipeline подготовки данных

1. утвердить purpose, retention, access scope и legal/privacy basis;
2. хранить raw export в ограниченном контуре, не в L3 dialogue archive;
3. удалить secrets, URL query strings, emails, personal names и ненужные IP/path components;
4. pseudonymize users, teams, projects и infrastructure identifiers консистентными opaque IDs;
5. восстановить issue threads с учётом quote/reply/attachment, а не только времени;
6. автоматически предложить intent/entities, затем выполнить human review;
7. отдельно подтвердить root cause, action и outcome по ticket/log/audit evidence;
8. split делать по conversation и времени, чтобы не было leakage между train и test;
9. создать adversarial tests на cross-user leakage, stale facts, malicious logs и secret reproduction.

### 7.5 Использование для NLP

Корпус особенно ценен как regression suite для текущего маршрутизатора:

- Hebrew с разговорными формами и опечатками;
- English и mixed Hebrew/English;
- фразы, разбитые на несколько сообщений;
- deixis: «это», «там», «тот job», «снова»;
- URL/path/code/error как entity slots;
- различение `status`, `explain`, `how_to`, `request_change` и `request_access`;
- отрицания и корректировки пользователя;
- benign warning против actual failure.

Предоставленные документы расходятся: topology snapshot описывает Stanza-based language routing, тогда как `NLP.md` — SpaCy/HebSpacy prototype. Новые данные следует ориентировать на фактический production pipeline после проверки `main`; не нужно возвращать архитектуру к устаревшему примеру.

Важно также устранить уже зафиксированный gap: deterministic data-path hints в snapshot дублируются и покрывают English/Russian, тогда как этот корпус преимущественно Hebrew. Для реального adoption Hebrew должен быть P0, а не дополнительной локализацией.

### 7.6 Использование для стиля

Стиль сотрудников поддержки можно извлечь, но только как policy, не как raw persona RAG:

- отвечать на языке пользователя;
- сохранять английские technical terms и команды;
- начинать с текущего статуса;
- быть коротким, спокойным и дружелюбным;
- не злоупотреблять emoji;
- не обвинять пользователя;
- завершать конкретной проверкой или следующим шагом.

Улучшенный шаблон ответа:

1. **Status:** что проверено и на какое время;
2. **Finding:** причина или честная граница неопределённости;
3. **Impact:** что затронуто;
4. **Next step:** что может сделать пользователь или что требует approval;
5. **Evidence:** 1–3 ключевых факта, при необходимости в раскрываемом блоке.

## 8. Изменения в LangGraph и memory architecture

### 8.1 Graph

- заменить single-type `resolve_target` концепцией typed multi-entity resolution;
- добавить service/workload/resource passports в `plan_context`;
- сделать source-specific deterministic playbooks до свободного tool loop;
- передавать в LLM bounded normalized evidence, а не raw logs/threads;
- добавить progress phases для `understand_request` и mandatory collection wave — реальные пользователи регулярно ждут диагностику и пишут повторные сообщения;
- добавить `handoff` result type с собранным evidence package, owner и требуемым authority.

### 8.2 L1/L2/L3

Трёхуровневая память полезна, но Teams-корпус выявляет обязательные дополнения:

- secret/PII sanitization должна применяться не только к tool output, но и к user messages, quotes и attachments;
- L2 не должен превращать текущий path, URL, credential или временную гипотезу в долгоживущий факт;
- L3 dialogue archive требует tenant/user/project ACL, retention/TTL, deletion workflow и privacy labels;
- stable runbooks, live evidence, personal conversation memory и verified incident memory должны храниться раздельно;
- retrieved historical support advice не может считаться инфраструктурным evidence;
- content hash/freshness/source должны сопровождать каждую operational fact record.

## 9. Приоритетный roadmap

### P0 — фундамент и безопасность

1. Проверить production `main` и зафиксировать реальный NLP/backend baseline.
2. Ввести typed entity model и service catalog.
3. Добавить Hebrew/English/mixed routing regression corpus.
4. Построить redaction/pseudonymization pipeline и privacy evaluation.
5. Разделить stable knowledge, live evidence, incident memory и conversation memory.
6. Ввести единый answer contract: facts, inference, action, authority, freshness.

### P1 — максимальное снижение нагрузки

1. Airflow + Kubernetes workload investigator.
2. Storage/mount/path/permission investigator.
3. GPU pool/queue/capacity service.
4. License availability service.
5. Service URL/owner/runbook catalog.
6. Typed parsers для внутренних Airflow/GitLab/GCP URL.

### P2 — инженерная поддержка

1. CI/CD, runner и registry collectors.
2. Docker image/SBOM/dependency compatibility service.
3. GCP resource/IAM/quota read-only adapter.
4. DNS/TLS/HTTP endpoint investigator.
5. Screenshot OCR и secure attachment processing.
6. Evidence-rich escalation/ticket handoff.

### P3 — контролируемые действия

Добавлять только после накопления read-only evidence и operational trust:

- retry/resubmit approved workload;
- controlled restart;
- predefined pool/template adjustment;
- approved access/ACL workflow;
- approved copy operation;
- installation/deployment workflows.

Для каждого действия обязательны RBAC, scope, dry-run где применимо, явное human approval, evidence freshness, identity revalidation, idempotency, audit и recovery plan. Delete и broad production changes не должны становиться «быстрыми» Telegram-командами.

## 10. Метрики успеха

Не измерять успех числом ответов бота. Нужны:

- intent routing macro-F1 отдельно для HE, EN и mixed;
- exact/typed entity resolution rate;
- evidence coverage и freshness;
- verified root-cause Top-1/Top-3 accuracy;
- доля корректных safe escalations;
- secret/PII leakage rate = 0 в release gate;
- time to qualified answer, а не time to first message;
- human touch rate и среднее число сообщений до resolution;
- повторное открытие кейса в течение заданного окна;
- доля советов, подтверждённых outcome evidence;
- user correction rate и incorporation latency.

## 11. Рекомендуемое решение

Не строить отдельного «Teams support clone» и не обучать persona на raw чатах. Использовать диалоги как источник реального demand map, языкового regression corpus и кандидатов в runbooks.

Целевая продуктовая формула:

> **Nerdush AI = multilingual support intake + typed entity resolution + live read-only evidence + deterministic investigation playbooks + concise explanation + safe HITL handoff/actions.**

Первый вертикальный slice должен объединить Airflow run, pod/job, GPU pool и storage path: именно здесь пересекается наибольшее число реальных вопросов, а существующие Check_MK/topology/host-passport возможности дают наиболее сильную стартовую базу.
