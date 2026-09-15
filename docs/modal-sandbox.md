# Modal registration browser runtime

`modal_register_sandbox.py` deploys the `grok2api-register-sandbox` Modal app.
The public `web` entrypoint is a Modal Function/ASGI service; it is not itself a
`modal.Sandbox`. Its persistent browser state is backed by the
`grok2api-register-data` Modal Volume mounted at `/data`.

## Current deployment

- Modal Python SDK: `1.5.5`
- App: `grok2api-register-sandbox`
- Web function: `web`
- Browser: Camoufox with Chromium fallback
- Warm containers: 1
- Browser pool size: 2
- Persistent volume: `grok2api-register-data`
- Mail domains loaded: 4

The browser app remains optional. NUC + Cloudflare are the primary mail path.
## V2 Sandbox opt-in

The active `trapstarrrr` Modal profile contains `sandbox_v2 = true` and the
deployed Function environment carries `MODAL_SANDBOX_V2=1`. These settings
apply to `modal.Sandbox.create()`, `from_name()`, and `list()` calls made by the
project. They do not convert the ASGI Function into a Sandbox.

Post-deploy verification created a temporary Sandbox, executed a command, used
the V2 post-create naming path, reattached by name, and terminated the Sandbox.
That probe passed.

Do not add legacy Sandbox filesystem calls (`Sandbox.open`, `ls`, `mkdir`,
`rm`, or `watch`) when adding future Sandbox jobs.
## Four-domain mail configuration

`EMAIL_UPSTREAMS_JSON` in the Modal secret contains:

- `aitoolpool.com`
- `aitoolpool.dpdns.org`
- `trapmoney.dpdns.org`
- `trendradar.ai`

All four route to the same Cloudflare worker. The secret-bearing deployment env
stays local under `data/` and must not be committed.

The live `/health` endpoint should report `ok: true`, `volume_ok: true`,
`browser_actual: camoufox` (or the Chromium fallback), and `domains_loaded: 4`.
## n8n operator integration

The active workflow is versioned at:

`ops/n8n/grok-registration-operator-loop-v2.json`

Workflow ID: `grokRegMailboxCycleV1`.

It exposes one authenticated operator form with two bounded modes:

- mailbox cycle: create rotating inboxes, wait/poll, summarize found/timeouts;
- token ingest: store only values manually pasted by the authenticated operator.

The workflow does not automatically obtain third-party authentication tokens and
does not use the browser challenge-solving routes as part of its loop.