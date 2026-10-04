"""Per-connection state for correlating Codex shell calls with tool output."""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any


_RG_COMMAND = re.compile(r"(?<![\w.-])rg(?:\.exe)?(?=\s|$)", re.IGNORECASE)
_MAX_TRACKED_CALLS = 256


@dataclass(slots=True)
class ProxySessionState:
    """Tracks the user goal and rg call IDs for one Codex connection."""

    user_goal: str = ""
    _rg_calls: OrderedDict[str, None] = field(default_factory=OrderedDict)

    def observe_client_payload(self, payload: dict[str, Any]) -> None:
        goal = _latest_user_text(payload)
        if goal:
            self.user_goal = goal

    def observe_upstream_payload(self, payload: dict[str, Any]) -> None:
        for item in _upstream_output_items(payload):
            call_id = str(item.get("call_id") or "").strip()
            if call_id and _item_runs_rg(item):
                self._rg_calls[call_id] = None
                self._rg_calls.move_to_end(call_id)
        while len(self._rg_calls) > _MAX_TRACKED_CALLS:
            self._rg_calls.popitem(last=False)

    def rg_output_call_ids(self, payload: dict[str, Any]) -> frozenset[str]:
        call_ids = {
            str(item.get("call_id") or "").strip()
            for item in _client_input_items(payload)
            if isinstance(item, dict)
        }
        return frozenset(call_id for call_id in call_ids if call_id in self._rg_calls)


def _item_runs_rg(item: dict[str, Any]) -> bool:
    item_type = str(item.get("type") or "")
    name = str(item.get("name") or "")
    if item_type == "function_call" and name == "shell_command":
        try:
            arguments = json.loads(str(item.get("arguments") or "{}"))
        except json.JSONDecodeError:
            return False
        command = str(arguments.get("command") or "") if isinstance(arguments, dict) else ""
        return bool(_RG_COMMAND.search(command))
    if item_type == "custom_tool_call" and name == "exec":
        tool_input = str(item.get("input") or "")
        return "shell_command" in tool_input and bool(_RG_COMMAND.search(tool_input))
    return False


def _upstream_output_items(payload: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    items: list[dict[str, Any]] = []
    item = payload.get("item")
    if isinstance(item, dict):
        items.append(item)
    response = payload.get("response")
    output = response.get("output") if isinstance(response, dict) else None
    if isinstance(output, list):
        items.extend(value for value in output if isinstance(value, dict))
    return tuple(items)


def _client_input_items(payload: dict[str, Any]) -> list[Any]:
    items = payload.get("input")
    if isinstance(items, list):
        return items
    response = payload.get("response")
    if isinstance(response, dict) and isinstance(response.get("input"), list):
        return response["input"]
    return []


def _latest_user_text(payload: dict[str, Any]) -> str:
    for item in reversed(_client_input_items(payload)):
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = [
                str(part.get("text") or "").strip()
                for part in content
                if isinstance(part, dict) and part.get("type") in {"input_text", "text"}
            ]
            return "\n".join(part for part in parts if part)
    return ""


__all__ = ["ProxySessionState"]
