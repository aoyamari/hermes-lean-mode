"""Follow-up fixes from review t_465eb69c.

Covers the High (empty filtered allowlist must fail closed, never inherit),
the Medium (missing cheap spend must not fail the budget open; the real
zero-budget guard), and escalation audit fidelity (the escalation child's
own toolset sandbox).
"""

import shutil
import sys
import tempfile
import time
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lean.config import LeanConfig, PriceEntry
from lean.launch import EmptyAllowlistError, INHERIT, build_launch_request

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _load_plugin():
    """Import the plugin as a package so its relative imports resolve."""
    if "plugins" not in sys.modules:
        storage = types.ModuleType("plugins.plugin_storage")
        storage.plugin_data_dir = lambda name: Path(tempfile.mkdtemp()) / name
        pkg = types.ModuleType("plugins")
        pkg.__path__ = []
        pkg.plugin_storage = storage
        sys.modules["plugins"] = pkg
        sys.modules["plugins.plugin_storage"] = storage

    pkg_root = Path(tempfile.mkdtemp(suffix="_lean_mode_pkg"))
    (pkg_root / "lean_mode").mkdir()
    (pkg_root / "lean_mode" / "__init__.py").write_text(
        (_PLUGIN_ROOT / "__init__.py").read_text()
    )
    shutil.copytree(_PLUGIN_ROOT / "lean", pkg_root / "lean_mode" / "lean")
    sys.path.insert(0, str(pkg_root))

    import lean_mode

    return lean_mode


@pytest.fixture(autouse=True)
def _isolate_plugin_modules():
    before = {m for m in sys.modules if m == "lean_mode" or m.startswith("lean_mode.")}
    yield
    for m in list(sys.modules):
        if m == "lean_mode" or m.startswith("lean_mode."):
            if m not in before:
                sys.modules.pop(m, None)
    for p in list(sys.path):
        if "_lean_mode_pkg" in p:
            sys.path.remove(p)


def _cfg(toolsets, budget=0.01, **kw):
    return LeanConfig(
        model="cheap/model",
        parent_model="parent/model",
        toolsets=toolsets,
        budget_usd=budget,
        prices={
            "cheap/model": PriceEntry(input=1.0, output=2.0),
            "parent/model": PriceEntry(input=3.0, output=4.0),
        },
        **kw,
    )


class _Ctx:
    """Minimal plugin context: only what _run_direct_launch touches."""

    def __init__(self):
        self.subagent_lifecycle = MagicMock()
        self.subagent_lifecycle.launch.return_value = MagicMock(subagent_id="child-1")

    def session_id(self):
        return "parent-1"

    def session_surface(self):
        return "cli"


def _noop_escalation(*args, **kwargs):
    return None


def _run_direct(tmp, cfg, ctx, watch, escalate=None):
    """Run one direct launch with a fake watchdog/escalation, return (receipt, audit)."""
    import lean_mode
    import lean_mode.lean.audit as audit_mod
    import lean_mode.lean.escalate as escalate_mod
    import lean_mode.lean.watchdog as watchdog_mod

    if escalate is None:
        escalate = _noop_escalation

    class _FakeWatchdog:
        def __init__(self, *args, **kwargs):
            pass

        def monitor(self):
            return watch

    audit = audit_mod.AuditLog(Path(tmp) / "plugin-data" / "lean-mode")
    with patch.object(watchdog_mod, "Watchdog", _FakeWatchdog), \
         patch.object(escalate_mod, "run_escalation", escalate):
        result = lean_mode._run_direct_launch(
            ctx, cfg, audit, "do a thing", "brief",
            None, None, None, None, None, False, False, None,
        )
    return result, audit


# ── High: empty filtered allowlist must fail closed, never inherit ──────────


@pytest.mark.parametrize("requested", [
    ["delegation"],
    ["delegation", "skills", "memory"],
    [],
    ["delegation", "send_message", "cronjob"],
])
def test_all_excluded_cheap_allowlist_fails_closed(requested):
    """An all-excluded cheap list must raise, not map to allowed_toolsets=None."""
    cfg = LeanConfig(model="cheap/model", toolsets=requested)

    with pytest.raises(EmptyAllowlistError) as exc:
        build_launch_request(cfg, "task", "context", "parent-1")

    msg = str(exc.value)
    assert "zero allowed toolsets" in msg
    assert "web" in msg  # names the safe fallback
    if requested:
        assert "delegation" in msg


def test_mixed_allowlist_still_narrows_to_safe_toolsets():
    """The non-empty path is unchanged: narrowed, not inherited."""
    cfg = LeanConfig(model="cheap/model", toolsets=["delegation", "web", "search"])

    req = build_launch_request(cfg, "task", "context", "parent-1")

    assert req["allowed_toolsets"] == ("web", "search")
    assert "delegation" not in req["allowed_toolsets"]


def test_escalation_inherit_sentinel_still_allowed():
    """INHERIT is the escalation sentinel; it must not trip the cheap guard."""
    cfg = LeanConfig(model="cheap/model", toolsets=["web"])

    req = build_launch_request(cfg, "task", "context", "parent-1", toolsets=INHERIT)

    assert req["allowed_toolsets"] is None


def test_plugin_refuses_all_excluded_without_launching_or_auditing(tmp_path):
    """The user-facing path refuses before any child exists, with no []."""
    plugin = _load_plugin()
    cfg = _cfg(["delegation"])
    ctx = _Ctx()

    result, audit = _run_direct(tmp_path, cfg, ctx, {"status": "ok", "spent": 0.0})

    assert "quick_run refused" in result
    assert "zero allowed toolsets" in result
    assert ctx.subagent_lifecycle.launch.call_count == 0
    assert audit.read_all() == [], "a refused run must not record a misleading [] entry"


def test_plugin_audit_shows_narrowed_sandbox_not_inherit(tmp_path):
    """A narrowed cheap run audits its real list and no inherited flag."""
    plugin = _load_plugin()
    cfg = _cfg(["delegation", "web"], escalate=False)
    ctx = _Ctx()

    result, audit = _run_direct(
        tmp_path, cfg, ctx,
        {"status": "failed", "spent": 0.0, "result_text": "",
         "error": "cheap model failed", "duration": 0.5},
    )

    entry = audit.read_all()[0]
    assert entry["toolsets"] == ["web"]
    assert "toolsets_inherited" not in entry
    assert "Lean receipt" in result


# ── Medium: missing spent must fail closed, not open the budget ─────────────


def test_cheap_spent_unknown_is_not_zero():
    plugin = _load_plugin()

    assert plugin._cheap_spent({}) is None
    assert plugin._cheap_spent({"spent": None}) is None
    assert plugin._cheap_spent({"spent": "0.005"}) == pytest.approx(0.005)
    assert plugin._cheap_spent({"spent": 0.0}) == 0.0

    with pytest.raises(ValueError):
        plugin._remaining_budget(0.01, None)


def test_missing_spent_skips_escalation(tmp_path):
    """A watchdog that reports no spend must not escalate on the full cap."""
    plugin = _load_plugin()
    cfg = _cfg(["web"], budget=0.01)
    ctx = _Ctx()
    captured = []

    def _watch():
        return {  # no "spent" key at all — unknown, not zero
            "status": "failed",
            "result_text": "",
            "error": "cheap model failed",
            "duration": 1.0,
        }

    def _fake_run_escalation(*args, **kwargs):
        # run_escalation(cfg, ctx, cheap_outcome, cheap_run, parent_session_id,
        #                task, brief, deadline, remaining_budget, ...)
        captured.append(args[8])
        return None

    result, _audit = _run_direct(
        tmp_path, cfg, ctx, _watch(), escalate=_fake_run_escalation,
    )

    assert captured == [], "escalation must not run when spend is unknown"
    assert "Lean receipt" in result


def test_none_spent_skips_escalation(tmp_path):
    plugin = _load_plugin()
    cfg = _cfg(["web"], budget=0.01)
    ctx = _Ctx()
    captured = []

    def _watch():
        return {
            "status": "failed",
            "spent": None,
            "result_text": "",
            "error": "cheap model failed",
            "duration": 1.0,
        }

    def _fake_run_escalation(*args, **kwargs):
        captured.append(args[8])
        return None

    _run_direct(tmp_path, cfg, ctx, _watch(), escalate=_fake_run_escalation)

    assert captured == []


def test_real_run_escalation_refuses_zero_budget():
    """The real guard (not a fake) must return None without launching."""
    plugin = _load_plugin()
    import lean_mode.lean.escalate as escalate_mod
    from lean_mode.lean.watchdog import RunState

    cfg = _cfg(["web"], budget=0.01)
    ctx = _Ctx()
    launched = []

    def _launch(req):
        launched.append(req)
        return MagicMock(subagent_id="child-1")

    ctx.subagent_lifecycle.launch.side_effect = _launch
    cheap_run = RunState(
        correlation_id="cheap-1",
        started_at=time.monotonic(),
        budget_usd=0.01,
    )

    result = escalate_mod.run_escalation(
        cfg, ctx, {"status": "failed", "spent": 0.01}, cheap_run,
        "parent-1", "task", "brief",
        time.monotonic() + 600, 0.0,
        parent_model="parent/model",
    )

    assert result is None
    assert launched == [], "zero remaining budget must not launch an escalation"


# ── Medium: escalation audit fidelity ───────────────────────────────────────


def _run_state(toolsets):
    import lean_mode.lean.watchdog as watchdog_mod

    run = watchdog_mod.RunState(
        correlation_id="c1",
        started_at=time.monotonic(),
        budget_usd=None,
    )
    run._toolsets = toolsets
    return run


def test_audit_records_escalation_sandbox_inheritance():
    """An inheriting escalation is recorded as such, not as the cheap list."""
    _load_plugin()
    import lean_mode.lean.audit as audit_mod

    cfg = _cfg(["web"])
    cheap = _run_state(["web"])
    esc = _run_state(None)  # inherits the parent's full toolsets
    outcome = {
        "is_escalation": True,
        "escalation_trigger": "failed",
        "escalation_model": "parent/model",
        "spent": 0.005,
        "ended_at": time.time(),
        "escalation_tokens_input": 10,
        "escalation_tokens_output": 5,
    }

    entry = audit_mod.build_audit_entry(
        correlation_id="c1",
        status="succeeded",
        outcome=outcome,
        run_state=cheap,
        cheap_outcome={"status": "failed", "spent": 0.001},
        parent_model="parent/model",
        prices=cfg.prices,
        budget_usd=0.01,
        preset=None,
        escalation_run_state=esc,
    )

    assert entry["toolsets"] == ["web"]
    assert entry["escalation_toolsets"] == []
    assert entry["escalation_toolsets_inherited"] is True
    assert entry["escalated"]["toolsets"] == []
    assert entry["escalated"]["toolsets_inherited"] is True


def test_audit_records_narrowed_escalation_sandbox():
    _load_plugin()
    import lean_mode.lean.audit as audit_mod

    cfg = _cfg(["web"])
    cheap = _run_state(["web"])
    esc = _run_state(["web", "file"])  # narrowed, not inherited
    outcome = {
        "is_escalation": True,
        "escalation_trigger": "failed",
        "escalation_model": "parent/model",
        "spent": 0.005,
        "ended_at": time.time(),
    }

    entry = audit_mod.build_audit_entry(
        correlation_id="c1",
        status="succeeded",
        outcome=outcome,
        run_state=cheap,
        cheap_outcome={"status": "failed", "spent": 0.001},
        parent_model="parent/model",
        prices=cfg.prices,
        budget_usd=0.01,
        preset=None,
        escalation_run_state=esc,
    )

    assert entry["escalation_toolsets"] == ["web", "file"]
    assert entry["escalation_toolsets_inherited"] is False
    assert "toolsets_inherited" not in entry["escalated"]


def test_receipt_includes_escalation_toolsets():
    _load_plugin()
    from lean.receipt import format_receipt

    cfg = _cfg(["web"])
    run = _run_state(["web"])
    esc_outcome = {
        "is_escalation": True,
        "escalation_trigger": "failed",
        "escalation_model": "parent/model",
        "spent": 0.005,
    }

    narrowed = format_receipt(
        cfg, run, esc_outcome, is_escalated=True,
        escalation_trigger="failed",
        escalation_model="parent/model",
        escalation_cheap_cost=0.001,
        escalation_toolsets=["web", "file"],
        escalation_toolsets_inherited=False,
    )
    assert "escalation toolsets: ['web', 'file']" in narrowed

    inherited = format_receipt(
        cfg, run, esc_outcome, is_escalated=True,
        escalation_trigger="failed",
        escalation_model="parent/model",
        escalation_cheap_cost=0.001,
        escalation_toolsets=[],
        escalation_toolsets_inherited=True,
    )
    assert "escalation toolsets: inherited from parent (full)" in inherited