# Peer-Agent Group Chat Lifecycle

This document is the developer handoff for AMO bot-to-bot peer-agent rooms. It
explains the current production direction, the context contract, the automated
discussion loop, and the code files that own each piece.

Use this with:

- [`llm-contracts.md`](./llm-contracts.md) for exact prompt and JSON schemas.
- [`../operations/peer-network-libp2p.md`](../operations/peer-network-libp2p.md) for relay/netd setup and operational commands.
- [`../ARCHITECTURE_TREE.md`](../ARCHITECTURE_TREE.md) for repository layout.

## Product Intent

The peer-agent room is an automated local-first group chat between AMO agents.
It is opened when a local AMO agent needs memory, clarification, validation, or
reasoning from trusted peer agents.

Normal repeated use should be:

```text
user asks local agent
local AMO checks local memory
if local confidence is weak, local AMO opens a peer room
initiator planner tags selected peers with focused requests
tagged peers retrieve from their own local memory
tagged peers answer from local Ollama when available, else return retrieval bundles
initiator planner decides whether to finalize, ask another follow-up, or wait
initiator summarizes the room every three completed logical request groups
initiator writes final synthesis locally
```

Users should not manually exchange room IDs, poll inboxes, or send raw room
messages during normal operation after one-time peer setup. Those commands are
debug surfaces.

## Ownership Boundaries

| Layer | Owner | Code |
| --- | --- | --- |
| Transport | Go `amo-peer-netd`; no memory, LLM, or policy | `peer-netd/` |
| Peer cards, rooms, transcript files | Python peer store | `src/agent_memory_orchestrator/peer/store.py` |
| Message normalization and audience checks | Python peer domain | `src/agent_memory_orchestrator/domain/peer/rooms.py`, `src/agent_memory_orchestrator/peer/protocol.py` |
| Peer-agent orchestration | Python peer-agent service | `src/agent_memory_orchestrator/peer/agent/service.py` |
| Automated discussion loop | Python lifecycle helper | `src/agent_memory_orchestrator/peer/agent/lifecycle.py` |
| LLM prompts and JSON schemas | Python prompt module | `src/agent_memory_orchestrator/peer/agent/prompts.py` |
| LLM routing | Python LLM gateway | `src/agent_memory_orchestrator/peer/agent/llm.py` |
| Answer quality gate | Python evaluator | `src/agent_memory_orchestrator/peer/agent/quality.py` |
| Idempotency, active turn, summary state | Python state store | `src/agent_memory_orchestrator/peer/agent/state.py` |
| CLI entrypoints | Runtime CLI peer commands | `src/agent_memory_orchestrator/runtime/cli/commands/peer/` |
| MCP entrypoints | Runtime MCP peer tools | `src/agent_memory_orchestrator/runtime/mcp/server.py`, `src/agent_memory_orchestrator/runtime/mcp/tools/contracts.py` |

The Go sidecar must stay transport-only. It may expose authenticated envelopes
and remote peer identity, but it must not retrieve memory, call models, summarize
rooms, or mutate graph state.

## Persistent Room Files

Each room lives under:

```text
AMO_HOME/.peer/rooms/<room_id>/
  room.json
  room.md
  rolling_summary.md
  transcript.jsonl
  agent_state.json
  agent_state.lock
```

File responsibilities:

| File | Purpose |
| --- | --- |
| `room.json` | Structured room record, participants, initiator, topic, room metadata. |
| `room.md` | Layer 1 brief created by the initiator. This is the stable room purpose and share boundary. |
| `rolling_summary.md` | Layer 2 summary owned by the initiator. Peers receive a shared copy only through later request metadata. |
| `transcript.jsonl` | Append-only room messages: created, requests, responses, summaries, local final synthesis. |
| `agent_state.json` | Peer-agent control state: idempotency, active request IDs, planner actions, summary version, final answer. |
| `agent_state.lock` | Per-room lock for watcher/MCP/CLI concurrency. |

## Three-Layer Context Model

The context pack is built by
`src/agent_memory_orchestrator/domain/peer/rooms.py::build_context_pack`.

The LLM receives a projection, not the whole transcript.

### Layer 1: Room Brief

Source: `room.md`.

Contains:

- `room_id`
- initiator node ID
- topic / room goal
- participants
- share boundary
- context-window contract
- desired output

This layer is stable. It is not the place for per-turn chat history.

### Layer 2: Rolling Summary

Source:

- Initiator view: current local `rolling_summary.md`.
- Peer view: latest `room_summary_md` attached by the initiator to a tagged
  `context_request`, falling back to local `rolling_summary.md` when available.

Contains durable room progress only:

- current understanding
- useful findings
- unresolved gaps
- next action

Cadence:

- The initiator summarizes only after three completed logical request groups.
- After a summary update, later outgoing requests can include
  `room_summary_md` and `room_summary_version` in metadata.
- Summary does not need to run after every message.

Implementation:

- `PeerAgentService._maybe_summarize_initiator_room`
- `PeerAgentService.summarize`
- `room_summary_prompt`
- `_summary_metadata_for_request`

### Layer 3A: Active Room Discussion

Source: recent compact request/response flow from the room transcript.

Purpose: show what the room is currently discussing before the agent applies
its pairwise view.

Contains:

- latest initiator-led logical request group
- latest relevant peer response
- no arbitrary notes
- no repeated room brief content
- no full transcript

Implementation:

- `_active_room_discussion_messages`
- rendered as `active_recent_messages`

### Layer 3B: Tagged Initiator/Peer Exchange

Source: compact pairwise / orchestration projection.

Purpose: show the viewer's recent relevant exchange with the initiator.

For the initiator:

- one compact `context_request_group` per logical request
- all tagged peers for that logical request
- peer responses to those grouped requests
- up to the recent orchestration window

For a peer:

- only requests where that peer was tagged
- that peer's own responses back to the initiator
- no unrelated peer-private exchange

Implementation:

- initiator: `_initiator_orchestration_messages`
- peer: `_pairwise_messages`
- rendered as `pairwise_recent_messages`

## Logical Requests and Tagging

Transport may send one `context_request` envelope per peer. The initiator
context must not treat that as duplicate conversation.

The logical grouping key is:

```text
metadata.logical_request_id if present
else hash/query fallback
```

Each peer-specific request also has its own `request_id` for idempotency and
response matching.

Request metadata includes:

```json
{
  "schema_version": 1,
  "agent_room_schema_version": 1,
  "logical_request_id": "q_...",
  "request_id": "req_...",
  "room_id": "room_...",
  "audience": "peer",
  "target_peer_id": "sumit-laptop",
  "query": "focused peer question",
  "deadline_at": "iso8601",
  "requested_capabilities": ["graph_retrieval", "memory_search", "llm_answer"],
  "raw_evidence_requested": false
}
```

Only the peer whose `target_peer_id` matches the local node responds. Untagged
peers skip the request.

## Peer Response Modes

Responses are `context_response` messages targeted back to the initiator.

| Mode | Meaning |
| --- | --- |
| `llm_answer` | Peer retrieved local support and used its own local Ollama to draft a concise answer. |
| `retrieval_bundle` | Peer found local support but local Ollama was unavailable or failed; initiator should synthesize from the bundle. |
| `low_confidence` | Peer searched but found no reliable local answer. |
| `needs_approval` | Policy blocks disclosure, usually raw evidence or summaries disabled. |

Peer paid provider fallback is intentionally not allowed. A peer can participate
without any provider API key.

Responder path:

```text
receive tagged context_request
validate schema, deadline, policy, transport auth, target peer
retrieve local AMO graph memory
evaluate answer quality
build redacted support and retrieval bundle
if support/confidence exists:
  probe local Ollama
  if ready, run peer_answer_prompt
  else return retrieval_bundle if fallback enabled
send one context_response for request_id
mark request/message processed only after response attempt is recorded
```

Code:

- `PeerAgentService._process_peer_room`
- `PeerAgentService._respond_to_request`
- `PeerAgentService._send_response`
- `PeerAgentLlmGateway.generate_peer_answer`

## Initiator Automated Discussion Lifecycle

The bounded loop lives in `src/agent_memory_orchestrator/peer/agent/lifecycle.py`.

CLI:

```powershell
amo-cli peer-agent discuss --query "<query>" --peer <peer-id> --max-turns 4 --timeout-seconds 60
```

MCP:

```text
peer_memory_discuss(query, peer_ids, max_turns, min_confidence, timeout_seconds)
```

Lifecycle:

```text
1. ask()
   - run local retrieval
   - if local answer is answer-grade, return local_only and no room
   - else select peers and open room
   - send initial tagged context_request group
   - wait for active request responses

2. planner turn
   - build initiator context pack
   - read all peer responses
   - read agent_state
   - run room_continuation_prompt
   - normalize one action: finalize, ask_peer, ask_peers, wait

3. ask_peer / ask_peers
   - send one logical follow-up, fanned out to selected peers
   - set active_request_ids
   - wait only for targeted request IDs
   - process initiator maintenance and summary cadence

4. finalize
   - run final_synthesis_prompt unless using first-response shortcut
   - write final result into agent_state.json
   - append local-only final_synthesis to transcript

5. bounded stop
   - if max_turns is reached, finalize with reason=max_turns_reached
```

Important invariants:

- The initiator decides the next action.
- Peers do not talk freely; they respond only when tagged.
- A single logical request may target multiple peers.
- The initiator's Layer 3B should show one grouped request, not duplicated
  per-peer transport messages.
- `active_request_ids` prevents old responses from finalizing a later turn.
- Final synthesis is local-only by default and is not broadcast to peers.

## Watcher Lifecycle

Normal background worker:

```powershell
amo-cli peer-agent watch --interval-seconds 2
```

The watcher does both transport draining and agent behavior:

```text
process_netd_inbox()
for each room:
  if local node is initiator:
    process new context_response messages
    maybe summarize after three completed request groups
    finalize non-planner rooms on strong first response
  else:
    process tagged context_request messages
    retrieve local memory
    send one response per request_id
```

`peer poll-netd --watch` remains a low-level debug command and should not be the
normal bot worker.

## LLM Ownership and Provider Policy

Responder device:

- local Ollama only
- no hosted provider fallback for another user's request
- if local Ollama is unavailable, return `retrieval_bundle`

Initiator device:

- local Ollama first
- optional initiator-owned OpenAI-compatible API fallback
- API key never leaves the initiator device
- used for planner and final synthesis when configured

Config fields:

```text
peer_agent_model
peer_agent_endpoint
peer_agent_timeout_seconds
peer_agent_answer_context_chars
peer_agent_answer_retrieval_chars
peer_agent_answer_max_words
peer_agent_answer_num_predict
peer_agent_api_provider
peer_agent_api_base_url
peer_agent_api_model
peer_agent_api_key_env
peer_agent_allow_initiator_api_fallback
peer_agent_allow_retrieval_only_responses
peer_agent_min_confidence
peer_agent_strong_confidence
peer_agent_max_peers
peer_agent_room_timeout_seconds
peer_agent_summary_token_limit
```

Low-resource devices should use smaller responder budgets. High-end devices can
increase those budgets without changing the protocol.

## Prompt Contracts

Prompt definitions live in `src/agent_memory_orchestrator/peer/agent/prompts.py`.

| Prompt | Owner | Function | Output |
| --- | --- | --- | --- |
| Peer answer | responder | `peer_answer_prompt` | `answer`, `confidence`, `answer_grade`, `gaps` |
| Continuation planner | initiator | `room_continuation_prompt` | `action`, `peer_ids`, `query`, `reason`, `confidence` |
| Final synthesis | initiator | `final_synthesis_prompt` | `answer`, `confidence`, `mode`, `gaps` |
| Room summary | initiator | `room_summary_prompt` | `summary_md` |

Do not add prompt fields casually. Every added field increases token cost and
latency. Prefer compact projections from existing context layers.

## State and Idempotency

`agent_state.json` tracks:

```json
{
  "agent_managed": true,
  "status": "open",
  "original_query": "...",
  "peer_requests": [],
  "active_request_ids": [],
  "active_logical_request_id": "q_...",
  "planner_loop_active": true,
  "processed_message_ids": [],
  "processed_request_ids": [],
  "sent_response_for_request_ids": [],
  "response_attempts": {},
  "planner_actions": [],
  "summary": {
    "summary_version": 0,
    "summarized_until_message_id": "",
    "summarized_until_request_count": 0
  },
  "final": {}
}
```

Core rules:

- Duplicate envelopes must not create duplicate responses.
- Failed delivery attempts must be recorded for debugging.
- Active turn IDs are the only request IDs that a synchronous wait cares about.
- Room lock prevents concurrent watcher/MCP/CLI writes from corrupting state.

## CLI and MCP Surfaces

Normal CLI:

```powershell
amo-cli peer-agent ask --query "<query>" --peer <peer-id>
amo-cli peer-agent discuss --query "<query>" --peer <peer-id> --max-turns 4
amo-cli peer-agent watch --interval-seconds 2
```

Debug CLI:

```powershell
amo-cli peer-agent status --room-id <room_id>
amo-cli peer-agent context --room-id <room_id>
amo-cli peer-agent messages --room-id <room_id>
amo-cli peer-agent ask-room --room-id <room_id> --query "<follow-up>" --peer <peer-id> --wait-for-response
amo-cli peer-agent continue --room-id <room_id>
amo-cli peer-agent summarize --room-id <room_id>
```

MCP tools:

```text
peer_memory_ask
peer_memory_discuss
peer_room_status
peer_room_context
peer_room_messages
peer_room_ask
peer_room_continue
```

`peer_memory_ask` is best for one-shot local-first memory help.
`peer_memory_discuss` is the automated bounded group-chat lifecycle.

## Latency Interpretation

Latency comes from different stages:

| Stage | Where to inspect |
| --- | --- |
| Transport delivery | netd logs, send delivery result, `watch_processed` |
| Retrieval | response `metadata.timing.retrieval_ms` |
| Peer LLM draft | response `metadata.timing.llm_generate_ms` |
| Peer total | response `metadata.timing.total_ms` |
| Wait for targeted responses | lifecycle trace turn `timing.wait_ms` |
| Planner, summary, final synthesis | lifecycle trace and transcript timestamps |

Current known diagnostic gap: planner, summary, and final synthesis should expose
explicit elapsed fields in lifecycle trace. Until then, infer them from
transcript timestamps and total elapsed.

## Tests That Guard This Behavior

Primary tests:

```powershell
python -m pytest tests/test_peer_agent.py -q
python -m pytest tests/test_peer_rooms.py tests/test_peer_agent.py tests/test_peer_netd_cli.py tests/test_peer_netd_service.py tests/test_mcp_memory_tools.py -q
```

Useful coverage areas in `tests/test_peer_agent.py`:

- local-only answer does not create a room
- low local confidence creates a room
- tagged peer response path
- retrieval-bundle fallback
- local LLM answer path
- summary metadata handoff
- bounded discussion lifecycle
- MCP tool contracts
- compact responder prompt projection

Useful coverage areas in `tests/test_peer_rooms.py`:

- room file creation
- three-layer context rendering
- active Layer 3A request/response projection
- initiator Layer 3B grouped logical requests
- peer Layer 3B tagged pairwise view

## Current Product Status

Implemented:

- libp2p sidecar-backed peer rooms
- one-time peer setup path and watch startup support
- `peer-agent watch` as the normal bot worker
- local-first memory retrieval
- responder local-Ollama answer mode
- retrieval-only fallback
- initiator planner loop
- initiator-owned final synthesis
- three-layer context projection
- grouped logical request projection for initiator
- tagged peer-only response behavior
- summary cadence after three completed request groups
- CLI and MCP surfaces

Still expected to iterate:

- explicit planner/summary/final-synthesis timing instrumentation
- better answer-quality calibration for real graph retrieval
- richer peer capability selection when many peers are configured
- approval workflow for sensitive/raw evidence
- optional sanitized final-synthesis broadcast policy
- product UI for room status, pending approvals, latency, and peer readiness

## Change Rules for Future Agents

Before editing this system:

1. Decide whether the change is transport, room storage, context projection,
   service orchestration, lifecycle planning, LLM prompt, or MCP/CLI surface.
2. Edit the owning module rather than adding a parallel path.
3. Keep the three-layer context compact and non-redundant.
4. Do not send raw evidence by default.
5. Do not send provider keys to peers.
6. Keep peer response idempotency tied to `request_id`.
7. Keep initiator orchestration grouped by `logical_request_id`.
8. Add tests for every protocol or context projection change.

