"""Request building and validation for subagent launches."""

from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, List, Optional

from .config import LeanConfig, LEAN_CONTEXT

logger = logging.getLogger("lean-mode.launch")

# Tools/toolsets always excluded from cheap runs (no grandchildren, no memory,
# no skills). Mixes tool names and toolset names: the host accepts both
# identifiers in allowed_toolsets, and excluding either blocks the capability.
# "delegation" is the toolset that lets a child spawn further subagents — it
# must be here or a config that lists it would hand the child the delegation
# toolset (the catalog's "no delegation" claim would be unenforced).
_EXCLUDED_TOOLSETS = {
    "delegate_task",
    "memory",
    "clarify",
    "send_message",
    "cronjob",
    "skills",
    "delegation",
}

# Sentinel: pass to build_launch_request(toolsets=INHERIT) to inherit parent's toolsets
INHERIT = object()

# Safe fallback quoted in EmptyAllowlistError: the stock config's sandbox.
SAFE_CHEAP_TOOLSETS = ("web", "search", "file")


class EmptyAllowlistError(ValueError):
    """A cheap request filtered to zero allowed toolsets.

    `allowed_toolsets=None` means "inherit the parent's full toolset", so an
    empty filter must never be mapped to it — that would silently widen the
    sandbox instead of narrowing it.
    """


def build_child_context(cfg: LeanConfig, brief: str = "") -> str:
    """Build the context string for the child subagent.

    Concatenates LEAN_CONTEXT with operator's brief. Truncates brief at max_brief_chars.
    Returns the full context string and whether brief was truncated.
    """
    ctx = LEAN_CONTEXT
    if brief:
        if len(brief) > cfg.max_brief_chars:
            brief = brief[:cfg.max_brief_chars] + "\n\n[Brief truncated at max_brief_chars]"
        ctx += "\n\n## Brief from the main agent\n" + brief
    return ctx


def validate_toolsets_against_parent(cfg_toolsets: List[str], parent_toolsets: List[str]) -> Optional[str]:
    """Validate configured toolsets against parent's toolsets. Returns error or None."""
    unknown = [t for t in cfg_toolsets if t not in parent_toolsets and t not in _EXCLUDED_TOOLSETS]
    if unknown:
        return f"Unknown toolsets in lean config: {', '.join(unknown)}. Valid: {', '.join(sorted(parent_toolsets))}"
    return None


def build_launch_request(
    cfg: LeanConfig,
    task: str,
    context: str,
    parent_session_id: Optional[str],
    model: Optional[str] = None,
    provider: Optional[str] = None,
    toolsets: Optional[List[str]] = None,
    parent_session_cwd: str = "",
) -> Dict[str, Any]:
    """Build a SubagentLaunchRequest-compatible dict.

    Returns dict ready for ctx.subagent_lifecycle.launch().
    Note: timeout_seconds cannot be passed (rejected by API). Use watchdog instead.
    """
    effective_model = model or cfg.model or None  # None = use delegation default
    effective_provider = provider or cfg.provider or None

    # Resolve the requested list. INHERIT is the escalation sentinel (inherit the
    # parent's full toolsets); None falls back to the config's narrowed list.
    if toolsets is INHERIT:
        resolved_tools = None  # inherit parent — allowed_toolsets stays None
    elif toolsets is not None:
        resolved_tools = list(toolsets)
    else:
        resolved_tools = list(cfg.toolsets)

    # Exclude always-blocked tools/toolsets
    if resolved_tools is not None:
        requested = resolved_tools
        resolved_tools = _exclude_excluded(resolved_tools)
        # Invariant: the filtered list must not contain an exclusion. Catches
        # future edits that re-add a blocked identifier without filtering.
        leaked = set(resolved_tools) & _EXCLUDED_TOOLSETS
        assert not leaked, f"internal: excluded toolsets survived filtering: {sorted(leaked)}"
        if not resolved_tools:
            # Fail closed. allowed_toolsets=None would hand the child the
            # parent's full toolset, undoing the sandbox — even though the
            # filter just logged the very entries that were dropped.
            dropped = [t for t in requested if t in _EXCLUDED_TOOLSETS]
            raise EmptyAllowlistError(
                "lean: a cheap run would have zero allowed toolsets "
                f"(requested={requested}; dropped={dropped or 'none'}). "
                "Refusing to inherit the parent's full toolsets: set lean.toolsets "
                f"to a non-empty subset (e.g. {list(SAFE_CHEAP_TOOLSETS)}) "
                "or pass lean.full to opt out of the sandbox."
            )

    correlation_id = f"lean-{uuid.uuid4().hex[:12]}"

    req = {
        "goal": task,
        "context": context,
        "role": "leaf",
        "allowed_toolsets": tuple(resolved_tools) if resolved_tools else None,
        "correlation_id": correlation_id,
        "parent_session_id": parent_session_id,
    }
    if effective_model:
        req["model"] = effective_model
    if effective_provider:
        req["provider"] = effective_provider

    return req


def _exclude_excluded(tools: List[str]) -> List[str]:
    """Filter out always-blocked tools/toolsets from a list.

    Logs what was dropped so an operator who explicitly configured a blocked
    toolset sees why the child sandbox is narrower than requested.
    """
    kept = [t for t in tools if t not in _EXCLUDED_TOOLSETS]
    dropped = [t for t in tools if t in _EXCLUDED_TOOLSETS]
    if dropped:
        logger.warning(
            "lean: dropping excluded tools/toolsets from child list: %s", dropped
        )
    return kept
