---
title: 'Modal persisted sandbox with Camoufox solver and Cloudflare temp-email gateway'
type: 'feature'
created: '2026-09-12'
status: 'in-progress'
route: 'dispatch'
baseline_commit: 'd6a945c031ff10c2ff4ffa77dad3313137ba8048'
review_loop_iteration: 0
context: []
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Turnstile solving only runs locally or on Modal with Chromium, results live in process memory, and temp-email depends on an external Worker (`mail.aitoolpool.com`); there is no persistent Modal sandbox combining Camoufox, solver, and multi-domain temp-email.

**Approach:** Build a persistent Modal app/sandbox that runs `scripts/turnstile_solver` with Camoufox, persists profiles/results on a Modal Volume, and exposes a Modal-hosted temp-email gateway compatible with `EmailService` simple API across all Cloudflare temp domains.

## Boundaries & Constraints

**Always:** Keep `GET /turnstile` + `GET /result` contract; keep `POST /mailbox/create` + `GET /emails/{address}` compat with `EmailService`; keep `max_containers=1` always (browser pool is in-memory — Volume results do not relax this); mount email routes inside the single Quart app returned by `web()` (no second ASGI); `commit()` Volume on every result write + periodic commit via `modal.Period`; require `GATEWAY_AUTH_TOKEN` bearer on solver+email routes (except `/health`) with per-IP rate limits; extend `/health` to report `browser_pool_size`, `browser_actual`, `volume_ok`, `domains_loaded`; use per-domain upstream map `EMAIL_UPSTREAMS_JSON={domain:url}` fail-closed; use Modal Secrets for tokens/passwords, never hardcode.

**Never:** No Cloudflare zone/DNS deletes or Worker overwrites; no change to `>([A-Z0-9]{3}-[A-Z0-9]{3})<` verification regex; no removal of Chromium fallback; no committing live domains/secrets; no unauthenticated prod gateway; no second ASGI app; no relaxing `max_containers=1`.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Solve via Camoufox | `GET /turnstile?url=...&sitekey=...` on Modal (bearer `GATEWAY_AUTH_TOKEN`) | `{"errorId":0,"taskId":"..."}` then `GET /result?id=...` returns token | Return `CAPTCHA_FAIL`/errorId!=0, fallback to Chromium if Camoufox missing; 401 without token, 429 over rate limit |
| Create inbox (multi-domain) | `POST /mailbox/create {"name","domain"}` domain in `EMAIL_UPSTREAMS_JSON` allowlist (bearer required) | `{"success":true,"result":{"email":"..."}}` | 400 unknown domain, 401/429 auth/limit, 500 upstream fail |
| Poll inbox | `GET /emails/{address}` (bearer required) | `{"success":true,"result":[...]}` with `raw/html/text` | 401/429 auth/limit, 404 unknown mailbox, empty list when no mail |
| Health (extended) | `GET /health` (no auth) | `{"ok":true,"browser_pool_size":N,"browser_actual":"camoufox|chromium","volume_ok":true,"domains_loaded":N}` | 500 with field detail when pool/volume failed |
| Cold start / restart | Volume attached, container restarts | Profiles + result DB reloaded from `/data`, `/health` ok | Recreate dirs, log warning, no crash; every write `volume.commit()` + periodic commit via `modal.Period` |
| Missing secrets | No Cloudflare token / admin password | Gateway runs in passthrough-only mode | 503 with clear message on protected routes |

## Decisions (elicitation P1-P7 applied)

- Persistence: Volume `/data` + `min_containers=1` warm web (Q1-A); Sandbox API deferred.
- Email: proxy gateway to existing Cloudflare Workers per-domain via `EMAIL_UPSTREAMS_JSON={domain:url}` fail-closed (Q2-A + Q3 evolved).
- Camoufox profiles: persistent base on Volume + ephemeral copy per solve (Q4-C).
- App shape: new `modal_register_sandbox.py`, keep `modal_turnstile_solver.py` frozen (Q5-B).
- Spike-first: `modal_camoufox_spike.py` proves Camoufox image + egress before gateway.
- Auth: `GATEWAY_AUTH_TOKEN` bearer + per-IP rate limit on solver/email; `/health` open with extended fields.

</frozen-after-approval>

## Code Map

- `modal_turnstile_solver.py` -- current Modal App: `debian_slim:3.12` + `quart,playwright,rich` + `playwright install --with-deps chromium`, `add_local_dir(scripts/turnstile_solver->/opt/solver)`, `max/min_containers=1`, `create_app(browser_type=chromium,thread=2)` — reuse function/image pattern, extend to Camoufox.
- `scripts/turnstile_solver/api_solver.py` -- `TurnstileAPIServer._initialize_browser` L173-239 (chromium via `async_playwright`, camoufox via `AsyncCamoufox.start()`), `create_app` CLI — reuse contract, do not change launch branches.
- `scripts/turnstile_solver/db_results.py` -- in-memory `results_db` dict + `init/save/load/cleanup` — must move to Volume-backed path (`/data/solver-results.json` or sqlite).
- `app/services/register/services/email_service.py` -- `EmailService._create_simple_email` (`POST /mailbox/create`) + `_fetch_first_simple_email` (`GET /emails/{address}`, `GET /inbox/{id}`), `_message_content` keys — reuse URL shapes + domain check, do not change.
- `app/services/register/services/turnstile_service.py` -- `solver_url` chain `get_config(register.solver_url)->TURNSTILE_SOLVER_URL->127.0.0.1:5072` — reuse, point at Modal URL.
- `app/services/register/manager.py` + `solver.py` -- `solver_browser_type` whitelist + `_select_runtime` camoufox->chromium fallback + local-only autostart — do not change fallback.
- `app/services/register/runner.py` -- `EmailService()` + 30x1s poll + regex `>([A-Z0-9]{3}-[A-Z0-9]{3})<` — do not change.
- `pyproject.toml` -- `camoufox>=0.4.11`, `playwright>=1.58.0`, `quart,rich` — reuse for Modal image pins.
- `config.defaults.toml`, `data/config.toml`, `.env.example`, `tests/test_email_service.py` -- config keys + simple/legacy expectations — keep compat.

## Tasks & Acceptance

**Execution:**
- [ ] `modal_camoufox_spike.py` (throwaway) -- minimal Modal image proof: `debian_slim` + Firefox OS deps + `camoufox fetch` + headless launch + one Turnstile page load -- de-risks Camoufox-on-Modal + egress before gateway.
- [ ] `modal_register_sandbox.py` (or extended `modal_turnstile_solver.py`) -- Modal App with Camoufox image (`apt_install` Firefox deps + `pip quart,playwright,patchright,camoufox,rich,httpx`) + Volume `/data` + `max/min_containers=1` + single Quart app mounting solver + `/mailbox/create`, `/emails/{address}`, `/inbox/{id}`, extended `/health` -- hosts persistent solver+email gateway.
- [ ] `scripts/turnstile_solver/db_results.py` -- Volume-persisted result store (`MODAL_DATA_DIR=/data`, json/sqlite) with `commit()` on every write + reload on init -- survives restarts.
- [ ] `modal_register_sandbox.py` scheduled cleanup -- `modal.Period(hours=1)` cleanup old results + `volume.commit()` -- prevents unbounded growth.
- [ ] `app/services/register/services/email_service.py` -- document/allow Modal gateway URL via `EMAIL_UPSTREAMS_JSON` per-domain map (fail-closed), no contract break -- existing tests still pass.
- [ ] `tests/test_modal_sandbox.py` -- gateway compat (create/fetch shapes, domain allowlist fail-closed, quoting, 401/429, `/health` fields) + solver `/turnstile`/`/result` smoke -- proves Modal parity.
- [ ] `docs/modal-sandbox.md` + `.env.example` -- deploy/run/secrets (`GATEWAY_AUTH_TOKEN`, `EMAIL_UPSTREAMS_JSON`, Cloudflare token)/Volume/Sandbox usage + cost note (`min_containers=1` vs `0`) + concurrency limit -- reproducible deploy.

**Acceptance Criteria:**
- Given Modal Volume + Secrets configured, when `modal deploy` runs, then web exposes `/turnstile`, `/result`, `/mailbox/create`, `/emails/{address}`, `/inbox/{id}`, `/health` on one URL with bearer auth on all but `/health`.
- Given Camoufox spike proven in Modal image, when `GET /turnstile` is called with valid bearer, then a taskId returns and `GET /result` eventually returns a token or structured fail, without container crash; `/health` reports `browser_actual`.
- Given `EMAIL_UPSTREAMS_JSON` allowlist, when `POST /mailbox/create` + `GET /emails/{address}` are called with valid bearer, then `EmailService(api_mode=simple)` create/fetch succeeds unchanged; unknown domain fails closed 400; missing/invalid token gives 401; over-limit gives 429.
- Given container restart, when `/data` Volume is attached, then prior profiles/results reload and `/health` reports `volume_ok:true`; every result write committed via `volume.commit()`.
- Given `pytest tests/test_email_service.py tests/test_modal_sandbox.py` passes, when local `RegisterRunner` points at Modal URLs with `GATEWAY_AUTH_TOKEN`, then end-to-end register flow is unblocked.
- Given unauthenticated request to prod gateway solver/email routes, when called without bearer, then 401 with no PII leaked.

## Implementation Notes

## Spec Change Log

## Review Triage Log

## Design Notes

Modal image: `debian_slim:3.12` + `apt_install` Firefox runtime deps (Camoufox=Firefox fork: GTK/DBus/`/dev/shm` — `playwright install --with-deps` does NOT cover) + `pip_install(quart,playwright,patchright,camoufox,rich,httpx)` + `run_commands(playwright install --with-deps chromium; python -m camoufox fetch)` + `add_local_dir(scripts/turnstile_solver->/opt/solver)`. Volume: `modal.Volume.from_name(persisted, create_if_missing=True)` mounted at `/data`; env `MODAL_DATA_DIR=/data`; `commit()` on every write + `modal.Period` cleanup. Keep `max_containers=1` always (browser pool in-memory). Single Quart app: `web()` wraps `create_app()` then mounts email routes on same app object. Secrets: `modal.Secret.from_name(...)` for `GATEWAY_AUTH_TOKEN`, `EMAIL_UPSTREAMS_JSON`, `CLOUDFLARE_API_TOKEN`, `ADMIN_PASSWORD`. Concurrency: document single-container queue limit vs `register_threads=6`. Cost: `min_containers=1` warm vs `0` cold-start tradeoff. Elicitation decisions (P1-P7 applied): spike-first, Chromium fallback mandatory, fail-closed domains, bearer+rate-limit, no live secrets in repo.

## Verification

**Commands:**
- `uv run pytest tests/test_email_service.py tests/test_modal_sandbox.py -q` -- expected: all pass, no contract break (incl. 401/429, fail-closed domain, `/health` fields).
- `python -m py_compile modal_register_sandbox.py modal_turnstile_solver.py modal_camoufox_spike.py scripts/turnstile_solver/db_results.py` -- expected: clean compile.
- `modal deploy modal_register_sandbox.py` + `curl $MODAL_URL/health` (fields ok) + `curl -H "Authorization: Bearer $TOKEN" '$MODAL_URL/turnstile?url=...&sitekey=...'` -- expected: 200 + taskId; unauthenticated solver/email calls give 401.

</frozen-after-approval>
