"""Staged canary tests for the AMO proxy.

These tests prove each canary condition without a live Codex process or
real OpenAI key. Each test is a self-contained proof with explicit
evidence collection matching the canary spec.

Canary 1 — Real /v1/responses interception:
  proxy receives real /v1/responses traffic
  Codex still works (upstream gets unmodified body when ranker has no hits)
  rg output is mutated / ranked before model sees it
  raw output recoverable from RAW_OUTPUT_REF

Canary 2 — WebSocket forwarding is covered by the protocol relay tests.

Canary 3 — Live arbitrary shell outputs:
  rg-like outputs get ranked
  non-rg outputs pass unchanged
  bad/huge/unparseable outputs fail open

Canary 4 — Ranked replacement:
  the model receives ranked hits and a RAW_OUTPUT_REF, not the full raw output
"""

from __future__ import annotations

import json
import re
import textwrap

import pytest

pytest.importorskip("fastapi", reason="pip install agent-memory-orchestrator[proxy]")
pytest.importorskip("httpx", reason="pip install agent-memory-orchestrator[proxy]")

import httpx
from httpx import ASGITransport, AsyncClient, Request, Response

import agent_memory_orchestrator.runtime.codex_proxy.server as _srv
from agent_memory_orchestrator.domain.semantic_harness.query_modes import RankToolHitsResult
from agent_memory_orchestrator.domain.semantic_harness.query_modes.rank_tool_hits import (
    RankedToolHit,
    RankedToolLine,
)
from agent_memory_orchestrator.runtime.codex_proxy.ranker import ProxyRankToolHitsAdapter
from agent_memory_orchestrator.runtime.codex_proxy.raw_store import ProxyRawOutputStore
from agent_memory_orchestrator.runtime.codex_proxy.server import create_app

UPSTREAM = "https://api.openai.com/v1"

# Realistic rg outputs used across tests
RG_INSTALL_ANTELLIGENT = textwrap.dedent("""\
    src/agent_memory_orchestrator/install/antelligent.py:12:def install_antelligent(home: Path) -> None:
    src/agent_memory_orchestrator/install/antelligent.py:45:    _write_antelligent_config(home, port)
    tests/test_antelligent_lifecycle.py:8:def test_install_antelligent_creates_dir(tmp_path):
""")

RG_AMO_HOME = textwrap.dedent("""\
    src/agent_memory_orchestrator/core/config.py:18:    home: Path = Field(default_factory=_default_amo_home)
    src/agent_memory_orchestrator/runtime/codex_proxy/raw_store.py:15:    amo_home = Path(os.environ.get("AMO_HOME", str(Path.home() / ".agent-memory-orchestrator")))
""")

RG_SEMANTIC_HARNESS = textwrap.dedent("""\
    src/agent_memory_orchestrator/application/services/semantic_harness.py:1:class SemanticHarnessRuntimeService:
    src/agent_memory_orchestrator/runtime/codex_proxy/ranker.py:30:from agent_memory_orchestrator.domain.semantic_harness.query_modes import answer_rank_tool_hits
""")

RG_NOISY = "\n".join(f"src/file_{i}.py:{i}:match_line" for i in range(500))

PYTEST_OUTPUT = textwrap.dedent("""\
    ============================= test session starts ==============================
    collected 42 items
    .......................................                                   [100%]
    42 passed in 3.21s
""")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

class _CapturingTransport(httpx.AsyncBaseTransport):
    def __init__(self, status: int = 200, body: bytes = b"{}") -> None:
        self.last_request: Request | None = None
        self._status = status
        self._body = body

    async def handle_async_request(self, request: Request) -> Response:
        self.last_request = request
        return Response(
            self._status,
            headers={"content-type": "application/json"},
            stream=httpx.ByteStream(self._body),
        )


def _make_hit(path: str = "src/foo.py") -> RankToolHitsResult:
    return RankToolHitsResult(
        status="ready",
        ranked_hits=(
            RankedToolHit(
                path=path,
                file_node_id="node_1",
                score=0.9,
                match_count=2,
                line_refs=(RankedToolLine(file_path=path, line=12, text="def install_antelligent("),),
                symbol_node_ids=(),
                semantic_similarity=0.8,
                semantic_doc_ids=(),
                reason_codes=("rg_match_strength:0.90",),
            ),
        ),
        query_text="",
        raw_ref="sha256:" + "b" * 64,
        embedding_backend="hash_token_char_cosine_v1",
        warnings=(),
    )


def _shell_payload(output: str, call_id: str = "call_1") -> dict:
    return {
        "model": "gpt-test",
        "input": [{"type": "local_shell_call_output", "call_id": call_id, "output": output}],
    }


def _wire_app(transport, raw_store, ranker, monkeypatch):
    monkeypatch.setenv("AMO_PROXY_MUTATE", "1")
    app = create_app(upstream_base_url=UPSTREAM, raw_store=raw_store, ranker=ranker)
    monkeypatch.setattr(_srv, "_http_client", httpx.AsyncClient(transport=transport))
    return app


@pytest.fixture
def transport():
    return _CapturingTransport()


@pytest.fixture
def raw_store(tmp_path):
    return ProxyRawOutputStore(root=tmp_path / "raw")


@pytest.fixture
def good_ranker():
    return ProxyRankToolHitsAdapter(rank_fn=lambda c: _make_hit(path="src/agent_memory_orchestrator/install/antelligent.py"))


# ===========================================================================
# CANARY 1 — Real /v1/responses interception
# ===========================================================================

@pytest.mark.anyio
async def test_canary1_proxy_receives_v1_responses_traffic(transport, raw_store, good_ranker, monkeypatch):
    """Evidence: proxy access log — proxy received a POST /v1/responses."""
    app = _wire_app(transport, raw_store, good_ranker, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.post(
            "/v1/responses",
            content=json.dumps(_shell_payload(RG_INSTALL_ANTELLIGENT)).encode(),
            headers={"content-type": "application/json"},
        )
    # Proxy forwarded upstream (status came back)
    assert resp.status_code == 200
    # Upstream DID receive a request
    assert transport.last_request is not None
    assert str(transport.last_request.url).endswith("/v1/responses")


@pytest.mark.anyio
async def test_canary1_codex_still_works_when_ranker_has_no_hits(transport, raw_store, monkeypatch):
    """Evidence: upstream request snapshot — body is identical to original when no hits."""
    no_hit_ranker = ProxyRankToolHitsAdapter(rank_fn=lambda c: None)
    app = _wire_app(transport, raw_store, no_hit_ranker, monkeypatch)
    payload = _shell_payload(RG_INSTALL_ANTELLIGENT)
    body = json.dumps(payload).encode()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.post("/v1/responses", content=body, headers={"content-type": "application/json"})
    assert transport.last_request.content == body


@pytest.mark.anyio
async def test_canary1_rg_output_mutated_before_model_sees_it(transport, raw_store, good_ranker, monkeypatch):
    """Evidence: upstream request snapshot contains AMO_RANKED_TOOL_HITS."""
    app = _wire_app(transport, raw_store, good_ranker, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.post(
            "/v1/responses",
            content=json.dumps(_shell_payload(RG_INSTALL_ANTELLIGENT)).encode(),
            headers={"content-type": "application/json"},
        )
    sent = json.loads(transport.last_request.content)
    output = sent["input"][0]["output"]
    assert "AMO_RANKED_TOOL_HITS" in output, "ranked block must be present in upstream body"
    # Top-ranked file should be the best match
    assert "src/agent_memory_orchestrator/install/antelligent.py" in output


@pytest.mark.anyio
async def test_canary1_raw_output_recoverable_from_raw_output_ref(transport, raw_store, good_ranker, monkeypatch, tmp_path):
    """Evidence: raw store file exists and contains original output."""
    app = _wire_app(transport, raw_store, good_ranker, monkeypatch)
    rg_output = RG_INSTALL_ANTELLIGENT
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.post(
            "/v1/responses",
            content=json.dumps(_shell_payload(rg_output)).encode(),
            headers={"content-type": "application/json"},
        )
    sent = json.loads(transport.last_request.content)
    output_block = sent["input"][0]["output"]

    # Extract RAW_OUTPUT_REF from the mutated output
    match = re.search(r"RAW_OUTPUT_REF (sha256:[0-9a-f]+)", output_block)
    assert match, "RAW_OUTPUT_REF must be present in mutated output"
    raw_ref = match.group(1)

    # Raw store file must exist and contain the original output
    assert raw_store.exists(raw_ref), "raw store must have written the file"
    hex_part = raw_ref[len("sha256:"):]
    stored = (raw_store._root / f"{hex_part}.txt").read_text(encoding="utf-8")
    assert stored == rg_output


# ===========================================================================
# CANARY 3 — Live arbitrary shell outputs (matrix)
# ===========================================================================

@pytest.mark.anyio
@pytest.mark.parametrize("rg_output,label", [
    (RG_INSTALL_ANTELLIGENT, "rg_install_antelligent"),
    (RG_AMO_HOME, "rg_amo_home"),
    (RG_SEMANTIC_HARNESS, "rg_semantic_harness"),
    (RG_NOISY, "rg_noisy_500_matches"),
])
async def test_canary3_rg_outputs_get_ranked(rg_output, label, transport, raw_store, good_ranker, monkeypatch):
    """Evidence: ranker result JSON — rg-style outputs produce AMO_RANKED_TOOL_HITS."""
    app = _wire_app(transport, raw_store, good_ranker, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.post(
            "/v1/responses",
            content=json.dumps(_shell_payload(rg_output)).encode(),
            headers={"content-type": "application/json"},
        )
    sent = json.loads(transport.last_request.content)
    output = sent["input"][0]["output"]
    assert "AMO_RANKED_TOOL_HITS" in output, f"{label}: ranked block missing"
    assert "RAW_OUTPUT_REF" in output, f"{label}: RAW_OUTPUT_REF missing"


@pytest.mark.anyio
async def test_canary3_non_rg_output_passes_unchanged(transport, raw_store, good_ranker, monkeypatch):
    """Evidence: non-rg commands (pytest -q) pass through unchanged."""
    app = _wire_app(transport, raw_store, good_ranker, monkeypatch)
    payload = _shell_payload(PYTEST_OUTPUT)
    body = json.dumps(payload).encode()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.post("/v1/responses", content=body, headers={"content-type": "application/json"})
    assert transport.last_request.content == body


@pytest.mark.anyio
async def test_canary3_bad_output_fails_open(transport, raw_store, monkeypatch):
    """Evidence: bad/huge/unparseable outputs fail open — original reaches upstream."""
    boom_ranker = ProxyRankToolHitsAdapter(rank_fn=lambda c: (_ for _ in ()).throw(RuntimeError("boom")))
    app = _wire_app(transport, raw_store, boom_ranker, monkeypatch)
    # This looks like rg output so it would be attempted, but ranker bombs
    rg_output = "src/bad.py:1:match"
    payload = _shell_payload(rg_output)
    body = json.dumps(payload).encode()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.post("/v1/responses", content=body, headers={"content-type": "application/json"})
    assert transport.last_request.content == body


@pytest.mark.anyio
async def test_canary3_huge_output_fails_open_when_ranker_returns_none(transport, raw_store, monkeypatch):
    """Evidence: noisy huge output with no ranker hits passes through unchanged."""
    no_hit_ranker = ProxyRankToolHitsAdapter(rank_fn=lambda c: None)
    app = _wire_app(transport, raw_store, no_hit_ranker, monkeypatch)
    huge_rg = "\n".join(f"src/x_{i}.py:{i}:line" for i in range(2000))
    payload = _shell_payload(huge_rg)
    body = json.dumps(payload).encode()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.post("/v1/responses", content=body, headers={"content-type": "application/json"})
    assert transport.last_request.content == body


# ===========================================================================
# CANARY 4 — Ranked replacement
# ===========================================================================

@pytest.mark.anyio
async def test_canary4_mode_replaces_raw_with_ranked_output(transport, raw_store, good_ranker, monkeypatch):
    app = _wire_app(transport, raw_store, good_ranker, monkeypatch)
    rg_output = RG_INSTALL_ANTELLIGENT
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.post(
            "/v1/responses",
            content=json.dumps(_shell_payload(rg_output)).encode(),
            headers={"content-type": "application/json"},
        )
    sent = json.loads(transport.last_request.content)
    output = sent["input"][0]["output"]

    # AMO ranked block is first
    assert output.startswith("AMO_RANKED_TOOL_HITS")

    # RAW_OUTPUT_REF is present — lossless recovery path
    assert "RAW_OUTPUT_REF sha256:" in output

    assert "RAW_OUTPUT_EXCERPT" not in output
    assert "tests/test_antelligent_lifecycle.py:8:" not in output


@pytest.mark.anyio
async def test_canary4_ranked_top_file_is_present(transport, raw_store, good_ranker, monkeypatch):
    app = _wire_app(transport, raw_store, good_ranker, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        await c.post(
            "/v1/responses",
            content=json.dumps(_shell_payload(RG_INSTALL_ANTELLIGENT)).encode(),
            headers={"content-type": "application/json"},
        )
    sent = json.loads(transport.last_request.content)
    output = sent["input"][0]["output"]
    assert output.startswith("AMO_RANKED_TOOL_HITS")
    assert "src/agent_memory_orchestrator/install/antelligent.py" in output
