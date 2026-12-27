from app.services.register.services import email_service as email_service_module


class FakeResponse:
    def __init__(self, status_code=200, data=None, text=""):
        self.status_code = status_code
        self._data = data or {}
        self.text = text

    def json(self):
        return self._data


def test_simple_email_api_create_and_fetch(monkeypatch):
    calls = []

    def fake_post(url, **kwargs):
        calls.append(("POST", url, kwargs))
        return FakeResponse(data={"success": True, "result": {"email": "probe@aitoolpool.com"}})

    def fake_get(url, **kwargs):
        calls.append(("GET", url, kwargs))
        return FakeResponse(
            data={"success": True, "result": [{"id": "m1", "raw": "<b>Code 123-456</b>"}]}
        )

    monkeypatch.setattr(email_service_module.requests, "post", fake_post)
    monkeypatch.setattr(email_service_module.requests, "get", fake_get)

    service = email_service_module.EmailService(
        worker_domain="https://mail.aitoolpool.com/",
        email_domain="aitoolpool.com",
        admin_password="",
        api_mode="simple",
    )
    mailbox_ref, address = service.create_email()

    assert mailbox_ref == "probe@aitoolpool.com"
    assert address == "probe@aitoolpool.com"
    assert service.fetch_first_email(mailbox_ref) == "<b>Code 123-456</b>"
    assert calls[0][1] == "https://mail.aitoolpool.com/mailbox/create"
    assert calls[1][1] == "https://mail.aitoolpool.com/emails/probe%40aitoolpool.com"


def test_legacy_email_api_remains_supported(monkeypatch):
    calls = []

    def fake_post(url, **kwargs):
        calls.append(("POST", url, kwargs))
        return FakeResponse(data={"jwt": "mail-jwt", "address": "old@example.com"})

    def fake_get(url, **kwargs):
        calls.append(("GET", url, kwargs))
        return FakeResponse(data={"results": [{"raw": "legacy body"}]})

    monkeypatch.setattr(email_service_module.requests, "post", fake_post)
    monkeypatch.setattr(email_service_module.requests, "get", fake_get)

    service = email_service_module.EmailService(
        worker_domain="mail.example.com",
        email_domain="example.com",
        admin_password="secret",
        api_mode="legacy",
    )
    jwt, address = service.create_email()

    assert (jwt, address) == ("mail-jwt", "old@example.com")
    assert service.fetch_first_email(jwt) == "legacy body"
    assert calls[0][1] == "https://mail.example.com/admin/new_address"
    assert calls[1][1] == "https://mail.example.com/api/mails"
