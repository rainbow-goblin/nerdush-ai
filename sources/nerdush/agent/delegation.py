from __future__ import annotations

import re

_DELEGATION_LEVEL_RE = re.compile(
    # A following dash is normal punctuation in directives such as
    # "E2-анализ" / "E3-analysis". A preceding dash remains prohibited so
    # identifiers such as "host-e3-cache" are not treated as escalation.
    r"(?<![A-Za-z0-9_-])E([234])(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

_CHECKMK_RE = re.compile(r"\bcheck[_ -]?mk\b", re.IGNORECASE)
_CURRENT_DATA_RE = re.compile(
    r"(?:"
    r"актуальн|текущ(?:ие|их|им|его)?\s+данн|"
    r"current\s+(?:check[_ -]?mk\s+)?data|live\s+(?:monitoring\s+)?data|"
    r"נתונים\s+עדכניים|מצב\s+נוכחי|"
    r"datos\s+actuales|estado\s+actual|"
    r"dados\s+atuais|estado\s+atual"
    r")",
    re.IGNORECASE,
)
_MONITORING_TERM_RE = re.compile(
    r"(?:\bhost\b|\bservices?\b|\bdowntime\b|\bparents?\b|\bchildren\b|"
    r"\bstate\s+changes?\b|\bnode[A-Za-z0-9._-]*\d\b|"
    r"\bхост\w*\b|\bсервис\w*\b|\bуз(?:ел|ла|лу|лы|лов)\b|"
    r"שירותים|שרת|השבתה|"
    r"servicios?|servidor|serviços?|nodo|estado)",
    re.IGNORECASE,
)
_LABELED_HOST_RE = re.compile(
    r"(?:\bhost|\bхост|\bузел|שרת|servidor|nodo|nó)\s*[:=]?\s*"
    r"([A-Za-z0-9](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9])?)",
    re.IGNORECASE,
)
_IPV4_SELECTOR_RE = re.compile(
    r"(?<![0-9.])((?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?)(?![0-9.])"
)
_MAC_SELECTOR_RE = re.compile(
    r"(?<![0-9A-Fa-f])((?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2})(?![0-9A-Fa-f])"
)
_HOSTLIKE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9._-])"
    r"([A-Za-z][A-Za-z0-9._-]{0,126}\d[A-Za-z0-9._-]{0,126})"
    r"(?![A-Za-z0-9._-])"
)

DELEGATION_BASELINE_TOOLS = (
    "get_host_context",
    "get_problem_services",
    "get_recent_state_changes",
    "get_downtime_problems",
)

_NON_HOST_TOKENS = {
    "e2",
    "e3",
    "e4",
    "l2",
    "check_mk",
    "check-mk",
    "state",
    "status",
    "service",
    "services",
    "context",
}


def explicit_delegation_level(user_text: str) -> str | None:
    """Return the last standalone E2/E3/E4 directive in the current request."""

    matches = list(_DELEGATION_LEVEL_RE.finditer(str(user_text)))
    if not matches:
        return None
    return f"E{matches[-1].group(1)}"


def delegation_requires_live_evidence(user_text: str) -> bool:
    """Identify explicit monitoring requests that require current tool evidence."""

    text = str(user_text)
    if _CHECKMK_RE.search(text):
        return True
    monitoring_terms = _MONITORING_TERM_RE.findall(text)
    return bool(_CURRENT_DATA_RE.search(text) and monitoring_terms) or len(
        monitoring_terms
    ) >= 2



def extract_host_candidate(user_text: str) -> str | None:
    """Extract an explicit host-like identifier without inventing a resolution."""

    text = str(user_text)
    for pattern in (_IPV4_SELECTOR_RE, _MAC_SELECTOR_RE):
        if match := pattern.search(text):
            return match.group(1)
    for match in _HOSTLIKE_TOKEN_RE.finditer(text):
        candidate = match.group(1).rstrip(".,;:!?)]}-–—")
        if candidate.casefold() not in _NON_HOST_TOKENS:
            return candidate
    labeled = _LABELED_HOST_RE.search(text)
    if labeled:
        candidate = labeled.group(1).rstrip(".,;:!?)]}-–—")
        if candidate.casefold() not in _NON_HOST_TOKENS:
            return candidate
    return None


def delegation_baseline_arguments(host: str) -> dict[str, dict[str, object]]:
    """Return the canonical safe Check_MK baseline for one exact host."""

    return {
        "get_host_context": {"host": host},
        "get_problem_services": {
            "host": host,
            "hard_state_only": False,
            "unacknowledged_only": False,
            "exclude_downtime": False,
            "limit": 100,
        },
        "get_recent_state_changes": {
            "minutes": 60,
            "host": host,
            "problems_only": True,
            "limit": 50,
        },
        "get_downtime_problems": {"host": host, "limit": 100},
    }


def delegation_failure_answer(user_text: str, level: str, error: str) -> str:
    """Explain a delegation constraint without exposing internal error codes."""

    detail = str(error or "delegation_failed")
    text = str(user_text)
    if detail in {"no_available_delegation_model", "no_configured_delegation_model"}:
        messages = {
            "he": (
                f"לא ניתן לבצע ניתוח ברמה {level}: לאף אחת מהמודלים שהוגדרו "
                "לרמה זו אין כרגע חיבור זמין. הבדיקה נעצרה לפני איסוף נתונים מיותר."
            ),
            "ru": (
                f"Анализ уровня {level} сейчас недоступен: ни у одной из моделей, "
                "настроенных для этого уровня, нет рабочего подключения. "
                "Расследование остановлено до лишнего сбора данных."
            ),
            "pt": (
                f"A análise de nível {level} não está disponível: nenhum dos "
                "modelos configurados para este nível possui uma conexão ativa. "
                "A investigação foi interrompida antes da coleta desnecessária de dados."
            ),
            "es": (
                f"El análisis de nivel {level} no está disponible: ninguno de los "
                "modelos configurados para este nivel tiene una conexión activa. "
                "La investigación se detuvo antes de recopilar datos innecesarios."
            ),
            "en": (
                f"{level} analysis is currently unavailable: none of the models "
                "configured for this level has an active connection. The investigation "
                "stopped before collecting unnecessary evidence."
            ),
        }
        if re.search(r"[\u0590-\u05ff]", text):
            return messages["he"]
        if re.search(r"[\u0400-\u04ff]", text):
            return messages["ru"]
        lowered = text.casefold()
        if any(token in lowered for token in (" responda ", " português", "portugues")):
            return messages["pt"]
        if any(token in lowered for token in (" responde ", " español", "espanol")):
            return messages["es"]
        return messages["en"]
    if detail == "insufficient_evidence_for_delegation":
        messages = {
            "he": f"לא ניתן להשלים ניתוח ברמה {level}, משום שנתוני התשתית הנדרשים אינם זמינים.",
            "ru": f"Невозможно завершить анализ уровня {level}: необходимые инфраструктурные данные недоступны.",
            "pt": f"Não foi possível concluir a análise de nível {level}: os dados de infraestrutura necessários não estão disponíveis.",
            "es": f"No se pudo completar el análisis de nivel {level}: los datos de infraestructura necesarios no están disponibles.",
            "en": f"The {level} analysis could not be completed because the required infrastructure evidence is unavailable.",
        }
        if re.search(r"[\u0590-\u05ff]", text):
            return messages["he"]
        if re.search(r"[\u0400-\u04ff]", text):
            return messages["ru"]
        lowered = text.casefold()
        if any(token in lowered for token in (" responda ", " português", "portugues")):
            return messages["pt"]
        if any(token in lowered for token in (" responde ", " español", "espanol")):
            return messages["es"]
        return messages["en"]
    configuration_error = detail in {
        "delegation_not_enabled",
        "delegation_level_not_allowed",
        "delegation_level_not_configured",
        "invalid_delegation_level",
        "consult_model_not_available",
    }
    if re.search(r"[\u0590-\u05ff]", text):
        return (
            f"לא ניתן לבצע ניתוח ברמה {level}: רמת הניתוח או המודל שלה אינם מוגדרים."
            if configuration_error
            else f"לא ניתן היה להשלים את הניתוח ברמה {level} עקב תקלה זמנית במודל."
        )
    if re.search(r"[\u0400-\u04ff]", text):
        return (
            f"Анализ уровня {level} не выполнен: этот уровень или его модель не настроены."
            if configuration_error
            else f"Анализ уровня {level} не удалось завершить из-за временной ошибки модели."
        )
    lowered = text.casefold()
    if any(
        token in lowered
        for token in (" responda ", " português", "portugues", " análise", "analise")
    ):
        return (
            f"A análise de nível {level} não foi executada porque o nível ou seu modelo não estão configurados."
            if configuration_error
            else f"Não foi possível concluir a análise de nível {level} devido a uma falha temporária do modelo."
        )
    if any(
        token in lowered
        for token in (" responde ", " español", "espanol", " análisis", "analisis")
    ):
        return (
            f"El análisis de nivel {level} no se ejecutó porque el nivel o su modelo no están configurados."
            if configuration_error
            else f"No se pudo completar el análisis de nivel {level} por un fallo temporal del modelo."
        )
    return (
        f"The {level} analysis was not run because this level or its model is not configured."
        if configuration_error
        else f"The {level} analysis could not be completed because of a temporary model failure."
    )


def operational_failure_answer(user_text: str, error: str) -> str:
    """Explain an infrastructure constraint without exposing internal codes."""

    detail = str(error or "request_cannot_be_completed")
    text = str(user_text)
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
