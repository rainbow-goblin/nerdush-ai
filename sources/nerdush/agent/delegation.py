from __future__ import annotations

import re

_DELEGATION_LEVEL_RE = re.compile(
    # A following dash is normal punctuation in directives such as
    # "E2-анализ" / "E3-analysis". A preceding dash remains prohibited so
    # identifiers such as "host-e3-cache" are not treated as escalation.
    r"(?<![A-Za-z0-9_-])E([234])(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

_HIDDEN_REASONING_PATTERNS = (
    re.compile(
        r"^\s*here(?:'|’)s\s+(?:a|my|the)\s+thinking\s+process\b", re.IGNORECASE
    ),
    re.compile(r"^\s*(?:my\s+)?thinking\s+process\s*:", re.IGNORECASE),
    re.compile(r"<\s*/?\s*think\s*>", re.IGNORECASE),
    re.compile(r"^\s*hidden\s+reasoning\s*:", re.IGNORECASE),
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


def contains_hidden_reasoning(text: str) -> bool:
    """Detect known provider markers that must never reach the user."""

    value = str(text)
    return any(pattern.search(value) for pattern in _HIDDEN_REASONING_PATTERNS)


def delegation_failure_answer(user_text: str, level: str, error: str) -> str:
    """Return a deterministic same-script operational failure message."""

    detail = str(error or "delegation_failed")
    text = str(user_text)
    if re.search(r"[\u0590-\u05ff]", text):
        return f"לא ניתן היה להשלים את ההתייעצות המחייבת ברמה {level}: `{detail}`."
    if re.search(r"[\u0400-\u04ff]", text):
        return f"Не удалось выполнить обязательную консультацию уровня {level}: `{detail}`."
    lowered = text.casefold()
    if any(
        token in lowered
        for token in (" responda ", " português", "portugues", " análise", "analise")
    ):
        return f"Não foi possível concluir a consulta obrigatória de nível {level}: `{detail}`."
    if any(
        token in lowered
        for token in (" responde ", " español", "espanol", " análisis", "analisis")
    ):
        return f"No se pudo completar la consulta obligatoria de nivel {level}: `{detail}`."
    return f"The mandatory {level} consultation could not be completed: `{detail}`."


def operational_failure_answer(user_text: str, error: str) -> str:
    """Return a controlled target/evidence failure in the user's script."""

    detail = str(error or "request_cannot_be_completed")
    text = str(user_text)
    if re.search(r"[\u0590-\u05ff]", text):
        return f"לא ניתן להשלים את בקשת נתוני התשתית: `{detail}`."
    if re.search(r"[\u0400-\u04ff]", text):
        return f"Не удалось выполнить запрос инфраструктурных данных: `{detail}`."
    lowered = text.casefold()
    if any(token in lowered for token in (" português", "portugues", " responda ")):
        return f"Não foi possível concluir a solicitação de infraestrutura: `{detail}`."
    if any(token in lowered for token in (" español", "espanol", " responde ")):
        return f"No se pudo completar la solicitud de infraestructura: `{detail}`."
    return f"The infrastructure request could not be completed: `{detail}`."
