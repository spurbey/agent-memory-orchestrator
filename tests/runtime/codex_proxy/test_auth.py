"""Tests for auth.py — upstream resolution for subscription vs API-key auth."""

from __future__ import annotations

import base64
import json

from agent_memory_orchestrator.runtime.codex_proxy.auth import (
    _CHATGPT_BACKEND,
    _decode_bearer_jwt_payload,
    resolve_upstream,
)

_DEFAULT = "https://api.openai.com/v1"


def _jwt(payload: dict) -> str:
    def _b64(d: dict) -> str:
        raw = json.dumps(d, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return f"{_b64({'alg': 'none'})}.{_b64(payload)}."


class TestDecodeJwt:
    def test_valid_jwt(self):
        token = _jwt({"sub": "user123"})
        payload = _decode_bearer_jwt_payload(f"Bearer {token}")
        assert payload == {"sub": "user123"}

    def test_not_bearer(self):
        assert _decode_bearer_jwt_payload("Basic abc") is None

    def test_not_jwt(self):
        assert _decode_bearer_jwt_payload("Bearer sk-abc123") is None

    def test_invalid_payload_base64(self):
        assert _decode_bearer_jwt_payload("Bearer header.!!!.sig") is None


class TestResolveUpstream:
    def test_explicit_chatgpt_account_id_header(self):
        r = resolve_upstream({"ChatGPT-Account-ID": "acct_123"}, _DEFAULT)
        assert r.is_subscription is True
        assert r.base_url == _CHATGPT_BACKEND
        assert r.extra_headers["ChatGPT-Account-ID"] == "acct_123"
        assert r.responses_url == f"{_CHATGPT_BACKEND}/codex/responses"

    def test_subscription_jwt_extracts_account_id(self):
        token = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acct_from_jwt"}})
        r = resolve_upstream({"authorization": f"Bearer {token}"}, _DEFAULT)
        assert r.is_subscription is True
        assert r.extra_headers["ChatGPT-Account-ID"] == "acct_from_jwt"
        assert r.responses_url == f"{_CHATGPT_BACKEND}/codex/responses"

    def test_api_key_jwt_uses_default_upstream(self):
        token = _jwt({"aud": ["https://api.openai.com/v1"]})
        r = resolve_upstream({"authorization": f"Bearer {token}"}, _DEFAULT)
        assert r.is_subscription is False
        assert r.base_url == _DEFAULT
        assert r.responses_url == f"{_DEFAULT}/responses"

    def test_plain_api_key_uses_default_upstream(self):
        r = resolve_upstream({"authorization": "Bearer sk-abc123"}, _DEFAULT)
        assert r.is_subscription is False
        assert r.base_url == _DEFAULT

    def test_no_auth_uses_default_upstream(self):
        r = resolve_upstream({}, _DEFAULT)
        assert r.is_subscription is False
        assert r.base_url == _DEFAULT

    def test_subscription_no_extra_headers_on_api_key(self):
        r = resolve_upstream({"authorization": "Bearer sk-abc"}, _DEFAULT)
        assert "ChatGPT-Account-ID" not in r.extra_headers

    def test_case_insensitive_account_id_header(self):
        r = resolve_upstream({"chatgpt-account-id": "acct_lower"}, _DEFAULT)
        assert r.is_subscription is True
        assert r.extra_headers["ChatGPT-Account-ID"] == "acct_lower"
