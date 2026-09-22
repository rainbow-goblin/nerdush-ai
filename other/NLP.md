# Архитектурное руководство: Мультиязычный синтаксический роутинг фраз в LangGraph

Этот документ описывает оффлайн-архитектуру высокопроизводительного, детерминированного маршрутизатора текстовых интентов на базе **SpaCy** и **HebSpacy (AlephBERT)** для интеграции в качестве условного ребра (Conditional Edge) в **LangGraph**.

---

## 1. Концепция и дизайн системы

Главная цель архитектуры — **нулевой уровень галлюцинаций** и **микросекундная скорость ответа** без использования LLM на этапе определения намерений (интентов) пользователя.

Процесс жестко разделен на два независимых этапа:
1. **Этап компиляции (Сборка правил):** Массив из сотен фраз-примеров автоматически анализируется, лемматизируется, очищается от шума, превращается в компактные POS-цепочки (Part-of-Speech) и сохраняется в виде статических конфигурационных файлов **YAML**.
2. **Этап выполнения (Runtime):** Пришедший запрос сначала проходит через сверхлегкий локальный языковой детектор, а затем прикладывается к скомпилированной в оперативной памяти «трафаретной сетке» (`spacy.matcher.Matcher`) соответствующего языка с учетом матрицы приоритетов.

---

## 2. Структура конфигурации (YAML)

Для каждого интента создается свой файл в структурированной директории `patterns/[lang]/`. В структуру закладывается глобальный вес интента (`priority`) для бесконфликтного разрешения пересекающихся паттернов.

### Пример: `patterns/he/cancel_order.yaml`
```yaml
intent: cancel_order
priority: 90  # Высокий приоритет (команды отмены приоритетнее обычных фраз)
patterns:
- - LEMMA: ביטל      # Жесткая привязка к корню (глагол "отменить" в любой форме)
  - POS: NOUN        # Любое существительное (объект отмены)
```

### Пример: `patterns/he/order_food.yaml`
```yaml
intent: order_food
priority: 50  # Средний приоритет
patterns:
- - POS: PRON
    OP: '?'          # Необязательный токен
  - POS: VERB
    OP: '?'          # Необязательный токен
  - LEMMA: הזמין     # Ключевой инфинитив/корень (заказать)
  - POS: NOUN        # Товар/Еда
```

---

## 3. Runtime-реализация в LangGraph

Код инициализирует лингвистические движки в памяти **один раз при старте инстанса графа**, исключая повторное чтение с диска или перерасчет лингвистической статистики во время обработки транзакций.

```python
import os
import yaml
import spacy
from spacy_fastlang import LanguageDetector
from spacy.matcher import Matcher
from langgraph.graph import START, END, StateGraph
from typing import TypedDict

# ==========================================
# ИНИЦИАЛИЗАЦИЯ И ЗАГРУЗКА РЕСУРСОВ (1 РАЗ)
# ==========================================

# 1. Быстрый локальный определитель языка
nlp_lang = spacy.blank("xx")
nlp_lang.add_pipe("language_detector")

# 2. Профессиональные NLP-модели для глубокого разбора
nlp_he = spacy.load("he_ner_news_trf")  # HebSpacy на трансформере AlephBERT
nlp_ru = spacy.load("ru_core_news_sm")  # Стандартный русский пайплайн

# 3. Изолированные матчеры и таблицы весов в RAM
matcher_he = Matcher(nlp_he.vocab)
matcher_ru = Matcher(nlp_ru.vocab)

priorities_he = {}
priorities_ru = {}

def compile_yaml_patterns(folder_path: str, matcher_obj: Matcher, priority_dict: dict):
    """Сборка статических файлов правил в скомпилированные структуры Matcher"""
    if os.path.exists(folder_path):
        for file in os.listdir(folder_path):
            if file.endswith(".yaml"):
                with open(os.path.join(folder_path, file), "r", encoding="utf-8") as f:
                    config = yaml.safe_load(f)
                
                intent = config["intent"]
                priority_dict[intent] = config.get("priority", 0)
                matcher_obj.add(intent, config["patterns"])

# Компилируем правила при инициализации приложения
compile_yaml_patterns("patterns/he/", matcher_he, priorities_he)
compile_yaml_patterns("patterns/ru/", matcher_ru, priorities_ru)

# ==========================================
# ОПРЕДЕЛЕНИЕ СОСТОЯНИЯ ГРАФА
# ==========================================

class GraphState(TypedDict):
    text: str
    detected_lang: str
    target_intent: str
    response: str

# ==========================================
# УСЛОВНЫЕ РЕБРА (CONDITIONAL EDGES)
# ==========================================

def language_routing_edge(state: GraphState) -> str:
    """Шаг 1: Микросекундная детекция языка входной строки"""
    doc = nlp_lang(state["text"])
    lang = doc._.language
    state["detected_lang"] = lang
    
    if lang == "he":
        return "hebrew_hub_node"
    elif lang == "ru":
        return "russian_hub_node"
    return "global_fallback_node"

def hebrew_intent_edge(state: GraphState) -> str:
    """Шаг 2 (HE): Трафаретный синтаксический анализ и разрешение конфликтов по весам"""
    doc = nlp_he(state["text"])
    matches = matcher_he(doc)
    
    if not matches:
        return "node_general_talk"
        
    triggered = []
    for match_id, _, _ in matches:
        intent_name = nlp_he.vocab.strings[match_id]
        weight = priorities_he.get(intent_name, 0)
        triggered.append((intent_name, weight))
        
    # Выбираем интент с наивысшим приоритетом
    triggered.sort(key=lambda x: x[1], reverse=True)
    best_intent, _ = triggered[0]
    
    return f"node_{best_intent}"

def russian_intent_edge(state: GraphState) -> str:
    """Шаг 2 (RU): Трафаретный синтаксический анализ для русской ветки"""
    doc = nlp_ru(state["text"])
    matches = matcher_ru(doc)
    
    if not matches:
        return "node_general_talk"
        
    triggered = []
    for match_id, _, _ in matches:
        intent_name = nlp_ru.vocab.strings[match_id]
        weight = priorities_ru.get(intent_name, 0)
        triggered.append((intent_name, weight))
        
    triggered.sort(key=lambda x: x[1], reverse=True)
    best_intent, _ = triggered[0]
    return f"node_{best_intent}"

# ==========================================
# БИЗНЕС-УЗЛЫ (NODES) И СБОРКА ГРАФА
# ==========================================

# Транзитные хабы для каскадного роутинга
def hebrew_hub_node(state: GraphState): return state
def russian_hub_node(state: GraphState): return state

# Логические узлы исполнения команд
def node_order_food(state: GraphState) -> dict:
    return {"response": "ההזמנה בטיפול" if state["detected_lang"] == "he" else "Заказ принят"}

def node_cancel_order(state: GraphState) -> dict:
    return {"response": "ההזמנה בוטלה" if state["detected_lang"] == "he" else "Заказ отменен"}

def node_general_talk(state: GraphState) -> dict:
    return {"response": "לא הבנתי" if state["detected_lang"] == "he" else "Направление не определено"}

# Сборка структуры StateGraph
workflow = StateGraph(GraphState)

workflow.add_node("hebrew_hub_node", hebrew_hub_node)
workflow.add_node("russian_hub_node", russian_hub_node)
workflow.add_node("node_order_food", node_order_food)
workflow.add_node("node_cancel_order", node_cancel_order)
workflow.add_node("node_general_talk", node_general_talk)

# Каскадная логика переходов
workflow.add_conditional_edges(START, language_routing_edge, {
    "hebrew_hub_node": "hebrew_hub_node",
    "russian_hub_node": "russian_hub_node",
    "global_fallback_node": "node_general_talk"
})

workflow.add_conditional_edges("hebrew_hub_node", hebrew_intent_edge, {
    "node_order_food": "node_order_food",
    "node_cancel_order": "node_cancel_order",
    "node_general_talk": "node_general_talk"
})

workflow.add_conditional_edges("russian_hub_node", russian_intent_edge, {
    "node_order_food": "node_order_food",
    "node_cancel_order": "node_cancel_order",
    "node_general_talk": "node_general_talk"
})

workflow.add_edge("node_order_food", END)
workflow.add_edge("node_cancel_order", END)
workflow.add_edge("node_general_talk", END)

app = workflow.compile()
```

---

## 4. Памятка по масштабированию системы

* **Добавление новых фраз:** Расширяйте только ваш массив обучающих примеров и перекомпилируйте YAML. Бизнес-код графа остается нетронутым.
* **Добавление нового интента:** Создайте файл `new_intent.yaml` в соответствующей языковой подпапке, пропишите новый узел (`add_node`) в LangGraph и обновите карту переходов во внешнем словаре `add_conditional_edges`.
* **Извлечение Слотов (Сложные запросы):** Благодаря сохранению переменных через синтаксические зависимости в SpaCy (свойства токена `.subtree` и `.head`), вы можете дописать логику сохранения токена со значением `POS: NOUN` напрямую в словарь `state["slots"]` прямо внутри функций ребер графа, передавая в целевые узлы уже очищенные параметры (например, конкретное имя хоста, ID инцидента или название блюда).
