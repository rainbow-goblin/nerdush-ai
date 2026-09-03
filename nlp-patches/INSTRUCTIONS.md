# Применение патчей NLP-маршрутизации

Четыре независимых коммита в формате `git format-patch`. Применяются строго
по порядку: 0003 меняет строки, введённые в 0001 и 0002.

Проверено: применяются на чистую копию архива `sources.zip`, после применения
`tests/test_nlp_routing.py` и `tests/test_nlp_compilation_gate.py` дают
15 passed, 3 skipped.

## 0. Подготовка

```bash
cd /path/to/nerdush-ai
git checkout main
git pull
git switch -c fix/nlp-routing-compilation
```

Патчи собраны относительно корня репозитория. Пути внутри:
`nerdush/config.py`, `nerdush/routing/*.py`, `tests/*.py`.

## 1. Сухой прогон

Сначала проверить все четыре без записи на диск:

```bash
for p in nlp-patches/*.patch; do
  git apply --check "$p" && echo "OK   $p" || echo "FAIL $p"
done
```

Если что-то показало `FAIL`, значит файл в `main` разошёлся с архивом,
который вы прислали. Тогда смотрите раздел «Если патч не ложится».

## 2. Применение

### Вариант А — с историей коммитов (рекомендуется)

```bash
git am nlp-patches/0001-*.patch
git am nlp-patches/0002-*.patch
git am nlp-patches/0003-*.patch
git am nlp-patches/0004-*.patch
```

Каждый патч станет отдельным коммитом с исходным сообщением.
При сбое: `git am --abort` возвращает в исходное состояние.

### Вариант Б — одним изменением в рабочем дереве

```bash
git apply nlp-patches/0001-*.patch
git apply nlp-patches/0002-*.patch
git apply nlp-patches/0003-*.patch
git apply nlp-patches/0004-*.patch
```

Откат: `git checkout -- .`

## 3. Что делает каждый патч

### 0001 — иврит перестаёт отказывать молча

`nerdush/routing/nlp_router.py`, 73 строки.

- Добавляет исключение `LinguisticBackendUnavailable`.
- `_document_for` больше не откатывается на `spacy.blank("he")`.
  Пустой конвейер не заполняет леммы, а `Matcher` с атрибутом `LEMMA`
  на таком документе **не бросает ошибку**, а возвращает пустой список.
  То есть отказ Stanza выглядел в логах как «пользователь спросил не по теме».
- В `route` добавлена обработка: при `require_hebrew_backend: false`
  возвращается причина `linguistic_backend_unavailable`
  вместо `no_pattern_matched`. При `true` поведение прежнее — падает наверх.

Перекомпиляция артефакта **не требуется**.

Проверка:

```bash
python -m pytest tests/test_nlp_routing.py -q
grep -n "linguistic_backend_unavailable" nerdush/routing/nlp_router.py
```

### 0002 — мост через пунктуацию

`nerdush/routing/nlp_compile.py`, 83 строки.

Добавляет `_punctuation_bridge()` и вставляет `{"IS_PUNCT": true, "OP": "*"}`
там, где знак препинания стоит между двумя значимыми токенами.
Патч затрагивает все три места сборки шаблона: `_lemma_pattern`,
ветку `exact` в `_pattern_for`, `_template_pattern_for`.

Возвращает 32 правила, которые не совпадали даже с собственной исходной фразой:
ru 16, en/es/pt/he по 4.

**Требует перекомпиляции артефакта** — см. шаг 5.

Проверка после перекомпиляции:

```bash
python - <<'EOF'
import yaml, json
d = yaml.safe_load(open("/data/nerdush/nlp-routing/actions.v2.yml", encoding="utf-8"))
bridges = sum(
    1 for r in d["rules"] for t in r["pattern"]
    if t.get("IS_PUNCT") is True and t.get("OP") == "*"
)
print("мостов в артефакте:", bridges)   # ожидается около 32
EOF
```

### 0003 — симметричные переопределения лемм

`nerdush/config.py`, `nerdush/routing/linguistic_backend.py`,
`nerdush/routing/nlp_compile.py`, `nerdush/routing/nlp_router.py`, 214 строк.

- Новое поле `NlpRoutingSettings.lemma_overrides: dict[str, dict[str, str]]`
  с валидацией: язык из `supported_languages`, ключи в нижнем регистре,
  лемма непустая.
- `apply_lemma_overrides()` в `linguistic_backend.py`, вызывается **обоими**
  бэкендами, то есть при компиляции.
- `_apply_runtime_lemma_overrides()` в маршрутизаторе — то же самое в рантайме.
  Симметрия обязательна: переопределение только на компиляции инвертирует
  дефект, каждое собранное правило перестанет совпадать в бою.
- `lemma_overrides`, `language_models`, `source_priorities`,
  `supported_languages` и параметры Stanza добавлены в `source_hash`.
  Смена таблицы или модели теперь инвалидирует артефакт.

Патч даёт только механизм. Сама таблица — шаг 4.

**Требует перекомпиляции артефакта.**

### 0004 — гейт сборки

`tests/test_nlp_compilation_gate.py`, новый файл, 214 строк.

Шесть тестов без фикстур, в стиле существующего `test_nlp_routing.py`.
`conftest.py` не нужен. Пять тестов работают без моделей;
round-trip по языкам и иврит пропускаются через `skip`,
если модель или Stanza не установлены.

Ключевой тест — `test_every_compiled_rule_matches_its_own_phrase`:
правило, не совпадающее с фразой, из которой собрано, валит сборку.
Именно он ловит класс дефектов из 0002.

## 4. Правка config.yml

В блок `agent.nlp_routing` (строка ~491, после `source_priorities`) добавить:

```yaml
    lemma_overrides:
      ru:
        покажи: показать
        покажите: показать
        показать: показать
        проверь: проверить
        проверьте: проверить
        проверить: проверить
        подскажи: подсказать
        подскажите: подсказать
        глянь: глянуть
        гляньте: глянуть
        кинь: кинуть
        киньте: кинуть
        скинь: скинуть
        скиньте: скинуть
        расскажи: рассказать
        расскажите: рассказать
        посмотри: посмотреть
        посмотрите: посмотреть
        дай: дать
        дайте: дать
```

Отступ — четыре пробела, как у соседних ключей блока.

**Форму `пришли` сознательно не включаю.** Модель даёт лемму `прийти`,
верная — `прислать`, но форма омонимична («они пришли»). Переопределение
здесь заменит одну неверную разметку другой. Такие фразы правильнее
переводить в ручной `pattern` на `LOWER` либо убирать из датасета.

Проверка синтаксиса и валидации до перезапуска:

```bash
python -c "
from nerdush.config import load_nlp_routing_settings
s = load_nlp_routing_settings('config.yml')
print('форм в таблице ru:', len(s.lemma_overrides.get('ru', {})))
"
```

Если валидатор ругается на регистр — это ожидаемо и правильно:
рантайм ищет по `token.text.lower()`.

## 5. Перекомпиляция артефакта

Нужна после 0002 и 0003. Требует все пять моделей и Stanza,
то есть выполняется внутри рабочего образа, а не на хосте.

```bash
python scripts/compile_nlp_routing.py --config config.yml
```

Ожидаемый вывод — строка вида `compiled_rules=827 output=...`.
Число правил не должно уменьшиться. `source_hash` в
`compilation-report.v2.json` обязан измениться относительно
`5e5c706f0bf75b383ff35fde7114b36418138908928732db890d90b4a956ffb0`
даже если датасеты не трогали — это подтверждает, что настройки
попали в хеш.

## 6. Приёмка

```bash
python -m pytest tests/test_nlp_routing.py tests/test_nlp_compilation_gate.py -q
```

Ожидается: тесты `test_nlp_routing.py` зелёные,
`test_every_compiled_rule_matches_its_own_phrase` зелёный для тех языков,
чьи модели установлены.

До перекомпиляции гейт **упадёт** на en и ru — это правильное поведение,
он видит старый артефакт с мёртвыми правилами. Порядок такой:
применить патчи, поправить конфиг, перекомпилировать, затем прогнать тесты.

Ручная проверка русского после перекомпиляции:

```bash
python - <<'EOF'
import asyncio
from nerdush.config import load_nlp_routing_settings
from nerdush.routing import NlpRouter
router = NlpRouter(load_nlp_routing_settings("config.yml"))
for text in ["Покажи статус", "Покажите статус",
             "Проверь, всё ли работает", "Проверьте, всё ли работает"]:
    d = asyncio.run(router.route(text, language="ru"))
    print(f"{text!r:34} -> {d.path_id} ({d.reason})")
EOF
```

Все четыре должны дать детерминированный маршрут, а не `fallback_conversation`.
До патчей проходили только первая и третья.

## 7. Если патч не ложится

Значит файл в `main` отличается от присланного архива. Порядок действий:

```bash
git apply --3way nlp-patches/0003-*.patch
```

При конфликте разметка стандартная, разрешается вручную.
Если и это не проходит — покажите текущий файл из `main`,
пересоберу патч под него.

Альтернатива для точечной сверки: каждый патч читаемый,
изменения помечены `+` и содержат комментарии, объясняющие причину.

## 8. Что осталось незакрытым

- **Иврит, командные глаголы.** `בדוק` разбирается Stanza как `ב` + `דוק`.
  Дефект сегментации, переопределение леммы его не берёт. Обход —
  ручные `pattern` в датасете, см. `hebrew_command_verbs.md`.
- **Иврит, пакет модели.** `default_fast` даёт лемму, равную словоформе,
  в 80.9% случаев. До замены на полный пакет иврит остаётся поиском
  точных форм.
- **Широкий `except` в маршрутизаторе.** Программная ошибка внутри
  маршрутизации деградирует в `fallback_conversation` так же тихо,
  как раньше отказ иврита. Тот же класс дефекта, отдельная задача.
- **Артефакт в репозитории.** `routing/nlp/compiled/actions.v2.yml` —
  заглушка на 114 байт. Гейту в CI нужен либо шаг компиляции,
  либо зафиксированный артефакт.
- **Нестабильные `rule_id`** и неполный детектор конфликтов —
  из предыдущего разбора, в этих патчах не трогал.
