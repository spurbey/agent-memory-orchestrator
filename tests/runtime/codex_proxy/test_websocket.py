from __future__ import annotations

from agent_memory_orchestrator.runtime.codex_proxy.auth import ResolvedUpstream
from agent_memory_orchestrator.runtime.codex_proxy.websocket import (
    _forward_headers,
    _subprotocols,
    _websocket_url,
)


def test_subscription_websocket_url_targets_codex_backend() -> None:
    resolved = ResolvedUpstream(
        base_url="https://chatgpt.com/backend-api",
        responses_path="/codex/responses",
        is_subscription=True,
    )

    assert _websocket_url(resolved) == "wss://chatgpt.com/backend-api/codex/responses"


def test_subprotocol_is_preserved_outside_forwarded_headers() -> None:
    headers = {"sec-websocket-protocol": "codex, responses", "authorization": "Bearer token"}
    resolved = ResolvedUpstream(base_url="https://api.openai.com/v1", responses_path="/responses")

    assert _subprotocols(headers) == ["codex", "responses"]
    forwarded = _forward_headers(headers, resolved)
    assert "sec-websocket-protocol" not in {key.lower() for key in forwarded}
    assert forwarded["authorization"] == "Bearer token"


def test_required_responses_beta_is_merged_once() -> None:
    resolved = ResolvedUpstream(base_url="https://api.openai.com/v1", responses_path="/responses")
    forwarded = _forward_headers(
        {"openai-beta": "other_feature=1,responses_websockets=2026-02-06"},
        resolved,
    )

    assert forwarded["openai-beta"].split(",").count("responses_websockets=2026-02-06") == 1
