"""Persistent Modal gateway for the Camoufox Turnstile solver and temp email.

The solver and email compatibility routes are deliberately mounted on one
Quart application because the solver browser pool is process-local.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import shutil
import sys
import tempfile
import time
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    import modal  # type: ignore
except ModuleNotFoundError:  # pragma: no cover - permits local unit tests

    class _Image:
        def __getattr__(self, _name):
            return lambda *args, **kwargs: self

    class _Volume:
        @staticmethod
        def from_name(name, create_if_missing=True):
            return types.SimpleNamespace(name=name, commit=lambda: None, reload=lambda: None)

    class _Secret:
        @staticmethod
        def from_name(name):
            return types.SimpleNamespace(name=name)

    class _App:
        def __init__(self, name):
            self.name = name

        def function(self, *args, **kwargs):
            return lambda fn: fn

    class _Modal(types.SimpleNamespace):
        App = _App
        Image = types.SimpleNamespace(debian_slim=lambda **kwargs: _Image())
        Volume = _Volume
        Secret = _Secret
        Period = staticmethod(lambda **kwargs: types.SimpleNamespace(**kwargs))
        asgi_app = staticmethod(lambda: lambda fn: fn)

    modal = _Modal()

from quart import Quart, current_app, jsonify, request

APP_NAME = "grok2api-register-sandbox"
DATA_DIR = "/data"
PROFILE_DIR = f"{DATA_DIR}/camoufox-profile"
INBOX_ROUTES_PATH = f"{DATA_DIR}/inbox-routes.json"
PROTECTED_PREFIXES = ("/turnstile", "/result", "/mailbox/", "/emails/", "/inbox/")

app = modal.App(APP_NAME)
volume = modal.Volume.from_name("grok2api-register-data", create_if_missing=True)
secret = modal.Secret.from_name("grok2api-register-secrets")

# Camoufox is Firefox-based, so its GTK/X11/DBus runtime is installed explicitly.
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install(
        "ca-certificates",
        "dbus-x11",
        "libasound2",
        "libatk-bridge2.0-0",
        "libatk1.0-0",
        "libdbus-1-3",
        "libdbus-glib-1-2",
        "libdrm2",
        "libgbm1",
        "libgtk-3-0",
        "libnss3",
        "libx11-xcb1",
        "libxcomposite1",
        "libxdamage1",
        "libxfixes3",
        "libxrandr2",
        "libxshmfence1",
        "unzip",
        "wget",
        "xvfb",
    )
    .pip_install(
        "quart>=0.20.0",
        "playwright==1.51.0",
        "patchright==1.51.0",
        "camoufox==0.4.11",
        "rich>=13.0.0",
        "httpx>=0.28.1",
        "curl_cffi>=0.13.0",
    )
    .run_commands(
        "playwright install --with-deps chromium",
        "patchright install chromium",
        "python -m camoufox fetch",
        # Firefox 136+ uses ARCH_SET_GS, which Modal's current gVisor runtime
        # rejects. Firefox 135 is the newest Camoufox build proven by the spike.
        "wget -q https://github.com/daijro/camoufox/releases/download/v135.0.1-beta.24/camoufox-135.0.1-beta.24-lin.x86_64.zip -O /tmp/camoufox.zip"
        " && mkdir -p /opt/camoufox-135 && unzip -q /tmp/camoufox.zip -d /opt/camoufox-135"
        " && rm /tmp/camoufox.zip",
    )
    .add_local_dir("scripts/turnstile_solver", "/opt/solver")
)


@dataclass
class GatewayState:
    solver: Any
    browser_actual: str = "camoufox"
    volume_ok: bool = False
    startup_error: str | None = None
    buckets: dict[str, tuple[float, int]] = field(default_factory=dict)
    rate_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    inbox_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cleanup_task: asyncio.Task[Any] | None = None


def _upstreams() -> dict[str, str]:
    try:
        value = json.loads(os.getenv("EMAIL_UPSTREAMS_JSON", ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    result: dict[str, str] = {}
    for domain, url in value.items():
        key, endpoint = str(domain).strip().lower(), str(url).strip().rstrip("/")
        if key and endpoint.startswith(("https://", "http://")):
            result[key] = endpoint
    return result


def _upstream_headers() -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if token := os.getenv("CLOUDFLARE_API_TOKEN", "").strip():
        headers["Authorization"] = f"Bearer {token}"
    if password := os.getenv("ADMIN_PASSWORD", "").strip():
        headers["x-admin-auth"] = password
    return headers


def _client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    return forwarded.split(",", 1)[0].strip() or request.remote_addr or "unknown"


async def _rate_allowed(state: GatewayState) -> bool:
    limit = max(1, int(os.getenv("GATEWAY_RATE_LIMIT_PER_MINUTE", "30")))
    now = time.monotonic()
    ip = _client_ip()
    async with state.rate_lock:
        start, count = state.buckets.get(ip, (now, 0))
        if now - start >= 60:
            start, count = now, 0
        if count >= limit:
            return False
        state.buckets[ip] = (start, count + 1)
        return True


def _volume_probe() -> bool:
    try:
        Path(DATA_DIR).mkdir(parents=True, exist_ok=True)
        probe = Path(DATA_DIR) / ".health-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _load_inbox_routes() -> dict[str, str]:
    try:
        value = json.loads(Path(INBOX_ROUTES_PATH).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


async def _remember_inboxes(state: GatewayState, messages: Any, upstream: str) -> None:
    if not isinstance(messages, list):
        return
    ids = [str(item["id"]) for item in messages if isinstance(item, dict) and item.get("id")]
    if not ids:
        return
    async with state.inbox_lock:
        routes = _load_inbox_routes()
        routes.update({mail_id: upstream for mail_id in ids})
        Path(DATA_DIR).mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix="inbox-routes-", dir=DATA_DIR)
        os.close(fd)
        temp = Path(temp_name)
        try:
            temp.write_text(json.dumps(routes, sort_keys=True) + "\n", encoding="utf-8")
            temp.replace(INBOX_ROUTES_PATH)
            volume.commit()
        finally:
            temp.unlink(missing_ok=True)


async def _proxy(method: str, url: str, **kwargs: Any) -> Any:
    client = current_app.config.get("HTTP_CLIENT")
    if client is not None:
        return await getattr(client, method)(url, **kwargs)

    # The Cloudflare mail worker rejects Modal's default httpx TLS signature
    # (Cloudflare 1010). Match the established registration client's browser
    # fingerprint while keeping blocking I/O off Quart's event loop.
    from curl_cffi import requests as curl_requests

    return await asyncio.to_thread(
        curl_requests.request,
        method.upper(),
        url,
        impersonate="chrome",
        timeout=20,
        allow_redirects=False,
        **kwargs,
    )


def _response_json(response: Any, default: Any) -> Any:
    try:
        return response.json()
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def _solver_imports() -> tuple[Any, Any, Any, Any]:
    solver_dir = (
        "/opt/solver"
        if Path("/opt/solver").is_dir()
        else str(Path(__file__).parent / "scripts/turnstile_solver")
    )
    if solver_dir not in sys.path:
        sys.path.insert(0, solver_dir)
    from api_solver import TurnstileAPIServer
    from db_results import cleanup_old_results, init_db, set_commit_callback

    return TurnstileAPIServer, init_db, cleanup_old_results, set_commit_callback


def build_app(solver: Any | None = None) -> Quart:
    TurnstileAPIServer, init_db, cleanup_old_results, set_commit_callback = _solver_imports()
    solver = solver or TurnstileAPIServer(
        headless=True,
        useragent=None,
        debug=False,
        browser_type="camoufox",
        thread=2,
        proxy_support=False,
        use_random_config=True,
        browser_name=None,
        browser_version=None,
    )
    quart_app: Quart = solver.app
    # Replace the stock startup so Camoufox failure can take the required
    # Chromium fallback without creating a second ASGI application.
    quart_app.before_serving_funcs.clear()
    state = GatewayState(solver=solver)
    quart_app.config["GATEWAY_STATE"] = state

    @quart_app.before_serving
    async def gateway_startup() -> None:
        try:
            reload_volume = getattr(volume.reload, "aio", volume.reload)
            reloaded = reload_volume()
            if asyncio.iscoroutine(reloaded):
                await reloaded
        except Exception:
            pass
        Path(PROFILE_DIR).mkdir(parents=True, exist_ok=True)
        state.volume_ok = _volume_probe()
        set_commit_callback(getattr(volume.commit, "aio", volume.commit))
        await init_db()
        try:
            solver.browser_type = "camoufox"
            await solver._initialize_browser()
            state.browser_actual = "camoufox"
        except Exception:
            solver.browser_type = "chromium"
            solver.browser_pool = asyncio.Queue()
            try:
                await solver._initialize_browser()
                state.browser_actual = "chromium"
            except Exception as exc:
                state.startup_error = f"browser initialization failed: {type(exc).__name__}"

        async def periodic_cleanup() -> None:
            while True:
                await asyncio.sleep(3600)
                await cleanup_old_results(days_old=7)

        state.cleanup_task = asyncio.create_task(periodic_cleanup())

    @quart_app.after_serving
    async def gateway_shutdown() -> None:
        if state.cleanup_task is not None:
            state.cleanup_task.cancel()
            try:
                await state.cleanup_task
            except asyncio.CancelledError:
                pass

    @quart_app.before_request
    async def protect_gateway() -> Any:
        if not request.path.startswith(PROTECTED_PREFIXES):
            return None
        expected = os.getenv("GATEWAY_AUTH_TOKEN", "").strip()
        if not expected:
            return jsonify({"error": "gateway auth is not configured"}), 503
        auth = request.headers.get("Authorization", "")
        provided = auth[7:].strip() if auth.startswith("Bearer ") else ""
        if not provided or not hmac.compare_digest(provided, expected):
            return jsonify({"error": "unauthorized"}), 401
        if not await _rate_allowed(state):
            return jsonify({"error": "rate limit exceeded"}), 429
        if request.path.startswith(("/turnstile", "/result")) and state.startup_error:
            return jsonify(
                {
                    "errorId": 1,
                    "errorCode": "ERROR_BROWSER_UNAVAILABLE",
                    "errorDescription": state.startup_error,
                }
            ), 503
        return None

    @quart_app.get("/health")
    async def health() -> Any:
        state.volume_ok = _volume_probe()
        pool_size = solver.browser_pool.qsize() if getattr(solver, "browser_pool", None) else 0
        ok = state.volume_ok and state.startup_error is None
        body = {
            "ok": ok,
            "browser_pool_size": pool_size,
            "browser_actual": state.browser_actual,
            "volume_ok": state.volume_ok,
            "domains_loaded": len(_upstreams()),
        }
        if state.startup_error:
            body["detail"] = state.startup_error
        return jsonify(body), 200 if ok else 500

    @quart_app.post("/mailbox/create")
    async def mailbox_create() -> Any:
        upstreams = _upstreams()
        if not upstreams:
            return jsonify({"success": False, "error": "email upstreams are not configured"}), 503
        payload = await request.get_json(silent=True) or {}
        name = str(payload.get("name") or "").strip()
        domain = str(payload.get("domain") or "").strip().lower()
        if not name:
            return jsonify({"success": False, "error": "mailbox name is required"}), 400
        if domain not in upstreams:
            return jsonify({"success": False, "error": "unknown or disallowed email domain"}), 400
        try:
            response = await _proxy(
                "post",
                f"{upstreams[domain]}/mailbox/create",
                json={"name": name, "domain": domain},
                headers=_upstream_headers(),
            )
            data = _response_json(response, {})
            if response.status_code != 200:
                return jsonify({"success": False, "error": "upstream mailbox creation failed"}), 500
            result = data.get("result", {}) if isinstance(data, dict) else {}
            address = str(result.get("email") or result.get("address") or "").strip().lower()
            if not address.endswith(f"@{domain}"):
                return jsonify(
                    {"success": False, "error": "upstream returned an invalid mailbox"}
                ), 500
            return jsonify({"success": True, "result": {"email": address}})
        except Exception:
            return jsonify({"success": False, "error": "upstream mailbox creation failed"}), 500

    @quart_app.get("/emails/<path:address>")
    async def emails(address: str) -> Any:
        mailbox = str(address).strip().lower()
        domain = mailbox.rsplit("@", 1)[1] if "@" in mailbox else ""
        upstreams = _upstreams()
        if not upstreams:
            return jsonify({"success": False, "error": "email upstreams are not configured"}), 503
        if domain not in upstreams:
            return jsonify({"success": False, "error": "unknown or disallowed email domain"}), 400
        try:
            response = await _proxy(
                "get",
                f"{upstreams[domain]}/emails/{quote(mailbox, safe='')}",
                params=dict(request.args),
                headers=_upstream_headers(),
            )
            if response.status_code == 404:
                return jsonify({"success": False, "error": "mailbox not found"}), 404
            if response.status_code != 200:
                return jsonify({"success": False, "error": "upstream mailbox lookup failed"}), 500
            data = _response_json(response, {})
            messages = data.get("result", data.get("results", [])) if isinstance(data, dict) else []
            if not isinstance(messages, list):
                messages = []
            await _remember_inboxes(state, messages, upstreams[domain])
            return jsonify({"success": True, "result": messages})
        except Exception:
            return jsonify({"success": False, "error": "upstream mailbox lookup failed"}), 500

    @quart_app.get("/inbox/<path:mailbox_id>")
    async def inbox(mailbox_id: str) -> Any:
        upstream = _load_inbox_routes().get(str(mailbox_id))
        if not upstream:
            return jsonify({"success": False, "error": "unknown mailbox"}), 404
        try:
            response = await _proxy(
                "get",
                f"{upstream}/inbox/{quote(str(mailbox_id), safe='')}",
                headers=_upstream_headers(),
            )
            if response.status_code == 404:
                return jsonify({"success": False, "error": "unknown mailbox"}), 404
            if response.status_code != 200:
                return jsonify({"success": False, "error": "upstream inbox lookup failed"}), 500
            data = _response_json(response, {})
            return jsonify(
                {
                    "success": True,
                    "result": data.get("result", data) if isinstance(data, dict) else {},
                }
            )
        except Exception:
            return jsonify({"success": False, "error": "upstream inbox lookup failed"}), 500

    return quart_app


@app.function(
    image=image,
    secrets=[secret],
    volumes={DATA_DIR: volume},
    env={
        "MODAL_DATA_DIR": DATA_DIR,
        "MODAL_SANDBOX_V2": "1",
        "CAMOUFOX_EXECUTABLE_PATH": "/opt/camoufox-135/camoufox-bin",
        "CAMOUFOX_HEADLESS_MODE": "virtual",
    },
    timeout=600,
    memory=4096,
    min_containers=1,
    max_containers=1,
)
@modal.asgi_app()
def web() -> Quart:
    return build_app()


@app.function(
    image=image,
    secrets=[secret],
    volumes={DATA_DIR: volume},
    env={"MODAL_DATA_DIR": DATA_DIR, "MODAL_SANDBOX_V2": "1"},
    timeout=300,
    max_containers=1,
)
async def cleanup_results() -> None:
    _, _, cleanup_old_results, set_commit_callback = _solver_imports()
    set_commit_callback(getattr(volume.commit, "aio", volume.commit))
    await cleanup_old_results(days_old=7)
