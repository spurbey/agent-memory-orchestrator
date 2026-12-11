"""HTTP application wiring for the AMO Codex proxy."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, Response, WebSocket
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from .auth import resolve_upstream
from .raw_store import ProxyRawOutputStore
from .ranker import ProxyRankToolHitsAdapter
from .tool_outputs import mutate_ranked_tool_outputs
from .websocket import relay_responses_websocket


_HOP_BY_HOP = frozenset(
    {
        "host",
        "content-length",
        "connection",
        "transfer-encoding",
        "accept-encoding",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "upgrade",
    }
)
_DEFAULT_UPSTREAM = "https://api.openai.com/v1"
_http_client: httpx.AsyncClient | None = None


def _normalize_base_url(raw: str) -> str:
    url = raw.rstrip("/")
    v1_pos = url.find("/v1")
    if v1_pos != -1:
        return url[: v1_pos + 3]
    return url + "/v1"


def _try_mutate(
    body: bytes,
    raw_store: ProxyRawOutputStore,
    ranker: ProxyRankToolHitsAdapter,
    *,
    allowed_call_ids: frozenset[str] | None = None,
    user_goal: str = "",
) -> bytes:
    """Rank eligible tool output and return the original bytes on failure."""
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            return body
        result = mutate_ranked_tool_outputs(
            payload,
            raw_store=raw_store.save,
            ranker=ranker.rank,
            allowed_call_ids=allowed_call_ids,
            user_goal=user_goal,
        )
        return json.dumps(result.payload).encode("utf-8") if result.modified else body
    except Exception:
        return body


def _http_headers(request: Request, *, extra: dict[str, str]) -> dict[str, str]:
    headers = {key: value for key, value in request.headers.items() if key.lower() not in _HOP_BY_HOP}
    headers["accept-encoding"] = "identity"
    headers.update(extra)
    return headers


def create_app(
    *,
    upstream_base_url: str | None = None,
    raw_store: ProxyRawOutputStore | None = None,
    ranker: ProxyRankToolHitsAdapter | None = None,
) -> FastAPI:
    upstream = _normalize_base_url(
        upstream_base_url or os.environ.get("AMO_OPENAI_UPSTREAM", _DEFAULT_UPSTREAM)
    )
    mutation_requested = os.environ.get("AMO_PROXY_MUTATE", "").strip() == "1"
    repo_id = os.environ.get("AMO_PROXY_REPO_ID", "").strip()

    proxy_raw_store = raw_store
    proxy_ranker = ranker
    if mutation_requested and proxy_raw_store is None:
        proxy_raw_store = ProxyRawOutputStore()
    if mutation_requested and proxy_ranker is None:
        from .ranker import make_ranker_from_env

        proxy_ranker = make_ranker_from_env()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        global _http_client
        _http_client = httpx.AsyncClient(timeout=120.0)
        try:
            yield
        finally:
            await _http_client.aclose()
            _http_client = None

    app = FastAPI(title="AMO Proxy", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict:
        return {
            "status": "ok",
            "proxy": "amo",
            "upstream": upstream,
            "websocket_supported": True,
            "mutation_requested": mutation_requested,
            "mutation_supported": True,
            "mutation_mode": "rank_tool_hits",
            "repo_id_configured": bool(repo_id),
        }

    @app.websocket("/v1/responses")
    async def websocket_responses(client: WebSocket) -> None:
        def mutate(body: bytes, call_ids: frozenset[str], user_goal: str) -> bytes:
            if not mutation_requested or proxy_raw_store is None or proxy_ranker is None:
                return body
            return _try_mutate(
                body,
                proxy_raw_store,
                proxy_ranker,
                allowed_call_ids=call_ids,
                user_goal=user_goal,
            )

        await relay_responses_websocket(
            client,
            default_upstream=upstream,
            mutate=mutate,
        )

    async def proxy_responses(request: Request) -> Response:
        body = await request.body()
        resolved = resolve_upstream(dict(request.headers), upstream)
        outbound = body
        if mutation_requested and proxy_raw_store is not None and proxy_ranker is not None:
            outbound = _try_mutate(body, proxy_raw_store, proxy_ranker)

        assert _http_client is not None, "httpx client not initialized"
        upstream_request = _http_client.build_request(
            "POST",
            resolved.responses_url,
            content=outbound,
            headers=_http_headers(request, extra=resolved.extra_headers),
        )
        upstream_response = await _http_client.send(upstream_request, stream=True)
        response_headers = {
            key: value
            for key, value in upstream_response.headers.items()
            if key.lower() not in _HOP_BY_HOP | {"content-encoding"}
        }
        return StreamingResponse(
            upstream_response.aiter_raw(),
            status_code=upstream_response.status_code,
            headers=response_headers,
            background=BackgroundTask(upstream_response.aclose),
        )

    @app.get("/v1/models")
    async def list_models(request: Request) -> Response:
        resolved = resolve_upstream(dict(request.headers), upstream)
        assert _http_client is not None, "httpx client not initialized"
        if resolved.is_subscription:
            client_version = request.query_params.get("client_version", "")
            response = await _http_client.get(
                "https://chatgpt.com/backend-api/codex/models",
                params={"client_version": client_version} if client_version else None,
                headers=_http_headers(request, extra=resolved.extra_headers),
            )
            if response.is_success:
                payload = response.json()
                models = payload.get("models") if isinstance(payload, dict) else None
                if isinstance(models, list):
                    return JSONResponse(
                        {
                            "object": "list",
                            "data": [
                                {"id": slug, "object": "model", "created": 0, "owned_by": "openai"}
                                for item in models
                                if isinstance(item, dict)
                                for slug in (item.get("slug"),)
                                if isinstance(slug, str) and slug
                            ],
                            "models": models,
                        }
                    )
        else:
            response = await _http_client.get(
                f"{resolved.base_url}/models",
                params=request.query_params,
                headers=_http_headers(request, extra=resolved.extra_headers),
            )
        return Response(
            content=response.content,
            status_code=response.status_code,
            headers={
                key: value
                for key, value in response.headers.items()
                if key.lower() not in _HOP_BY_HOP | {"content-encoding"}
            },
        )

    app.add_api_route("/v1/responses", proxy_responses, methods=["POST"])
    return app


__all__ = ["create_app"]
