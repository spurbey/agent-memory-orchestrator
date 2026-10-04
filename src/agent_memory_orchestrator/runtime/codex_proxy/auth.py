"""Codex auth detection for upstream routing.

Detects whether the incoming request carries a ChatGPT subscription OAuth
JWT or a plain OpenAI API key, and resolves the correct upstream target and
any extra headers required.

Subscription path:  chatgpt.com/backend-api/responses
API-key path:       api.openai.com/v1/responses  (or whatever AMO_OPENAI_UPSTREAM is)

Logic is derived from headroom's _resolve_codex_routing_headers pattern.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field


_CHATGPT_BACKEND = "https://chatgpt.com/backend-api"


@dataclass(frozen=True)
class ResolvedUpstream:
    """Resolved upstream target for one request."""

    base_url: str          # e.g. "https://chatgpt.com/backend-api" or "https://api.openai.com/v1"
    responses_path: str    # path to append, e.g. "/responses"
    extra_headers: dict[str, str] = field(default_factory=dict)
    is_subscription: bool = False

    @property
    def responses_url(self) -> str:
        return self.base_url.rstrip("/") + self.responses_path


def resolve_upstream(request_headers: dict[str, str], default_upstream: str) -> ResolvedUpstream:
    """Return the correct upstream target for this request's auth type.

    Args:
        request_headers: Raw headers from the incoming proxy request (any case).
        default_upstream: Configured fallback, e.g. "https://api.openai.com/v1".
                          Already normalised by _normalize_base_url.
    """
    lower = {k.lower(): v for k, v in request_headers.items()}

    # 1. Explicit ChatGPT-Account-ID — subscription, forward as-is
    if "chatgpt-account-id" in lower:
        return ResolvedUpstream(
            base_url=_CHATGPT_BACKEND,
            responses_path="/codex/responses",
            extra_headers={"ChatGPT-Account-ID": lower["chatgpt-account-id"]},
            is_subscription=True,
        )

    # 2. Try to decode the bearer JWT and check for chatgpt_account_id claim
    payload = _decode_bearer_jwt_payload(lower.get("authorization", ""))
    if payload is not None:
        auth_block = payload.get("https://api.openai.com/auth") or {}
        raw_account_id = auth_block.get("chatgpt_account_id") if isinstance(auth_block, dict) else None
        account_id = raw_account_id.strip() if isinstance(raw_account_id, str) else ""
        if account_id:
            return ResolvedUpstream(
                base_url=_CHATGPT_BACKEND,
                responses_path="/codex/responses",
                extra_headers={"ChatGPT-Account-ID": account_id},
                is_subscription=True,
            )

    # 3. Plain API key or unrecognised token — use default upstream
    return ResolvedUpstream(
        base_url=default_upstream,
        responses_path="/responses",
        is_subscription=False,
    )


def _decode_bearer_jwt_payload(authorization: str) -> dict | None:
    """Extract JWT payload dict from an Authorization: Bearer <token> header.

    Returns None if the token is not a valid JWT or not a bearer token.
    Does NOT verify the signature — we only need the payload claims.
    """
    if not authorization.lower().startswith("bearer "):
        return None
    token = authorization[7:].strip()
    parts = token.split(".")
    if len(parts) != 3:
        return None
    raw = parts[1]
    # Re-pad to a valid base64 length
    raw += "=" * (-len(raw) % 4)
    try:
        decoded = base64.urlsafe_b64decode(raw)
        payload = json.loads(decoded)
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


__all__ = ["ResolvedUpstream", "resolve_upstream"]
