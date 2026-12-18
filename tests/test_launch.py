"""Tests for the child toolset sandbox (F3: delegation must never be granted).

The plugin's exclusion list mixes tool names and toolset names. Before the fix
it contained tool names only, so a config that listed the ``delegation``
toolset passed validation and was handed to the child unchanged — contradicting
the catalog's "no delegation" claim.
"""

from lean.config import LeanConfig
from lean.launch import (
    _EXCLUDED_TOOLSETS,
    _exclude_excluded,
    build_launch_request,
)


def test_delegation_toolset_excluded_from_explicit_override():
    """An explicit toolsets override that includes delegation is narrowed."""
    cfg = LeanConfig(model="cheap/model", toolsets=["web", "search", "file"])

    req = build_launch_request(
        cfg, "task", "context", "parent-1",
        toolsets=["delegation", "skills", "web"],
    )

    assert req["allowed_toolsets"] == ("web",)
    assert "delegation" not in req["allowed_toolsets"]
    assert "skills" not in req["allowed_toolsets"]


def test_delegation_toolset_excluded_from_config_default():
    """The same holds when the toolset comes from the config, not the call."""
    cfg = LeanConfig(
        model="cheap/model",
        toolsets=["web", "delegation", "file"],
    )

    req = build_launch_request(cfg, "task", "context", "parent-1")

    assert req["allowed_toolsets"] == ("web", "file")
    assert "delegation" not in req["allowed_toolsets"]


def test_default_config_never_contains_exclusions():
    """The stock config is already inside the sandbox."""
    cfg = LeanConfig()

    assert not (set(cfg.toolsets) & _EXCLUDED_TOOLSETS)
    req = build_launch_request(cfg, "task", "context", "parent-1")
    assert req["allowed_toolsets"] == ("web", "search", "file")


def test_exclude_excluded_drops_every_blocked_entry_and_keeps_order():
    """Filtering is total and order-preserving; it logs what it drops."""
    kept = _exclude_excluded(["file", "delegation", "web", "memory", "search"])

    assert kept == ["file", "web", "search"]