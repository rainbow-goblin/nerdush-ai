"""Print real Stanza analysis for the full Hebrew tech-slang alias table.

Follow-up to the first diagnose_hebrew_tech_terms.py run: that batch covered
roughly a dozen high-frequency terms and found three distinct outcome
classes (stable, safe-to-override, unsafe/needs-topology-disambiguation,
plus one outright tokenization bug). This batch covers the REMAINING 190
inflected forms across all 60 entries of the mined alias table, ordered by
real corpus frequency (highest first) so the most valuable terms get
checked first if this has to be split into multiple runs.

Run the same way as before:

    docker exec -it nerdush-ai sh -lc '
      cd /opt/nerdush/bot/code/sources &&
      python3 scripts/diagnose_hebrew_tech_terms_full.py
    '

This is a lot of phrases (190) -- if that is too slow or too much output to
review at once, run it in the topic-ordered chunks the comments below mark
out, or filter CANDIDATE_PHRASES down to one topic_hint group at a time.

Each entry below tests a bare inflected surface form (prefix + slang word),
not a full sentence -- the first run showed that the bare-form test alone is
enough to catch lemma instability and MWT mis-splits; sentence-level tests
only mattered for the small set of genuinely ambiguous words (טאג, פול,
אתחול), which were already covered in the first run and are not repeated
here.
"""

from __future__ import annotations

import json

from nerdush.config import load_nlp_routing_settings
from nerdush.routing.linguistic_backend import StanzaBackend

CANDIDATE_PHRASES = [
    # docker (topic=container, corpus_count=59)
    "בדוקר",
    "לדוקר",
    "מהדוקר",
    "שהדוקר",
    "כשהדוקר",
    # DAG (topic=airflow, corpus_count=58)
    "בדאג",
    "לדאג",
    "והדאג",
    "שדאג",
    "שהדאג",
    "דאגים",
    "הדאגים",
    # image (topic=container, corpus_count=51)
    "באימג",
    "לאימג",
    "מהאימג",
    "והאימג",
    "שהאימג",
    "האימג'",
    # git (topic=gitlab_ci, corpus_count=51)
    "הגיט",
    "בגיט",
    "לגיט",
    "מהגיט",
    # disk (topic=storage, corpus_count=41)
    "דיסק",
    "לדיסק",
    "בדיסק",
    "הדיסק",
    "דיסקים",
    "הדיסקים",
    # PyCharm (topic=dev_environment, corpus_count=32)
    "בפייצארם",
    "מהפייצארם",
    "והפייצארם",
    "פייצ'ארם",
    # agplenus (tenant/project name) (topic=topology_alias, corpus_count=31)
    "אגפלנוס",
    "באגפלנוס",
    "לאגפלנוס",
    "מאגפלנוס",
    "שאגפלנוס",
    # container (topic=container, corpus_count=30)
    "בקונטיינר",
    "לקונטיינר",
    "מהקונטיינר",
    "קונטיינרים",
    "הקונטיינרים",
    # template (topic=generic, corpus_count=27)
    "טמפלייט",
    "הטמפלייט",
    "בטמפלייט",
    "לטמפלייט",
    "שהטמפלייט",
    # Teams (Microsoft Teams) (topic=generic, corpus_count=26)
    "טימס",
    "בטימס",
    "הטימס",
    "שהטימס",
    # restart (topic=generic, corpus_count=25)
    "בריסטרט",
    "הריסטרט",
    "ריסטארט",
    # log (topic=generic, corpus_count=24)
    "לוג",
    "הלוג",
    "בלוג",
    "ללוג",
    "הלוגים",
    "לוגים",
    # bucket (GCS) (topic=gcp, corpus_count=20)
    "הבאקט",
    "בבאקט",
    "מהבאקט",
    "לבאקט",
    "הבאקטים",
    # reboot / initialize (topic=generic, corpus_count=20)
    "תאתחל",
    "איתחלתי",
    "אתחלתי",
    # Claude (topic=generic, corpus_count=20)
    "קלוד",
    "בקלוד",
    "לקלוד",
    "מקלוד",
    "שקלוד",
    # PointHit (tool/project name) (topic=topology_alias, corpus_count=19)
    "פוינטהיט",
    "הפוינטהיט",
    # terminal (topic=dev_environment, corpus_count=18)
    "טרמינל",
    "בטרמינל",
    "הטרמינל",
    "מהטרמינל",
    "שהטרמינל",
    # mount (topic=storage, corpus_count=17)
    "המאונט",
    "במאונט",
    "מאונטד",
    "המאונטים",
    # browser (topic=dev_environment, corpus_count=17)
    "דפדפן",
    "בדפדפן",
    "הדפדפן",
    "מהדפדפן",
    "שהדפדפן",
    # AbuGen (tenant/project name) (topic=topology_alias, corpus_count=17)
    "אבוגן",
    "אבוג'ן",
    # pipeline (topic=gitlab_ci, corpus_count=16)
    "פייפליין",
    "בפייפליין",
    "הפייפליין",
    "לפייפליין",
    "מהפייפליין",
    "שהפייפליין",
    # config / configuration (topic=generic, corpus_count=13)
    "קונפיג",
    "הקונפיג",
    "מהקונפיג",
    # script (topic=generic, corpus_count=13)
    "סקריפט",
    "הסקריפט",
    "בסקריפט",
    "לסקריפט",
    # Glide (Schrödinger docking tool) (topic=licenses|bio_tools, corpus_count=13)
    "הגלייד",
    "לגלייד",
    # gitlab (topic=gitlab_ci, corpus_count=12)
    "הגיטלאב",
    "בגיטלאב",
    "לגיטלאב",
    "מגיטלאב",
    "מהגיטלאב",
    # Boltz-2 (structure prediction tool) (topic=bio_tools, corpus_count=12)
    "בולץ",
    "הבולץ",
    "לבולץ",
    "בבולץ",
    # deploy (topic=gitlab_ci, corpus_count=11)
    "דיפלוי",
    "בדיפלוי",
    "הדיפלוי",
    # job (topic=airflow|slurm, corpus_count=11)
    "ג'וב",
    "בג'וב",
    "הג'וב",
    "לג'וב",
    # storage (topic=storage, corpus_count=11)
    "סטורג",
    "בסטורג",
    "הסטורג",
    "לסטורג",
    "שהסטורג",
    # Airflow pool (worker pool) (topic=airflow, corpus_count=10)
    "פול",
    "הפול",
    "בפול",
    "שהפול",
    # pod (Kubernetes) (topic=airflow|gcp, corpus_count=9)
    "פוד",
    "בפוד",
    "הפוד",
    "לפוד",
    # session (topic=access|dev_environment, corpus_count=9)
    "סשן",
    "בסשן",
    "הסשן",
    "לסשן",
    # github (topic=gitlab_ci, corpus_count=8)
    "גיטהאב",
    "בגיטהאב",
    "לגיטהאב",
    # branch (topic=gitlab_ci, corpus_count=8)
    "בבראנץ",
    "לבראנץ",
    "בראנצ'",
    # docker compose (topic=container, corpus_count=7)
    "קומפוז",
    "הקומפוז",
    # repository (topic=gitlab_ci, corpus_count=7)
    "ריפו",
    "הריפו",
    "מהריפו",
    # NVIDIA (topic=gpu, corpus_count=7)
    "נבידיה",
    "לנבידיה",
    # merge (topic=gitlab_ci, corpus_count=6)
    "מרג",
    "מרג'",
    # tag (git/image) (topic=gitlab_ci|container, corpus_count=6)
    "טאג",
    "הטאג",
    "בטאג",
    "לטאג",
    # job (topic=airflow|slurm, corpus_count=6)
    "הגוב",
    "שהגוב",
    # production (topic=generic, corpus_count=6)
    "פרוד",
    "בפרוד",
    "שבפרוד",
    # parallelization / parallel execution (topic=airflow|hpc, corpus_count=6)
    "מיקבול",
    "המיקבול",
    # admin / administrator (topic=access, corpus_count=6)
    "אדמין",
    "כאדמין",
    # Schrödinger (Schrödinger Suite / license) (topic=licenses, corpus_count=6)
    "משרדינגר",
    # Jupyter (topic=dev_environment, corpus_count=6)
    "גופיטר",
    "הגופיטר",
    "לגופיטר",
    # clear (Airflow task-instance clear) (topic=airflow, corpus_count=5)
    "קליר",
    # login (topic=access, corpus_count=5)
    "לוגין",
    # Gemini (LLM provider) (topic=generic, corpus_count=5)
    "גמיני",
    # LaVieBio (tenant name, cf. laviebio-nuxt3.prod.evogene.host) (topic=topology_alias, corpus_count=5)
    "לביא",
    "בלביא",
    "ללביא",
    # build (topic=gitlab_ci, corpus_count=4)
    "הבילד",
    # node pool (GKE) (topic=gcp, corpus_count=4)
    "נוד פול",
    "נוד פולים",
    "נוד פולס",
    "נוד פול חדש",
    # quota (topic=storage, corpus_count=4)
    "קווטה",
    # PostgreSQL (topic=db, corpus_count=4)
    "פוסטגרס",
    # on-premises (as opposed to cloud) (topic=generic, corpus_count=3)
    "און פרם",
    "באון פרם",
    # restart (topic=generic, corpus_count=3)
    "רסט",
    "לרסט",
    # sudo (topic=access, corpus_count=3)
    "סודו",
    # param / parameter (abbrev.) (topic=generic, corpus_count=3)
    "פרם",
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
