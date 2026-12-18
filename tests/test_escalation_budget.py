"""F1: escalation must receive the budget remaining after the cheap run spent.

Regression test: escalation used to be handed the full per-run cap, so cheap +
escalation spend could approach 2x the configured cap. The escalation call
must receive budget - cheap_spent (and stop when that reaches 0).
"""

import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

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

    import shutil

    pkg_root = Path(tempfile.mkdtemp(suffix="_lean_mode_pkg"))
    (pkg_root / "lean_mode").mkdir()
    (pkg_root / "lean_mode" / "__init__.py").write_text(
        (_PLUGIN_ROOT / "__init__.py").read_text()
    )
    shutil.copytree(_PLUGIN_ROOT / "lean", pkg_root / "lean_mode" / "lean")
    sys.path.insert(0, str(pkg_root))

    import lean_mode

    return lean_mode


class _Ctx:
    """Minimal plugin context: only what _run_direct_launch touches."""

    def __init__(self):
        self.subagent_lifecycle = MagicMock()
        self.subagent_lifecycle.launch.return_value = MagicMock(subagent_id="child-1")

    def session_id(self):
        return "parent-1"

    def session_surface(self):
        return "cli"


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


def test_escalation_receives_remaining_budget_not_full_cap():
    plugin = _load_plugin()
    import lean_mode.lean.audit as audit_mod
    import lean_mode.lean.config as cfg_mod
    import lean_mode.lean.escalate as escalate_mod
    import lean_mode.lean.watchdog as watchdog_mod

    cfg = cfg_mod.LeanConfig(
        model="cheap/model",
        parent_model="parent/model",
        toolsets=["web", "search", "file"],
        budget_usd=0.01,
        prices={"cheap/model": cfg_mod.PriceEntry(input=1.0, output=2.0)},
    )

    cheap_spent = 0.008
    captured = {}

    class _FakeWatchdog:
        def __init__(self, *args, **kwargs):
            pass

        def monitor(self):
            return {
                "status": "failed",
                "spent": cheap_spent,
                "result_text": "",
                "error": "cheap model failed",
                "duration": 1.0,
            }

    def _fake_run_escalation(*args, **kwargs):
        # run_escalation(cfg, ctx, cheap_outcome, cheap_run, parent_session_id,
        #                task, brief, deadline, remaining_budget, ...)
        captured["budget"] = args[8]
        return None

    with tempfile.TemporaryDirectory() as tmp:
        audit = audit_mod.AuditLog(Path(tmp) / "plugin-data" / "lean-mode")
        with patch.object(watchdog_mod, "Watchdog", _FakeWatchdog), \
             patch.object(escalate_mod, "run_escalation", _fake_run_escalation):
            result = plugin._run_direct_launch(
                _Ctx(), cfg, audit, "do a thing", "brief", None,
                None, None, None, 0.01, False, False, None,
            )

    assert captured.get("budget") == pytest.approx(0.002), (
        "escalation must receive budget - cheap spent, not the full cap; "
        f"got {captured.get('budget')!r}"
    )
    assert "Lean receipt" in result


def test_escalation_caller_passes_zero_remaining_when_cheap_run_exhausts_budget():
    """The caller must pass budget - cheap spent (0.0 when exhausted).

    This asserts the handoff, not the guard: run_escalation is faked here.
    The real zero-budget guard (returns None before any launch) is covered by
    test_hardening_followup.py::test_real_run_escalation_refuses_zero_budget.
    """
    plugin = _load_plugin()
    import lean_mode.lean.audit as audit_mod
    import lean_mode.lean.config as cfg_mod
    import lean_mode.lean.escalate as escalate_mod
    import lean_mode.lean.watchdog as watchdog_mod

    cfg = cfg_mod.LeanConfig(
        model="cheap/model",
        parent_model="parent/model",
        toolsets=["web", "search", "file"],
        budget_usd=0.01,
        prices={"cheap/model": cfg_mod.PriceEntry(input=1.0, output=2.0)},
    )

    calls = []

    class _FakeWatchdog:
        def __init__(self, *args, **kwargs):
            pass

        def monitor(self):
            return {
                "status": "failed",
                "spent": 0.01,
                "result_text": "",
                "error": "cheap model failed",
                "duration": 1.0,
            }

    def _fake_run_escalation(*args, **kwargs):
        calls.append(args[8])
        return None

    with tempfile.TemporaryDirectory() as tmp:
        audit = audit_mod.AuditLog(Path(tmp) / "plugin-data" / "lean-mode")
        with patch.object(watchdog_mod, "Watchdog", _FakeWatchdog), \
             patch.object(escalate_mod, "run_escalation", _fake_run_escalation):
            plugin._run_direct_launch(
                _Ctx(), cfg, audit, "do a thing", "brief", None,
                None, None, None, 0.01, False, False, None,
            )

    assert calls == [0.0], f"expected a zero remaining budget, got {calls!r}"