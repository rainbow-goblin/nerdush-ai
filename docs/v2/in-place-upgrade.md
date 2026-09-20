# V2 upgrade in the existing deployment

The operator requires a version replacement with the existing server paths and
Ansible deployment retained. V1 is unused and stopped. The temporary candidate
under `/opt/nerdush-v2` is not a new permanent installation.

| Purpose | Existing production location |
| --- | --- |
| Application root | `/opt/nerdush` |
| Code checkout and image working directory | `/opt/nerdush/bot/code` |
| Ansible-generated Compose | `/opt/nerdush/docker-compose.yml` |
| Service/container | `nerdush-ai` |
| Stanza models | `/opt/nerdush/nlp/stanza` |
| Compiled NLP directory | `/opt/nerdush/nlp/compiled` |
| Livestatus in the container | `/var/run/live` |
| Topology mount | Existing Ansible `omd_site`/`nvdct_data_dir` mapping |

V2 adds its own operator JSON, policies and SQLite state inside that application
root: `operator`, `policy`, and `state`. This does not relocate existing credentials,
Ansible inventories, models, topology or Redis data. The V1 Redis history is not
automatically converted to SQLite. Do not remove the application root to remove code.

## Image and configuration

Build the new source with `Dockerfile.v2` and retain its actual image ID. The earlier
`98098e3` image has the old container working directory and does not support the
optional `compiled_directory` setting. A new image is required for this correction.
The provisioned models can be reused. The image build may reinstall dependencies
because its working directory has changed.

`deploy/v2/application.example.json` now uses production paths. The image defaults
to `/opt/nerdush/operator/application.json`. The independent compiled-directory setting
places `understanding.json` in `/opt/nerdush/nlp/compiled`, alongside any retained V1
catalog files. The V1 `actions.v5.yml` format is not read as a V2 cache. Both state and
compiled directories are locked before constructing stores or compiling rules.
An application configuration without the new setting remains compatible and keeps
its cache in its configured state directory.

Keep the existing Ansible root and socket variables. Configure the new image tag
as `nerdush_v2_image` in the revised Jinja template. The Ansible template continues
to supply the existing token/provider environment variables directly; it needs no
`runtime.env`. The generic repository Compose instead accepts an explicit env file
and requires `NERDUSH_V2_COMPILED_DIR` in addition to its existing mount variables.
Those are alternative deployment definitions, not files to combine.

The new policy/identity files must exist before starting: application paths, actual
Telegram bot identity and allowed users/chats, and an inventory with exact Checkmk
names. An empty/default Telegram allowlist cannot start the application. Reuse the
operator's actual current values, never identities guessed from old conversations.
SSH keys/password references and known-hosts paths must remain explicitly configured.

## Short startup procedure

The operator prefers direct replacement without another full acceptance matrix.
The five-language offline check of the earlier candidate has already passed on
the server. Do not repeat downloads or the full offline test merely to change
directories. Configuration must still be complete and syntactically valid for startup.

1. Preserve local configuration and credentials inside the old code checkout before
   replacing it. Inspect the actual checkout and Ansible inputs to identify them.
2. Put the prepared operator configuration and policies under `/opt/nerdush` and use
   the verified model files at the existing model path. Do not overwrite unknown
   operator files or substitute a raw V1 compiled catalog for the V2 format.
3. Render the corrected Compose through Ansible. Start only `nerdush-ai`, with the
   new image and existing paths. Do not recreate Redis/Ollama as part of this task.
4. Check container startup and one authorized Telegram request. This is the minimum
   observation needed to establish that the replacement actually started, not a claim
   of full live acceptance for all integrations.
5. Remove superseded executable code only after the preserved config/credential/data
   locations are accounted for. Never delete `/opt/nerdush`, the inventory, private keys,
   NLP models, historical state or Redis data as a shortcut for removing old code.

This document does not claim that production has been started, that private configs
have been migrated, that Redis history was imported, or that V1 code has been removed.
