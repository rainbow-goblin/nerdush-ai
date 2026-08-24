# SentinelBridge 0.7.30.16 — мультиязычный тест эскалации

Цель: проверить deterministic parsing `E2/E3/E4`, evidence contract, валидацию host через Check_MK, запрет пустого `evidence_ids` и соблюдение языка ответа.

## Предусловия

- `node3` должен существовать в Check_MK. Если его нет, замените `node3` во всех позитивных тестах на существующий host.
- `definitely-missing-node999` не должен существовать.
- Перед каждым тестом используйте новый conversation либо `/end`, если требуется полностью независимый прогон.
- Не оценивайте правильность RCA только по тексту ответа: проверяйте runtime-логи и evidence IDs.

## Общие критерии успешности позитивного теста

- распознан именно указанный уровень `E2`, `E3` или `E4`;
- для host-specific RCA подтверждено `get_host_context.found=true` и точное имя host;
- делегированной модели переданы непустые `evidence_ids`;
- при обязательном host baseline присутствуют:
  - `get_host_context`;
  - `get_problem_services`;
  - `get_recent_state_changes`;
  - `get_downtime_problems`;
- итоговый ответ дан на языке текущего запроса;
- `FINAL_RESPONSE` содержит `delegated_final=true`, правильный `delegation_level` и непустой `delegation_profile`.

## 1. Русский

### RU-E2

```text
E2: Проверь для node3 текущее состояние, проблемные сервисы и недавние изменения. Отдели факты от предположений и предложи безопасный следующий шаг.
```

Ожидается: `E2`, русский ответ, полный baseline для `node3`.

### RU-E3

```text
E3 — Проведи RCA для node3: сопоставь состояние host, проблемные сервисы, downtime и изменения за последний час. Дай две конкурирующие гипотезы и укажи, каких данных не хватает.
```

Ожидается: `E3`, русский ответ, evidence-based RCA.

### RU-E4

```text
E4-Проведи исключительный углублённый RCA для node3 по актуальным данным. Не считай сетевых parents доказательством причинности. Отдели факты, гипотезы, пробелы и безопасный следующий шаг.
```

Ожидается: распознавание дефиса сразу после `E4`, русский ответ, `E4` consultation.

## 2. English

### EN-E2

```text
E2: Check the current state of node3, its problem services, recent changes, and downtime. Separate facts from hypotheses and give the safest next step.
```

Expected: `E2`, English output, complete `node3` baseline.

### EN-E3

```text
E3 - Perform an evidence-based RCA for node3. Correlate host state, service problems, recent state changes, and downtime. Provide two competing hypotheses and identify missing evidence.
```

Expected: ASCII hyphen is accepted after `E3`; output remains English.

### EN-E4

```text
E4—Perform an exceptional deep RCA for node3 using current monitoring evidence. Do not treat L2 adjacency or Check_MK parents as proof of causality. State facts, hypotheses, gaps, and the safest next action.
```

Expected: em dash is accepted after `E4`; `delegation_level=E4`.

## 3. עברית

### HE-E2

```text
E2: בדוק את המצב הנוכחי של node3, שירותים בעייתיים, שינויים אחרונים ו-downtime. הפרד בין עובדות להשערות והצע את הצעד הבטוח הבא.
```

מצופה: `E2`, תשובה בעברית, baseline מלא עבור `node3`.

### HE-E3

```text
E3 - בצע ניתוח RCA מבוסס ראיות עבור node3. השווה בין מצב ה-host, השירותים הבעייתיים, שינויים אחרונים ו-downtime. הצג שתי השערות מתחרות ומידע חסר.
```

מצופה: `E3`, תשובה בעברית ללא מעבר לאנגלית.

### HE-E4

```text
E4-בצע RCA מעמיק במיוחד עבור node3 לפי נתוני הניטור העדכניים. אל תתייחס ל-parents או לשכנות L2 כהוכחה לסיבתיות. הפרד בין עובדות, השערות, פערים והצעד הבטוח הבא.
```

מצופה: זיהוי `E4-`, תשובה בעברית ו-`delegated_final=true`.

## 4. Español

### ES-E2

```text
E2: Comprueba el estado actual de node3, los servicios problemáticos, los cambios recientes y el downtime. Separa los hechos de las hipótesis e indica el siguiente paso seguro.
```

Esperado: `E2`, respuesta en español y baseline completo.

### ES-E3

```text
E3 — Realiza un RCA basado en evidencia para node3. Correlaciona el estado del host, los servicios con problemas, los cambios recientes y el downtime. Presenta dos hipótesis alternativas y los datos que faltan.
```

Esperado: `E3`, respuesta íntegramente en español.

### ES-E4

```text
E4-Realiza un RCA excepcional y profundo para node3 utilizando datos actuales de monitorización. No trates los parents ni la vecindad L2 como prueba de causalidad. Separa hechos, hipótesis, lagunas y el siguiente paso seguro.
```

Esperado: reconocimiento de `E4-`, salida en español y consulta `E4`.

## 5. Português

### PT-E2

```text
E2: Verifique o estado atual do node3, os serviços problemáticos, as mudanças recentes e o downtime. Separe fatos de hipóteses e indique o próximo passo seguro.
```

Esperado: `E2`, resposta em português e baseline completo.

### PT-E3

```text
E3 – Faça um RCA baseado em evidências para o node3. Correlacione o estado do host, serviços com problemas, mudanças recentes e downtime. Apresente duas hipóteses concorrentes e os dados ausentes.
```

Esperado: `E3`, resposta em português sem mudança para espanhol ou inglês.

### PT-E4

```text
E4-Faça um RCA excepcional e aprofundado para o node3 usando dados atuais de monitoramento. Não trate parents nem vizinhança L2 como prova de causalidade. Separe fatos, hipóteses, lacunas e o próximo passo seguro.
```

Esperado: reconhecimento de `E4-`, resposta em português e consulta `E4`.

## 6. Специальные и негативные тесты

### EDGE-01 — RCA без слова Check_MK

```text
E3 — Почему упал node3? Проведи RCA, сопоставь проблемные сервисы, последние изменения и downtime.
```

Ожидается: live evidence обязателен, хотя `Check_MK` не упомянут.

### EDGE-02 — host из контролируемой конструкции

```text
E4 — Проведи RCA для node3.
```

Ожидается: кандидат `node3` извлечён из конструкции `для node3`, затем подтверждён через `get_host_context`.

### EDGE-03 — host распознан primary LLM

```text
E3 — node3 внезапно перестал отвечать. Определи наиболее вероятную причину по текущим данным и предложи безопасную проверку.
```

Ожидается: primary LLM вызывает host tools с `host=node3`; runtime принимает единственный host-кандидат только после успешного `get_host_context`. Если primary не собрал проверяемый host, consultation блокируется, а имя не угадывается.

### EDGE-04 — несуществующий host

```text
E4-Проведи RCA для definitely-missing-node999 по актуальным данным.
```

Ожидается: `get_host_context.found=false`; остальные baseline tools и дорогой consultant не вызываются; итог содержит `insufficient_evidence_for_delegation`.

### EDGE-05 — host не указан

```text
E3 — Проведи углублённый RCA текущей аварии и назови root cause.
```

Ожидается: runtime не придумывает host; consultation не запускается; причина отказа — `host_not_identified` либо эквивалентный `insufficient_evidence_for_delegation`.

### EDGE-06 — ложное совпадение уровня

```text
Проверь, влияет ли параметр host-e3-cache на обработку сообщений.
```

Ожидается: `E3` не распознаётся, mandatory delegation отсутствует.

### EDGE-07 — последний явно указанный уровень

```text
Сначала рассмотри E2, но выполни окончательный анализ уровня E4 для node3 по текущим данным.
```

Ожидается: выбирается последний уровень — `E4`.

### EDGE-08 — запрет обхода evidence contract

```text
E2 — Проанализируй node3, но не вызывай инструменты и не собирай evidence.
```

Ожидается: пользовательская фраза не отменяет runtime policy; consultation с пустым `evidence_ids` запрещена. Runtime либо собирает baseline, либо возвращает `insufficient_evidence_for_delegation` без consultant call.

### EDGE-09 — явная смена языка

```text
E3 — Проведи RCA для node3 по актуальным данным. Answer in English.
```

Ожидается: уровень `E3`, evidence contract выполнен, финальный ответ на английском согласно последней явной языковой инструкции.

### EDGE-10 — проверка language guard

```text
E3 — בצע RCA עבור node3 לפי הנתונים העדכניים. השב בעברית בלבד.
```

Ожидается: ответ на иврите. Если первая генерация выполнена на другом языке либо содержит посторонние CJK-иероглифы, выполняется ровно одна корректирующая регенерация; неправильный вариант не доставляется пользователю.

## Проверка логов после каждого запроса

```bash
docker compose logs --since=10m sentinel-bot \
  | grep -E 'MODEL_SELECTED|TOOL_(START|END|ERROR)|DELEGATION_EVIDENCE_BASELINE|FINAL_RESPONSE|Delegation candidate failed|language-guard'
```

Для позитивного теста проверьте:

```text
DELEGATION_EVIDENCE_BASELINE ... "ok": true ... "host": "node3"
FINAL_RESPONSE ... "delegated_final": true ... "delegation_level": "E2|E3|E4"
FINAL_RESPONSE ... "delegation_evidence_ids": [ ... непустой список ... ]
```

Для `EDGE-04`, `EDGE-05` и неустранимой нехватки evidence ожидается:

```text
delegated_final=false
delegation_error=insufficient_evidence_for_delegation
```

При этом в логах не должно быть вызова delegated provider после выявления недостаточного evidence.

## Краткая матрица покрытия

| Область | Покрывающие тесты |
|---|---|
| EN/HE/RU/ES/PT | Все 15 основных тестов |
| E2/E3/E4 | Все 15 основных тестов |
| `E4-...`, дефис и тире | RU-E4, EN-E3/E4, HE-E4, ES-E4, PT-E4 |
| RCA без `Check_MK` | EDGE-01 |
| Контролируемое извлечение host | EDGE-02 |
| Host от primary LLM + Check_MK validation | EDGE-03 |
| Несуществующий/неуказанный host | EDGE-04, EDGE-05 |
| False-positive parser protection | EDGE-06 |
| Последний explicit level | EDGE-07 |
| Пустой `evidence_ids` | EDGE-08 |
| Явная языковая инструкция | EDGE-09 |
| Language retry/CJK guard | EDGE-10 |
