from __future__ import annotations

import json

from agent_memory_orchestrator.runtime.codex_proxy.session import ProxySessionState


def test_tracks_rg_shell_call_and_matches_its_output() -> None:
    state = ProxySessionState()
    state.observe_upstream_payload(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "name": "shell_command",
                "call_id": "call_rg",
                "arguments": json.dumps({"command": 'rg -n "target" src'}),
            },
        }
    )

    call_ids = state.rg_output_call_ids(
        {"type": "response.create", "input": [{"type": "function_call_output", "call_id": "call_rg", "output": "src/a.py:1:x"}]}
    )

    assert call_ids == frozenset({"call_rg"})


def test_does_not_match_non_rg_shell_output() -> None:
    state = ProxySessionState()
    state.observe_upstream_payload(
        {
            "item": {
                "type": "function_call",
                "name": "shell_command",
                "call_id": "call_test",
                "arguments": json.dumps({"command": "pytest -q"}),
            }
        }
    )

    assert state.rg_output_call_ids(
        {"input": [{"type": "function_call_output", "call_id": "call_test", "output": "src/a.py:1:error"}]}
    ) == frozenset()


def test_tracks_rg_inside_exec_custom_tool() -> None:
    state = ProxySessionState()
    state.observe_upstream_payload(
        {
            "item": {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "call_exec",
                "input": "await tools.shell_command({command: 'rg -n target src'})",
            }
        }
    )

    assert state.rg_output_call_ids(
        {"input": [{"type": "custom_tool_call_output", "call_id": "call_exec", "output": "src/a.py:1:x"}]}
    ) == frozenset({"call_exec"})


def test_keeps_latest_user_goal_for_later_tool_output() -> None:
    state = ProxySessionState()
    state.observe_client_payload(
        {
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Find the install path implementation"}],
                }
            ]
        }
    )

    assert state.user_goal == "Find the install path implementation"
