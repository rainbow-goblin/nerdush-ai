# Иврит: командные глаголы, которые MWT разбирает неверно

`בדוק` («проверь») разбирается Stanza как `ב` (ADP) + `דוק` (PROPN).
Лемма-override здесь бессилен: дефект в сегментации, а не в лемме.

Механизм обхода уже есть в схеме датасета — поле `pattern` у фразы.
Компилятор ставит `pattern_mode: manual` и не трогает разбор.

```yaml
schema: nerdush-intent-dataset/v2
action_id: host_status
language: he
phrase_sets:
  - id: command-verbs
    source: manual          # source_priorities.manual = 1000, выше всех
    priority: 100
    phrases:
      # вариант с разбиением MWT — то, что реально отдаёт рантайм
      - text: "בדוק את המצב הנוכחי של {host}"
        pattern:
          - {LOWER: "ב"}
          - {LOWER: "דוק"}
          - {LOWER: "את"}
          - {LOWER: "ה"}
          - {LEMMA: {REGEX: "(?i)^מצב$"}}
          - {LOWER: "ה"}
          - {LEMMA: {REGEX: "(?i)^נוכחי$"}}
          - {LOWER: "של"}
          - {IS_PUNCT: false, OP: "{1,1}"}
        slot_bindings:
          host: {pattern_index: 8, type: asset_ref, required: true, max_tokens: 1}
      # вариант без разбиения — страховка на случай другой сегментации
      - text: "בדוק את המצב הנוכחי של {host}"
        pattern:
          - {LOWER: "בדוק"}
          - {LOWER: "את"}
          - {LOWER: "ה"}
          - {LEMMA: {REGEX: "(?i)^מצב$"}}
          - {LOWER: "ה"}
          - {LEMMA: {REGEX: "(?i)^נוכחי$"}}
          - {LOWER: "של"}
          - {IS_PUNCT: false, OP: "{1,1}"}
        slot_bindings:
          host: {pattern_index: 7, type: asset_ref, required: true, max_tokens: 1}
```

Смысл: командный глагол закрепляется как литерал в обеих сегментациях,
остальная фраза остаётся на леммах. Правило перестаёт зависеть от того,
воспроизведёт ли рантайм ту же ошибку разбора.

Глаголы, требующие такой обработки: בדוק, הראה, תן, שלח, ספר, הצג.
Полный список нужно составить прогоном датасета и отбором токенов,
у которых первый значимый токен получил upos PROPN или ADP.
