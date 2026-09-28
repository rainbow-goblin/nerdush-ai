"""Печатает реальную разметку Stanza для командных глаголов иврита.

Кладётся в sources/scripts/, рядом с compile_nlp_routing.py, и запускается
так же — из корня sources/ внутри контейнера, где есть Stanza и модели:

    docker exec -it nerdush-ai sh -lc '
      cd /opt/nerdush/bot/code/sources &&
      python3 scripts/diagnose_hebrew_verbs.py
    '

Печатает JSON построчно — одну запись на фразу. Пришлите вывод целиком —
manual pattern соберу из реальных token/lemma/upos, а не из догадки.
"""

from __future__ import annotations

import json

from nerdush.config import load_nlp_routing_settings
from nerdush.routing.linguistic_backend import StanzaBackend

# Первое слово в каждой фразе — кандидат в императив, который MWT
# может резать неверно. Взято из host_status.yml, host_group_report.yml
# и monitoring_summary.yml — полный список глаголов, начинающих фразу.
CANDIDATE_PHRASES = [
    "בדוק את המצב הנוכחי של srv-db-01",
    "בדוק סטטוס",
    "בדוק את הניטור",
    "בדוק את התשתית",
    "הצג את המצב של srv-db-01",
    "הצג מארחים לפי srv-db-01",
    "מצא קבוצת מארחים עם srv-db-01",
    "תן לי סטטוס",
    "שלח סיכום",
    "תסתכל על הניטור",
    "תבדוק את הניטור",
    "תעיף מבט על הניטור",
    "תגיד לי מה המצב",
    "ספר לי על המצב הנוכחי",
    "הרחב את הסטטוס",
    "בנה סיכום כללי",
    "צור סיכום ניטור",
]


# Run the command-line entry point for this module.
def main() -> int:
    settings = load_nlp_routing_settings("config.yml")
    backend = StanzaBackend(
        "he",
        model_dir=settings.stanza_model_dir,
        package=settings.stanza_model_packages["he"],
        processors=settings.stanza_processors_by_language["he"],
        resources_version=settings.stanza_resources_version,
        use_gpu=settings.stanza_use_gpu,
        lemma_overrides=dict(settings.lemma_overrides.get("he") or {}),
    )

    for phrase in CANDIDATE_PHRASES:
        doc = backend.analyze(phrase)
        record = {
            "phrase": phrase,
            "tokens": [
                {"text": t.text, "lemma": t.lemma, "upos": t.upos}
                for t in doc.tokens
            ],
        }
        print(json.dumps(record, ensure_ascii=False))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
