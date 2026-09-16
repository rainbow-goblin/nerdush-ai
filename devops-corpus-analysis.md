# Evogene DevOps Teams corpus — analysis and Nerdush AI gap map

Source: `dialogs.zip`, 6 Teams transcripts (`anat`, `shira`, `robertoo`, `michal`,
`chempass`, `dudu`). All figures below were computed from the archive, not estimated.

---

## 1. Corpus profile (measured)

| Metric | Value |
|---|---|
| Messages parsed | 7,870 |
| Date range | 2024-04-03 → 2026-09-15 |
| Participants | 13 |
| DevOps-side messages | 3,814 (48%) |
| Requester-side messages | 4,056 (52%) |
| Hebrew / English / other | 6,031 (77%) / 1,641 (21%) / 198 (2%) |
| Messages containing a screenshot | 458 (6%); 359 of them from requesters |
| Threads (≥4h silence = new thread) | 586 |
| Messages per thread | median 7, mean 13.4 |
| Thread wall-clock duration | p50 32 min, p75 131 min, p90 245 min |

**Actors.** DevOps side: Tal Nagar (2,364), Moran Kamiel (784), Daniel Nefesh (390),
Vladimir Zheltov (89), Andrey Luzgin (44). Requester side: Anat Maoz (2,142),
Shira Weissman (842), Roberto Olender (297), Michal Avitzour (291),
Dudu Zaltzman (287), Boaz Musafia (197), Nikolay Kuzmich (69).

Tal Nagar alone authors 62% of all DevOps replies. This is a single-point-of-knowledge
concentration, and it is the strongest organisational argument for the product.

**Load shape.** 09:00–17:00 Israel time carries 86% of traffic; peak hour 12:00.
Sunday–Thursday only (Fri+Sat = 85 messages total, 1.1%). Traffic more than doubled
between 2024 (1,221 msgs) and 2025 (3,772), and 2026 is on pace to match 2025.

**Human response latency (user burst → first DevOps reply), n = 1,789:**

| p50 | p75 | p90 | p95 | p99 |
|---|---|---|---|---|
| 1.2 min | 7.6 min | 57.9 min | 203.8 min | 1,298 min |

59% under 2 minutes — but a 14% tail over 30 minutes and 7% over 2 hours.
**51 of 586 threads (9%) received no DevOps reply at all.**

---

## 2. Demand taxonomy

Thread-level, multi-label (a thread can hit several categories):

| Category | Threads | Share |
|---|---|---|
| Docker / images / registry | 256 | 43.7% |
| Network / DNS / web / certificates | 240 | 41.0% |
| GitLab CI / Airflow DAGs | 223 | 38.1% |
| Compute: GPU / VM lifecycle | 200 | 34.1% |
| Storage: mount / quota / copy | 199 | 34.0% |
| App or service availability ("is it down?") | 183 | 31.2% |
| Access / auth / password / SSH | 151 | 25.8% |
| Python env / conda / packages | 118 | 20.1% |
| FlexLM licenses (Schrödinger/Glide) | 40 | 6.8% |
| Bio pipelines (Boltz-2, MMseqs2, AlphaFold, InterPro, BLAST) | 38 | 6.5% |

**Systems actually referenced** (URL and hostname extraction):

- `gitlab.prod.evogene.host` — 72 links
- Airflow, six tenant instances — 168 links combined:
  `airflow-cpb`, `airflow-pharma`, `airflow-agplenus`, `airflow-ag`,
  `airflow-chempass`, `airflow-biomica(-microboost)`, plus `airflow.evogene.host`
  and `airflow.microboost-ag.com`
- `console.cloud.google.com` — 20; `europe-west1-python.pkg.dev` — 16
- `nexus.prod.evogene.host`, `registry.prod.evogene.host` — 8
- Hosts: `gpu-dm` (53), `agplenus-desktop` (24), `anatma-dm` (17), `python-prod` (17),
  `robertoo-vm`, `shiraw-vm`, `michala-dm`, `taln-dm`, `GPU-MD2`, `l4-gpu-vm`, `c2d-vm`
- Storage roots: `/cpbclouds/{cpb,central,agplenus,ag,biomica,pharma,chempass}`,
  `/mnt/foundation`, `/mnt/SHARED_DATA`, `/opt/conda`, `/opt/airflow`, `/home/users`

**This is the single most important finding in the report.** Nerdush AI's evidence
plane today is Check_MK / Livestatus / Ansible facts / topology. The corpus says the
demand is concentrated on **Airflow, GitLab CI, GCP and GPU state** — four sources
Nerdush does not currently read. The product is well built for a question the users
are not actually asking most of the time.

---

## 3. Can Nerdush AI replace the human?

**Hard number:** of 535 threads that received a DevOps reply,
**468 (87%) closed without any privileged write action** — no reboot, no reset,
no install, no copy, no chmod. They were resolved by *looking something up and
explaining it*. Only 67 threads (13%) required a state change.

That 87% is an upper bound on what a strictly read-only assistant could touch — not
a deflection forecast. Realistic segmentation:

### Tier A — full replacement, read-only, no human in the loop

Recurring, deterministic, evidence-backed lookups. Representative real examples:

- "is geneark3 down?" → host state from Check_MK. One-line answer, currently costs a
  human 11 minutes.
- "מה הפקודה בלינוקס כדי לדעת כמה רשיונות של שרדינגר פנויים?" → `lmstat` parse.
  Asked repeatedly across the corpus.
- "אין לי mount ל-cpbclouds" / `Stale file handle` → mount table + per-path `stat`
  + NFS server reachability. Diagnosed by hand each time.
- `No space left on device` during `git checkout` → `df`/quota for that user's path.
- "why is the merge taking so long / stopped in pushGCR stage" → GitLab job state + trace tail.
- "these funda jobs are still waiting for resources" → Airflow task instance state
  + the actual cause (the real answer in the corpus was *"it requests 200 GB MEM"* —
  a pure scheduler-fact lookup).
- "is Biopython installed in bif?" → image manifest introspection.
- `nvidia-smi: GPU has fallen off the bus` / `Xid 79` → journalctl kernel ring +
  `nvidia-smi` state. Nerdush already has the journalctl plumbing from patch 0072/P0.2.

Conservative estimate: **30–40% of threads fully deflectable**, assuming the four
missing evidence sources in §4 are built. Stated as an assumption, not a measurement.

### Tier B — the bot answers *first*, the human finishes

The dominant value is not deflection, it is **latency and triage quality**. The bot
should convert every request into a pre-assembled evidence packet before a human
opens Teams. Targets derived from the measured human baseline:

- Acknowledge + classify in < 5 s (human p50 is 1.2 min)
- Full evidence packet in < 60 s (beats human p75 of 7.6 min)
- Eliminate the p90 = 58 min and p95 = 3.4 h tails
- Cover the **51 threads that were never answered at all**

### Tier C — not replaceable, and should not be attempted

- The 13% write actions (reboot, password reset, mount repair, file copy, kill job).
  These belong in the existing HITL contour with explicit human authorisation, and
  no `ActionDefinition` is registered today. Correct as-is.
- Policy judgement. Real example: Shira asked to use Boltz-2's `--use_msa_server`;
  the answer was *"we don't send data to external servers — split it into two stages."*
  That is a security decision, not an evidence lookup. The bot may surface the policy,
  never decide it.
- Capacity and procurement ("this is a PC with an RTX 2080 Ti, not a server").
- Hardware failure, cross-team negotiation, mentoring.

**Where a bot would be strictly better than the human:** it does not go home at 17:00,
it does not have the 62%-of-answers bus factor named Tal, it never loses a thread
(9% today), and it cites evidence with a timestamp instead of "it works now."

**Where it would be strictly worse if built naively:** the corpus shows DevOps
routinely answering from institutional memory that is *not* in any monitoring system
("we migrated off geneark, nobody should be using it", "that laptop is short on RAM",
"Ilya and Lior already rebuilt that image"). Nerdush has no store for this class of
fact today. See §5.6.

---

## 4. Missing capabilities, ranked by measured demand

### P0 — Airflow evidence collector (223 threads touch CI/DAGs; 168 direct links)

Read-only REST client against each tenant instance. New evidence topic + data paths:

```
airflow.dag_run.state          airflow.task_instance.state
airflow.task_instance.tries    airflow.task_instance.log_tail
airflow.task_instance.pod_spec airflow.dag.schedule / next_run
airflow.pool.slots_free
```

Multi-tenant from the start: the corpus shows at least eight distinct Airflow hosts.
Tenant must be a first-class selector, resolvable from the DAG name or the pasted URL.
**URL-paste is the natural entry point** — users already paste the grid URL as their
entire question. Parsing `dag_id`, `dag_run_id`, `task_id`, `map_index` out of a pasted
Airflow URL is a cheap, high-yield deterministic feature.

### P0 — GitLab CI evidence collector (72 links)

`pipelines`, `jobs`, `job trace tail`, `runner status`, `stage durations`.
Same pattern: the user pastes `.../-/jobs/57140` and asks "why did it fail". Deterministic
URL → evidence. No LLM needed for the retrieval half.

### P0 — GPU health topic (200 threads)

`nvidia-smi` state, per-GPU memory/utilisation, ECC and Xid events from the kernel ring,
persistence mode, power limit, and **who is holding the GPU**. The recurring
`GPU has fallen off the bus` / `Unable to determine the device handle` class is exactly
the deterministic-correlation case Nerdush was designed for: journalctl kernel messages
+ GPU inventory + running process owner. The journalctl fallback work from P0.2 is
directly reusable.

### P1 — Storage and mount health topic (199 threads)

Mount table vs. expected mounts, `Stale file handle` detection, NFS server reachability,
per-path `stat`, free space and quota per user per volume. `/cpbclouds/*` and
`/mnt/foundation` should be modelled as named topology volumes with an owning
export host, not as opaque strings.

### P1 — GCP inventory collector (387 keyword hits, 20 console links)

Instance state / machine type / accelerator type, disk attachment, boot state,
Artifact Registry tags. Read-only IAM only. This is what makes
"is my VM up, and why is it slow" answerable without a human.

### P2 — Container image introspection

Installed packages, conda/pip manifest, tag → digest, which tag is deployed where.
Answers the entire `python/env/packages` band (118 threads) without a human, including
the recurring "is X installed in image Y" and "do I need to rebuild".

### P2 — FlexLM license topic (40 threads)

`lmstat -a` parse → features, total, in use, by whom, expiry. Trivial to implement,
zero ambiguity, recurring demand, and currently answered by a human every time.

### P2 — Screenshot ingestion

359 user messages carry a screenshot and no text, or text that only makes sense with the
image. Without an image path, roughly **9% of user turns are opaque to the bot**.
Minimum viable: Telegram photo → OCR → error-string extraction → normal routing. A
vision model is optional; OCR plus the existing entity extractors covers most of it.

### P3 — Multi-message turn coalescing

Measured: median 7 messages per thread, and users habitually split one thought into
3–5 fragments ("hi" / "I have a problem with X" / screenshot / "thanks"). A per-fragment
response policy would be unusable. A short debounce window before routing is required.
*Assumption — I have not verified whether Nerdush currently coalesces Telegram bursts;
this should be checked in the adapter before it is built.*

---

## 5. How to exploit this corpus

### 5.1 Hebrew/English gold set — solves a known blocker

The memory of this project records that Hebrew needs the same recall/precision rigour
as English, and that **negative phrases must be authored by a native speaker, not by
Claude**. This corpus resolves that constraint: every utterance in it is natively
authored. Concretely:

- **Positives:** label the first requester message of each of the 586 threads with
  `(intent, language, entities, expected data paths)`. That yields ~450 Hebrew and
  ~130 English labelled items — an order of magnitude more than a synthetic set.
- **Negatives:** harvest genuine out-of-scope utterances already present in the corpus —
  "בוקר טוב", "החלמה מהירה!", "איזה ארטיק אתם רוצים?", social chatter, thanks-only
  messages. These are real native negatives and are the hardest class to fabricate.
- **Hard negatives:** messages that *look* infra-shaped but are status chit-chat
  ("סתם מעדכנת, אין שאלה 🙂").

This directly unblocks the Hebrew recall/precision work item.

### 5.2 Transliteration and alias lexicon — a real NLP defect class

Hebrew speakers transliterate English technical nouns phonetically. Stanza will not
lemmatise these, and they are not in any dictionary. Observed in the corpus:

| Hebrew | Meaning | Hebrew | Meaning |
|---|---|---|---|
| גובים / ג'ובים | jobs | אימג' / אימג | image |
| דוקר | docker | בראנצ' | branch |
| פייצארם | PyCharm | דאג | DAG |
| מאונט | mount | קלאסטר | cluster |
| דזמונד | Desmond | ריסטרט | restart |
| קומיט | commit | לוג | log |
| מרג' | merge | סקריפט | script |

`גובים` for "jobs" is the archetype: it will tokenise as a Hebrew noun and route
nowhere. This needs an explicit alias table in the grammar-frame layer, not a model fix.
Extract the full list by diffing corpus tokens against a Hebrew lexicon — mechanical,
and it should be a numbered patch of its own.

Additionally: **mixed-script single sentences are the norm**, not the exception
(`אין לי mount ל-cpbclouds`, `הפייצארם שעל GPU-DM נורא איטי`). Tokenisation and the
`detect_language` node must both tolerate Latin technical tokens embedded in RTL text
without flipping the detected language. Worth a targeted regression test.

Native typos are also frequent (`לאמצליחה`, `ליידכון`, `יצארך`, `custalw`/`castalw`
for `clustalw`). Fuzzy matching on entity names is justified by real data.

### 5.3 Entity dictionary → topology aliases

Ready to import as seed aliases: the hostnames, the eight Airflow tenants, the
`/cpbclouds/*` tenant roots, `gitlab.prod.evogene.host`, `nexus`, `registry`,
`python-prod`, and the naming conventions themselves (`<user>-dm` = developer machine,
`<user>-vm` = cloud VM, `*-desktop` = physical workstation). Encoding
`<user>-dm → owned by <user>` lets the bot resolve "my machine" deterministically —
a phrase that appears constantly and is currently resolved by human memory.

### 5.4 Response style calibration

Measured: **36% of DevOps replies are under 25 characters.** The house register is
terse, imperative, Hebrew-first, and structured as *acknowledge → work → result*:

```
בודק                     (acknowledge, < 1 min)
...
עובד                     (result)
```

Implications for Nerdush's `respond` node:

- No preamble, no restating the question, no bulleted essays. One line when one line is true.
- Acknowledge immediately and separately from the answer. This maps directly onto the
  documented gap that `detect_language`, `understand_request`, `plan_context`,
  `clarify_request` and `execute_action` emit **no progress phase** — the two slowest
  stages of a turn are invisible. Against a human baseline of a 1.2-minute "בודק",
  silence for 20 seconds reads as broken. Fixing `_NODE_PHASES` is now a UX requirement,
  not a nicety.
- Answer in the language of the question, per message, including mid-thread switches
  (the corpus switches he↔en freely, sometimes within one thread).
- State the evidence and its age ("Check_MK, 40 s ago") instead of the human's
  unfalsifiable "עובד".

### 5.5 SLO recalibration

The internal English p50 latency target of 0.25 s is an NLP-routing budget, not a
user-facing SLO, and it is currently the only failing assertion. The corpus supplies
the real user-facing numbers to design against: ack < 5 s, answer < 60 s, hard ceiling
well under the 58-minute human p90. Recommend keeping the 0.25 s routing assertion as
an internal regression guard and defining the user-facing SLO separately, sourced from
these measurements.

### 5.6 The institutional-memory gap

Recurring answers in the corpus are not retrievable from any monitoring system:

- "we migrated to cpbclouds, geneark shouldn't be used any more"
- "that's a PC with an RTX 2080 Ti, not a server — submit a smaller job"
- "set `startup_timeout_seconds` to 180 and make sure there's a retry"
- "that laptop is short on RAM, that's why PyCharm is slow"
- "we don't send data to external servers"

These are **decisions and constraints**, not facts, and they were each re-explained
multiple times to different people. They belong in the `long_term` memory scope as
curated, human-approved entries with an author and a date — never inferred by the model
from conversation. The corpus is the seed set: mining it for repeated explanations
produces the initial knowledge base, reviewed by Tal before it goes live. This is
plausibly the highest-leverage single item in this report, because it is exactly the
knowledge concentrated in one person today.

---

## 6. Data-handling warning

The archive is **not** safe to use as-is for prompts, embeddings, Redis, logs or test
fixtures. Scan results:

| Finding | Messages |
|---|---|
| Cleartext password phrases (incl. a real one in plain text) | 23 |
| Email addresses | 38 |
| Long hex tokens (≥24 chars) | 7 |
| Jupyter `token=` URLs | 2 |
| Bearer/API-key patterns | 1 |

Plus internal hostnames, absolute paths, and 13 named employees throughout.

Before any downstream use: scrub secrets, pseudonymise participants, and keep only
normalised, allow-listed facts — consistent with the project's existing data-minimisation
rule. The scrubbing pass should be a committed, re-runnable script, not a one-off.

---

## 7. Recommended sequence

1. **Label the corpus** (586 first-messages → intent/entities/data paths). Unblocks
   Hebrew recall/precision and produces the coverage baseline for everything below.
2. **Scrubbing script**, committed, before the labelled set is stored anywhere.
3. **Transliteration alias patch** for the grammar-frame layer — smallest change,
   immediate measurable recall gain in Hebrew.
4. **Progress phases for the five unmapped nodes** — UX parity with the human "בודק".
5. **Airflow + GitLab collectors with URL-paste parsing** — largest addressable demand,
   and the retrieval half needs no model inference.
6. **GPU health topic**, reusing the existing journalctl path.
7. **Storage/mount topic**, modelling `/cpbclouds/*` as named volumes.
8. **Institutional-memory store**, seeded from the corpus, curated by a human.
9. GCP inventory, image introspection, FlexLM, screenshot ingestion.

Items 1–4 are inside the existing architecture and need no new external integration.
Items 5–7 are where the product stops being a monitoring query interface and starts
covering what these teams actually ask about.
