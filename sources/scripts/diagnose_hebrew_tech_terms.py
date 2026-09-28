"""Печатает реальную разметку Stanza для ивритских транслитераций техники.

Прямое продолжение scripts/diagnose_hebrew_verbs.py -- тот же паттерн,
другой список фраз. Кладётся рядом, запускается так же:

    docker exec -it nerdush-ai sh -lc '
      cd /opt/nerdush/bot/code/sources &&
      python3 scripts/diagnose_hebrew_tech_terms.py
    '

ЗАЧЕМ: перед тем как писать lemma_overrides для config.yml/agent.nlp_routing,
нужно знать, что Stanza реально делает с каждым термином:

  1. MWT режет префикс (ה/ב/ל/מ/ש/כ/ו) на отдельный токен, и слово остаётся
     голым -- тогда ключ для lemma_overrides это ГОЛОЕ слово (например
     "גובים", без "ה").
  2. MWT НЕ режет (частый случай для OOV/сленга, которого нет в HTB) --
     тогда ключ это ВСЯ слитная форма (например "הגובים").

apply_lemma_overrides в linguistic_backend.py матчит по token.text.lower()
ПОСЛЕ этого разбора -- то есть ключи в lemma_overrides должны быть написаны
под то, что реально прилетает в AnalyzedToken.text, а не под то, что кажется
логичным человеку. Без этого прогона я бы просто гадал.

Список фраз ниже -- из реального корпуса Teams-переписки поддержки DevOps
(см. предыдущий анализ), сфокусирован на терминах с наибольшей частотой и
на паре сознательно неоднозначных случаев (טאג, פול, אתחול), где ожидаю,
что forma/context важнее самого слова.
"""

from __future__ import annotations

import json

from nerdush.config import load_nlp_routing_settings
from nerdush.routing.linguistic_backend import StanzaBackend

CANDIDATE_PHRASES = [
    # jobs / Airflow -- corpus's own inflected forms, unprefixed and prefixed
    "גוב",
    "גובים",
    "הגובים",
    "יש לי גוב קטנטן שמחכה ל GPU",
    "דאג",
    "הדאג",
    "בקובץ קונפיג זה שמור תחת funda_image בקוד של הדאג עצמו",
    # docker / image / container
    "דוקר",
    "הדוקר",
    "אימג",
    "האימג",
    "קונטיינר",
    "הקונטיינר",
    # git / gitlab
    "גיט",
    "גיטלאב",
    "בראנץ",
    "הבראנץ",
    # pycharm / interpreter
    "פייצארם",
    "הפייצארם",
    "אינטרפטר",
    "האינטרפטר",
    # mount / bucket / storage
    "מאונט",
    "באקט",
    "באקטים",
    "בבאקטים",
    # restart / reboot
    "ריסטרט",
    "אתחול",
    "לאתחל",
    # licenses
    "שרדינגר",
    "גלייד",
    # AMBIGUOUS -- same surface word, different real-world referent;
    # need to see whether UPOS/deprel context differs enough to
    # disambiguate downstream, or whether this has to stay a
    # human/LLM-routed case rather than a grammar-frame anchor.
    "תעשי למאסטר טאג של גירסה ואז תעשי מרג'",
    "ניסיתי לעדכן טאג של פוינטהיט בGCP וזה נפל",
    "צריך יותר נוד פולים כנראה",
    "תבדקי אם עובד תקין ואפשר יהיה להחליף שיהיה הדיפולט",
    "אפשר לאתחל אותו ואם צריך נגדיל שם זכרון",
    "משהו אחר, אני צריכה לאתחל מספר FUNDA JOBS",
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
                {"text": t.text, "lemma": t.lemma, "upos": t.upos, "deprel": t.deprel}
                for t in doc.tokens
            ],
        }
        print(json.dumps(record, ensure_ascii=False))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
