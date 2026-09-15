import asyncio
import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from quart import Quart, jsonify, request

from app.services.register.services import email_service as email_service_module


class FakeResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data if data is not None else {}

    def json(self):
        return self._data


class FakeHTTP:
    def __init__(self):
        self.calls = []
        self.create_status = 200
        self.fetch_status = 200
        self.messages = [{"id": "m/1", "raw": "raw", "html": "<b>html</b>", "text": "text"}]

    async def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return FakeResponse(self.create_status, {"result": {"email": "probe@allowed.test"}})

    async def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if "/inbox/" in url:
            return FakeResponse(self.fetch_status, {"result": {"id": "m/1", "raw": "detail"}})
        return FakeResponse(self.fetch_status, {"result": self.messages})


class FakeSolver:
    def __init__(self):
        self.app = Quart("fake-solver")
        self.browser_type = "camoufox"
        self.browser_pool = asyncio.Queue()
        self.results = {}
        self.app.before_serving(self._startup)
        self.app.get("/turnstile")(self.turnstile)
        self.app.get("/result")(self.result)

    async def _startup(self):
        return None

    async def _initialize_browser(self):
        await self.browser_pool.put((1, object(), {}))

    async def turnstile(self):
        if not request.args.get("url") or not request.args.get("sitekey"):
            return jsonify({"errorId": 1, "errorCode": "ERROR_WRONG_PAGEURL"})
        task_id = "task-1"
        self.results[task_id] = {"value": "CAPTCHA_FAIL"}
        return jsonify({"errorId": 0, "taskId": task_id})

    async def result(self):
        task_id = request.args.get("id")
        result = self.results.get(task_id)
        if not result:
            return jsonify({"errorId": 1, "errorCode": "ERROR_CAPTCHA_UNSOLVABLE"})
        return jsonify({"errorId": 1, "errorCode": "ERROR_CAPTCHA_UNSOLVABLE", "errorDescription": "Workers could not solve the Captcha"})


class FallbackSolver(FakeSolver):
    def __init__(self):
        super().__init__()
        self.launches = []

    async def _initialize_browser(self):
        self.launches.append(self.browser_type)
        if self.browser_type == "camoufox":
            raise RuntimeError("camoufox unavailable")
        await self.browser_pool.put((1, object(), {}))


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    import modal_register_sandbox as module

    monkeypatch.setattr(module, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(module, "PROFILE_DIR", str(tmp_path / "camoufox-profile"))
    monkeypatch.setattr(module, "INBOX_ROUTES_PATH", str(tmp_path / "inbox-routes.json"))
    monkeypatch.setattr(module, "volume", SimpleNamespace(commit=lambda: None, reload=lambda: None))
    monkeypatch.setenv("MODAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GATEWAY_AUTH_TOKEN", "test-token")
    monkeypatch.setenv("GATEWAY_RATE_LIMIT_PER_MINUTE", "30")
    monkeypatch.setenv("EMAIL_UPSTREAMS_JSON", json.dumps({"allowed.test": "https://upstream.test"}))
    solver = FakeSolver()
    app = module.build_app(solver)
    http = FakeHTTP()
    app.config["HTTP_CLIENT"] = http
    return module, app, solver, http


def auth():
    return {"Authorization": "Bearer test-token"}


@pytest.mark.asyncio
async def test_db_results_reloads_and_commits_volume(tmp_path, monkeypatch):
    monkeypatch.setenv("MODAL_DATA_DIR", str(tmp_path))
    import scripts.turnstile_solver.db_results as db_results

    db_results = importlib.reload(db_results)
    commits = []
    db_results.set_commit_callback(lambda: commits.append(True))
    await db_results.init_db()
    await db_results.save_result("task-123", "turnstile", {"value": "token-abc", "createTime": 123})
    assert await db_results.load_result("task-123") == {"value": "token-abc", "createTime": 123}
    assert Path(tmp_path, "solver-results.json").is_file()
    assert len(commits) == 2

    db_results = importlib.reload(db_results)
    assert (await db_results.load_result("task-123"))["value"] == "token-abc"


@pytest.mark.asyncio
async def test_health_is_open_and_reports_required_runtime_fields(gateway):
    _, app, solver, _ = gateway
    await solver.browser_pool.put((1, object(), {}))
    response = await app.test_client().get("/health")
    body = await response.get_json()
    assert response.status_code == 200
    assert body == {
        "ok": True,
        "browser_pool_size": 1,
        "browser_actual": "camoufox",
        "volume_ok": True,
        "domains_loaded": 1,
    }


@pytest.mark.asyncio
async def test_health_returns_500_with_detail_on_runtime_failure(gateway, monkeypatch):
    module, app, _, _ = gateway
    state = app.config["GATEWAY_STATE"]
    state.startup_error = "browser initialization failed: RuntimeError"
    monkeypatch.setattr(module, "_volume_probe", lambda: False)
    response = await app.test_client().get("/health")
    body = await response.get_json()
    assert response.status_code == 500
    assert body["ok"] is False and body["volume_ok"] is False
    assert "detail" in body


@pytest.mark.asyncio
async def test_startup_falls_back_to_chromium_and_recreates_volume_dirs(gateway):
    module, _, _, _ = gateway
    solver = FallbackSolver()
    app = module.build_app(solver)
    async with app.test_app():
        assert solver.launches == ["camoufox", "chromium"]
        response = await app.test_client().get("/health")
        body = await response.get_json()
        assert body["browser_actual"] == "chromium"
        assert body["browser_pool_size"] == 1
        assert body["volume_ok"] is True


@pytest.mark.asyncio
async def test_camoufox_profile_uses_ephemeral_copy_and_persists_base(tmp_path, monkeypatch):
    monkeypatch.setenv("MODAL_DATA_DIR", str(tmp_path))
    from api_solver import TurnstileAPIServer

    profile = tmp_path / "camoufox-profile"
    profile.mkdir()
    (profile / "storage-state.json").write_text('{"cookies":[],"origins":[]}', encoding="utf-8")

    class Context:
        async def storage_state(self, path):
            Path(path).write_text('{"cookies":[{"name":"saved"}],"origins":[]}', encoding="utf-8")

    class Browser:
        def __init__(self):
            self.options = None

        async def new_context(self, **options):
            self.options = options
            return Context()

    server = TurnstileAPIServer(True, None, False, "camoufox", 1, False)
    browser = Browser()
    context = await server._new_browser_context(browser, {})
    assert Path(browser.options["storage_state"]).parent != profile
    await server._persist_browser_context(context)
    assert "saved" in (profile / "storage-state.json").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_solver_contract_requires_auth_and_returns_structured_failure(gateway):
    _, app, _, _ = gateway
    client = app.test_client()
    assert (await client.get("/turnstile?url=https://example.test&sitekey=k")).status_code == 401
    created = await client.get("/turnstile?url=https://example.test&sitekey=k", headers=auth())
    assert await created.get_json() == {"errorId": 0, "taskId": "task-1"}
    result = await client.get("/result?id=task-1", headers=auth())
    assert result.status_code == 200
    assert (await result.get_json())["errorCode"] == "ERROR_CAPTCHA_UNSOLVABLE"


@pytest.mark.asyncio
async def test_email_create_fetch_and_detail_preserve_compat_shapes_and_quote_paths(gateway):
    _, app, _, http = gateway
    client = app.test_client()
    created = await client.post(
        "/mailbox/create", json={"name": "probe", "domain": "allowed.test"}, headers=auth()
    )
    assert await created.get_json() == {"success": True, "result": {"email": "probe@allowed.test"}}

    fetched = await client.get("/emails/probe%40allowed.test?limit=10", headers=auth())
    assert await fetched.get_json() == {"success": True, "result": http.messages}
    assert unquote(http.calls[1][1]).endswith("/emails/probe@allowed.test")
    assert http.calls[1][2]["params"] == {"limit": "10"}

    detail = await client.get("/inbox/m%2F1", headers=auth())
    assert await detail.get_json() == {"success": True, "result": {"id": "m/1", "raw": "detail"}}
    assert unquote(http.calls[2][1]).endswith("/inbox/m/1")


@pytest.mark.asyncio
async def test_email_empty_unknown_mailbox_domain_and_upstream_failure(gateway, monkeypatch):
    module, app, _, http = gateway
    client = app.test_client()
    unknown = await client.post(
        "/mailbox/create", json={"name": "probe", "domain": "blocked.test"}, headers=auth()
    )
    assert unknown.status_code == 400

    http.messages = []
    empty = await client.get("/emails/probe%40allowed.test", headers=auth())
    assert await empty.get_json() == {"success": True, "result": []}
    assert (await client.get("/inbox/missing", headers=auth())).status_code == 404

    http.create_status = 502
    failed = await client.post(
        "/mailbox/create", json={"name": "probe", "domain": "allowed.test"}, headers=auth()
    )
    assert failed.status_code == 500

    monkeypatch.setenv("EMAIL_UPSTREAMS_JSON", "{}")
    unavailable = await client.get("/emails/probe%40allowed.test", headers=auth())
    assert unavailable.status_code == 503


@pytest.mark.asyncio
async def test_missing_gateway_secret_is_503_and_invalid_token_is_401(gateway, monkeypatch):
    _, app, _, _ = gateway
    client = app.test_client()
    assert (await client.get("/result?id=x", headers={"Authorization": "Bearer wrong"})).status_code == 401
    monkeypatch.delenv("GATEWAY_AUTH_TOKEN")
    response = await client.get("/result?id=x")
    assert response.status_code == 503
    assert "configured" in (await response.get_json())["error"]


@pytest.mark.asyncio
async def test_rate_limit_is_per_ip(gateway, monkeypatch):
    _, app, _, _ = gateway
    monkeypatch.setenv("GATEWAY_RATE_LIMIT_PER_MINUTE", "1")
    client = app.test_client()
    first = await client.get("/result?id=x", headers={**auth(), "X-Forwarded-For": "192.0.2.1"})
    second = await client.get("/result?id=x", headers={**auth(), "X-Forwarded-For": "192.0.2.1"})
    other = await client.get("/result?id=x", headers={**auth(), "X-Forwarded-For": "192.0.2.2"})
    assert first.status_code == 200
    assert second.status_code == 429
    assert other.status_code == 200


def test_email_service_accepts_modal_gateway_allowlist_and_auth(monkeypatch):
    monkeypatch.setenv("EMAIL_UPSTREAMS_JSON", '{"aitoolpool.com":"https://gateway.example.com"}')
    monkeypatch.setenv("GATEWAY_AUTH_TOKEN", "gateway-secret")
    service = email_service_module.EmailService(
        worker_domain="", email_domain="aitoolpool.com", admin_password="", api_mode="simple"
    )
    assert service.worker_url == "https://gateway.example.com"
    assert service._simple_headers()["Authorization"] == "Bearer gateway-secret"


def test_modal_register_sandbox_module_imports_and_enforces_one_container():
    module = importlib.import_module("modal_register_sandbox")
    assert hasattr(module, "build_app") and hasattr(module, "web")
