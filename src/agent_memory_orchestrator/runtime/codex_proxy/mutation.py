from __future__ import annotations

from agent_memory_orchestrator.domain.semantic_harness.query_modes import RankToolHitsResult


def render_ranked_tool_hits(
    result: RankToolHitsResult,
    *,
    raw_ref: str,
    max_hits: int = 5,
    max_lines_per_hit: int = 2,
) -> str:
    """Render ranked rg results while retaining a lossless raw reference."""

    lines: list[str] = ["AMO_RANKED_TOOL_HITS"]
    if not result.ranked_hits:
        lines.append("No ranked hits were produced.")
    for index, hit in enumerate(result.ranked_hits[:max_hits], start=1):
        reasons = ", ".join(hit.reason_codes[:4])
        symbols = ", ".join(hit.symbol_node_ids[:3]) if hit.symbol_node_ids else "none"
        lines.append(f"{index}. {hit.path} score={hit.score:.4f} matches={hit.match_count}")
        lines.append(f"   reasons={reasons or 'none'}")
        lines.append(f"   mapped_symbols={symbols}")
        for line in hit.line_refs[:max_lines_per_hit]:
            lines.append(f"   line {line.line}: {line.text}")

    lines.extend(("", f"RAW_OUTPUT_REF {raw_ref}"))
    return "\n".join(lines)


__all__ = ["render_ranked_tool_hits"]
