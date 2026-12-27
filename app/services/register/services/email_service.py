"""Email service for temporary inbox creation."""

from __future__ import annotations

import json
import os
import random
import string
from typing import Tuple, Optional
from urllib.parse import quote

import requests

from app.core.config import get_config


def _read_upstream_map() -> dict[str, str]:
    raw = os.getenv("EMAIL_UPSTREAMS_JSON", "")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    cleaned: dict[str, str] = {}
    for domain, url in value.items():
        domain_name = str(domain).strip().lower()
        url_value = str(url).strip()
        if domain_name and url_value:
            cleaned[domain_name] = url_value.rstrip("/")
    return cleaned


class EmailService:
    """Email service wrapper."""

    def __init__(
        self,
        worker_domain: Optional[str] = None,
        email_domain: Optional[str] = None,
        admin_password: Optional[str] = None,
        api_mode: Optional[str] = None,
    ) -> None:
        self.email_domain = (
            email_domain or get_config("register.email_domain", "") or os.getenv("EMAIL_DOMAIN", "")
        ).strip()
        allowlist = _read_upstream_map()
        worker_value = (
            worker_domain
            or get_config("register.worker_domain", "")
            or os.getenv("WORKER_DOMAIN", "")
        ).strip()
        if worker_value and not worker_value.startswith(("http://", "https://")):
            worker_value = f"https://{worker_value}"
        if self.email_domain and allowlist:
            domain_key = self.email_domain.lower()
            mapped = allowlist.get(domain_key) or allowlist.get(self.email_domain)
            if mapped:
                worker_value = mapped
            else:
                raise ValueError(
                    f"Email domain '{self.email_domain}' is not in EMAIL_UPSTREAMS_JSON allowlist"
                )
        self.worker_url = worker_value.rstrip("/") if worker_value else ""
        self.worker_domain = self.worker_url
        self.admin_password = (
            admin_password
            or get_config("register.admin_password", "")
            or os.getenv("ADMIN_PASSWORD", "")
        ).strip()
        self.gateway_auth_token = os.getenv("GATEWAY_AUTH_TOKEN", "").strip()
        mode = (
            (
                api_mode
                or get_config("register.email_api_mode", "")
                or os.getenv("EMAIL_API_MODE", "")
                or "auto"
            )
            .strip()
            .lower()
        )
        aliases = {
            "cloudflare": "legacy",
            "cloudflare_temp_email": "legacy",
            "cfmail": "legacy",
            "modern": "simple",
            "custom": "simple",
        }
        self.api_mode = aliases.get(mode, mode)
        if self.api_mode == "auto":
            self.api_mode = "legacy" if self.admin_password else "simple"

        if not self.worker_url or not self.email_domain:
            raise ValueError(
                "Missing required email settings: register.worker_domain, register.email_domain"
            )
        if self.api_mode not in {"legacy", "simple"}:
            raise ValueError("register.email_api_mode must be auto, legacy, or simple")
        if self.api_mode == "legacy" and not self.admin_password:
            raise ValueError("register.admin_password is required for legacy temp-mail API mode")

    def _generate_random_name(self) -> str:
        letters1 = "".join(random.choices(string.ascii_lowercase, k=random.randint(4, 6)))
        numbers = "".join(random.choices(string.digits, k=random.randint(1, 3)))
        letters2 = "".join(random.choices(string.ascii_lowercase, k=random.randint(0, 5)))
        return letters1 + numbers + letters2

    def create_email(self) -> Tuple[Optional[str], Optional[str]]:
        """Create a temporary mailbox. Returns (jwt, address)."""
        if self.api_mode == "simple":
            return self._create_simple_email()

        url = f"{self.worker_url}/admin/new_address"
        try:
            random_name = self._generate_random_name()
            res = requests.post(
                url,
                json={
                    "enablePrefix": True,
                    "name": random_name,
                    "domain": self.email_domain,
                },
                headers={
                    "x-admin-auth": self.admin_password,
                    "Content-Type": "application/json",
                },
                timeout=10,
            )
            if res.status_code == 200:
                data = res.json()
                return data.get("jwt"), data.get("address")
            print(f"[-] Email create failed: {res.status_code} - {res.text}")
        except Exception as exc:  # pragma: no cover - network/remote errors
            print(f"[-] Email create error ({url}): {exc}")
        return None, None

    def _create_simple_email(self) -> Tuple[Optional[str], Optional[str]]:
        """Create an inbox using POST /mailbox/create.

        This API looks mail up by recipient address, so the returned mailbox
        reference is the address itself rather than a JWT.
        """
        url = f"{self.worker_url}/mailbox/create"
        try:
            res = requests.post(
                url,
                json={"name": self._generate_random_name(), "domain": self.email_domain},
                headers=self._simple_headers(),
                timeout=10,
            )
            if res.status_code == 200:
                data = res.json() or {}
                result = data.get("result") if isinstance(data.get("result"), dict) else {}
                address = (
                    result.get("email")
                    or result.get("address")
                    or data.get("email")
                    or data.get("address")
                )
                if address:
                    address = str(address).strip().lower()
                    # Round-robin/multi-domain upstreams may return any
                    # allowlisted domain; accept those, not just email_domain.
                    allowed = {d.lower() for d in _read_upstream_map()} or (
                        {self.email_domain.lower()} if self.email_domain else set()
                    )
                    domain = address.rsplit("@", 1)[1] if "@" in address else ""
                    if domain in allowed:
                        return address, address
                    print(f"[-] Email create returned unexpected domain: {address}")
                    return None, None
            print(f"[-] Email create failed: {res.status_code} - {res.text}")
        except Exception as exc:  # pragma: no cover - network/remote errors
            print(f"[-] Email create error ({url}): {exc}")
        return None, None

    def fetch_first_email(self, jwt: str) -> Optional[str]:
        """Fetch the first email content for the mailbox."""
        if self.api_mode == "simple":
            return self._fetch_first_simple_email(jwt)

        try:
            res = requests.get(
                f"{self.worker_url}/api/mails",
                params={"limit": 10, "offset": 0},
                headers={
                    "Authorization": f"Bearer {jwt}",
                    "Content-Type": "application/json",
                },
                timeout=10,
            )
            if res.status_code == 200:
                data = res.json()
                if data.get("results"):
                    return data["results"][0].get("raw")
            return None
        except Exception as exc:  # pragma: no cover - network/remote errors
            print(f"Email fetch failed: {exc}")
            return None

    @staticmethod
    def _message_content(message: object) -> Optional[str]:
        if not isinstance(message, dict):
            return None
        for key in ("raw", "html", "html_content", "text", "text_content", "content"):
            value = message.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return None

    def _simple_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.gateway_auth_token:
            headers["Authorization"] = f"Bearer {self.gateway_auth_token}"
        return headers

    def _fetch_first_simple_email(self, mailbox_ref: str) -> Optional[str]:
        address = str(mailbox_ref or "").strip().lower()
        if not address:
            return None
        try:
            res = requests.get(
                f"{self.worker_url}/emails/{quote(address, safe='')}",
                params={"limit": 10, "offset": 0},
                headers=self._simple_headers(),
                timeout=10,
            )
            if res.status_code != 200:
                return None
            data = res.json() or {}
            messages = data.get("result") or data.get("results") or []
            if not isinstance(messages, list) or not messages:
                return None
            first = messages[0]
            content = self._message_content(first)
            if content:
                return content

            if isinstance(first, dict) and first.get("id"):
                detail = requests.get(
                    f"{self.worker_url}/inbox/{quote(str(first['id']), safe='')}",
                    headers=self._simple_headers(),
                    timeout=10,
                )
                if detail.status_code == 200:
                    detail_data = detail.json() or {}
                    return self._message_content(detail_data.get("result") or detail_data)
            return None
        except Exception as exc:  # pragma: no cover - network/remote errors
            print(f"Email fetch failed: {exc}")
            return None
