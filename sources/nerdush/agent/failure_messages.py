"""User-facing operational failure messages."""

import re


def continuity_failure_answer(user_text: str) -> str:
    """Explain a preserved but temporarily unavailable conversation window."""
    if re.search(r"[\u0400-\u04ff]", user_text):
        return "История сохранена. Подготовка контекста разговора ещё не завершена; состояние архивирования доступно через /chat_status."
    if re.search(r"[\u0590-\u05ff]", user_text):
        return "ההיסטוריה נשמרה. הכנת ההקשר טרם הושלמה; מצב הארכיון זמין דרך /chat_status."
    return "Conversation history is preserved. Context preparation is unfinished; archive status is available through /chat_status."


def operational_failure_answer(user_text: str, error: str) -> str:
    """Explain an infrastructure constraint without exposing internal codes."""

    detail = str(error or "request_cannot_be_completed")
    text = str(user_text)
    if detail == "model_input_budget_exceeded":
        if re.search(r"[\u0400-\u04ff]", text):
            return "Запрос превысил доступный бюджет контекста. История сохранена; отказ модели-провайдера не зафиксирован."
        if re.search(r"[\u0590-\u05ff]", text):
            return "הבקשה חרגה מתקציב ההקשר. ההיסטוריה נשמרה; לא נרשם כשל אצל ספק המודל."
        return "The request exceeded the available context budget. Conversation history is preserved; no model-provider failure was recorded."
    identity_problem = detail in {
        "host_identity_ambiguous",
        "host_identity_not_found",
        "host_identity_not_authoritative",
        "multiple_host_identities_in_request",
        "target_not_identified",
    }
    route_problem = detail in {
        "route_not_available",
        "target_resolution_tool_unavailable",
        "inventory_locator_unavailable",
        "checkmk_locator_unavailable",
    }
    if re.search(r"[\u0590-\u05ff]", text):
        if identity_problem:
            return "לא ניתן לזהות מארח יחיד מהשם או מהכתובת שסופקו."
        if route_problem:
            return "המארח זוהה, אך אין עבורו מקור נתונים מתאים לבקשה זו."
        return "לא ניתן להשלים את הבקשה משום שמקור הנתונים הנדרש אינו זמין כרגע."
    if re.search(r"[\u0400-\u04ff]", text):
        if identity_problem:
            return "По указанному имени или адресу не удалось однозначно определить хост."
        if route_problem:
            return "Хост определён, но для этого запроса у него нет подходящего источника данных."
        return "Запрос не выполнен: необходимый источник инфраструктурных данных сейчас недоступен."
    lowered = text.casefold()
    if any(token in lowered for token in (" português", "portugues", " responda ")):
        if identity_problem:
            return "Não foi possível identificar um único host pelo nome ou endereço informado."
        if route_problem:
            return "O host foi identificado, mas não possui uma fonte de dados adequada para esta solicitação."
        return "A solicitação não pôde ser concluída porque a fonte de dados necessária está indisponível."
    if any(token in lowered for token in (" español", "espanol", " responde ")):
        if identity_problem:
            return "No se pudo identificar un único host con el nombre o la dirección proporcionados."
        if route_problem:
            return "El host fue identificado, pero no dispone de una fuente de datos adecuada para esta solicitud."
        return "La solicitud no pudo completarse porque la fuente de datos necesaria no está disponible."
    if identity_problem:
        return "The supplied name or address does not identify one unique host."
    if route_problem:
        return "The host was identified, but it has no suitable data source for this request."
    return "The request could not be completed because the required infrastructure data source is unavailable."

