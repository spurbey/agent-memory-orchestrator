"""Codex Responses WebSocket relay with rg-output mutation."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any

import websockets
from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from .auth import ResolvedUpstream, resolve_upstream
from .session import ProxySessionState


logger = logging.getLogger("uvicorn.error")
MutationFn = Callable[[bytes, frozenset[str], str], bytes]
_REQUIRED_BETA = "responses_websockets=2026-02-06"
_SKIP_HEADERS = frozenset(
    {
        "host",
        "connection",
        "upgrade",
        "content-length",
        "transfer-encoding",
        "sec-websocket-key",
        "sec-websocket-version",
        "sec-websocket-extensions",
        "sec-websocket-accept",
        "sec-websocket-protocol",
    }
)


async def relay_responses_websocket(
    client: WebSocket,
    *,
    default_upstream: str,
    mutate: MutationFn,
) -> None:
    headers = dict(client.headers)
    resolved = resolve_upstream(headers, default_upstream)
    upstream_url = _websocket_url(resolved)
    subprotocols = _subprotocols(headers)
    upstream_headers = _forward_headers(headers, resolved)
    state = ProxySessionState()

    try:
        async with websockets.connect(
            upstream_url,
            additional_headers=upstream_headers,
            subprotocols=subprotocols or None,
            open_timeout=30,
            close_timeout=10,
            ping_interval=20,
            ping_timeout=None,
            max_size=None,
        ) as upstream:
            await client.accept(subprotocol=upstream.subprotocol)
            logger.info(
                "Codex WebSocket connected route=%s subprotocol=%s",
                "chatgpt_subscription" if resolved.is_subscription else "openai_api",
                upstream.subprotocol or "none",
            )
            await _pump(client, upstream, state=state, mutate=mutate)
    except WebSocketDisconnect:
        return
    except Exception as exc:
        logger.warning("Codex WebSocket relay failed: %s", type(exc).__name__)
        try:
            await client.close(code=1011, reason="upstream relay failed")
        except Exception:
            pass


async def _pump(client: WebSocket, upstream: Any, *, state: ProxySessionState, mutate: MutationFn) -> None:
    async def client_to_upstream() -> None:
        while True:
            event = await client.receive()
            if event["type"] == "websocket.disconnect":
                return
            message: str | bytes | None = event.get("bytes")
            if message is None:
                message = event.get("text")
            if message is None:
                continue
            payload = _json_object(message)
            if payload is not None:
                state.observe_client_payload(payload)
                call_ids = state.rg_output_call_ids(payload)
                if call_ids:
                    raw = message if isinstance(message, bytes) else message.encode("utf-8")
                    ranked = mutate(raw, call_ids, state.user_goal)
                    if ranked != raw:
                        logger.info("AMO ranked rg output calls=%d", len(call_ids))
                        message = ranked if isinstance(message, bytes) else ranked.decode("utf-8")
            await upstream.send(message)

    async def upstream_to_client() -> None:
        async for message in upstream:
            payload = _json_object(message)
            if payload is not None:
                state.observe_upstream_payload(payload)
            if isinstance(message, bytes):
                await client.send_bytes(message)
            else:
                await client.send_text(message)

    tasks = {asyncio.create_task(client_to_upstream()), asyncio.create_task(upstream_to_client())}
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    for task in done:
        error = task.exception()
        if error is not None and not isinstance(error, WebSocketDisconnect):
            raise error


def _websocket_url(resolved: ResolvedUpstream) -> str:
    base = resolved.base_url.rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://") :]
    return base + resolved.responses_path


def _subprotocols(headers: dict[str, str]) -> list[str]:
    raw = next((value for key, value in headers.items() if key.lower() == "sec-websocket-protocol"), "")
    return [value.strip() for value in raw.split(",") if value.strip()]


def _forward_headers(headers: dict[str, str], resolved: ResolvedUpstream) -> dict[str, str]:
    forwarded = {key: value for key, value in headers.items() if key.lower() not in _SKIP_HEADERS}
    forwarded.update(resolved.extra_headers)
    beta_key = next((key for key in forwarded if key.lower() == "openai-beta"), "OpenAI-Beta")
    beta_tokens = [value.strip() for value in forwarded.get(beta_key, "").split(",") if value.strip()]
    if _REQUIRED_BETA not in beta_tokens:
        beta_tokens.append(_REQUIRED_BETA)
    forwarded[beta_key] = ",".join(beta_tokens)
    return forwarded


def _json_object(message: str | bytes) -> dict[str, Any] | None:
    try:
        payload = json.loads(message)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


__all__ = ["relay_responses_websocket"]
