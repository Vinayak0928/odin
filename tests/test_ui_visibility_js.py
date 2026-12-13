import json
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")


def _node_eval(source):
    result = subprocess.run(
        ["node", "--input-type=module", "-e", source],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def _resolve(state):
    """Run resolveVisibility(state) in node; return {selector: visible}."""
    return _node_eval(
        f"""
        const {{ resolveVisibility }} = await import('./static/js/ui_visibility.js');
        console.log(JSON.stringify(resolveVisibility({json.dumps(state)})));
        """
    )


def _map():
    return _node_eval(
        """
        const { UI_VIS_MAP } = await import('./static/js/ui_visibility.js');
        console.log(JSON.stringify(UI_VIS_MAP));
        """
    )


# Selectors (kept in one place so the tests read as plain assertions).
SEARCH = "#sidebar-search-btn"
TOOLS = "#tools-section"
PID = "#tool-pid-btn, #rail-pid"
COMPARE = "#tool-compare-btn, #rail-compare"
LIB = "#tool-library-btn, #rail-archive"
RESEARCH = "#tool-research-btn, #rail-research"
NEWCHAT = "#rail-new-session"
RAG = "#overflow-rag-btn"

# Full-sidebar tabs that have an icon-rail counterpart must pair it into their
# UI_VIS_MAP selector; otherwise minimizing the sidebar re-shows a tab the user
# turned off in the full view (#tool-library-btn's rail counterpart is #rail-archive).
EXPECTED_RAIL_PAIRS = {
    "tool-audit": "#rail-audit",
    "tool-pid": "#rail-pid",
    "tool-compare": "#rail-compare",
    "tool-cookbook": "#rail-cookbook",
    "tool-research": "#rail-research",
    "tool-library": "#rail-archive",
    "tool-memory": "#rail-memory",
    "tool-notes": "#rail-notes",
    "tool-tasks": "#rail-tasks",
    "tool-theme": "#rail-theme",
}


def test_every_customizable_tab_pairs_its_rail_button():
    ui_vis_map = _map()
    missing = {
        key: rail
        for key, rail in EXPECTED_RAIL_PAIRS.items()
        if rail not in ui_vis_map.get(key, "")
    }
    assert not missing, (
        "these tabs are missing their icon-rail counterpart in UI_VIS_MAP "
        f"(minimizing the sidebar would re-show them): {missing}"
    )


def test_defaults_everything_visible_except_default_off():
    m = _resolve({})
    assert m[SEARCH] is True
    assert m[TOOLS] is True
    assert m[PID] is True
    assert m[NEWCHAT] is True
    assert m[RAG] is True
    ui = _map()
    for key in EXPECTED_RAIL_PAIRS:
        assert m[ui[key]] is (key in {"tool-library", "tool-pid", "tool-notes"})


def test_search_off_leaves_tools_visible():
    m = _resolve({"sidebar-search": False})
    assert m[SEARCH] is False
    assert m[PID] is True
    assert m[TOOLS] is True


def test_tool_off_hides_its_rail_launcher():
    m = _resolve({"tool-pid": False})
    assert m[PID] is False
    assert m[LIB] is True


def test_library_off_hides_archive_rail():
    # tool-library's rail counterpart is #rail-archive (mirrors _railToolMap).
    m = _resolve({"tool-library": False})
    assert m[LIB] is False


def test_tools_off_hides_every_tool_rail_but_not_search():
    m = _resolve({"tools-section": False})
    assert m[TOOLS] is False
    for sel in (PID, COMPARE, LIB, RESEARCH):
        assert m[sel] is False, sel
    assert m[SEARCH] is True  # search is independent of the Tools section


def test_tools_off_overrides_per_tool_on():
    # A tool individually "on" must still hide when its parent Tools is off.
    m = _resolve({"tools-section": False, "tool-pid": True})
    assert m[PID] is False


def test_tools_on_with_tool_off_hides_only_that_tool():
    m = _resolve({"tools-section": True, "tool-research": False})
    assert m[RESEARCH] is False
    assert m[PID] is True


def test_rail_new_chat_off_hides_new_session():
    m = _resolve({"rail-new-chat": False})
    assert m[NEWCHAT] is False


def test_explicit_true_restores_hidden_shortcuts():
    m = _resolve({"tool-memory": True, "tool-cookbook": True})
    assert m["#tool-memory-btn, #rail-memory"] is True
    assert m["#tool-cookbook-btn, #rail-cookbook"] is True


def test_workspace_launchers_cover_every_tool():
    import re
    html = (ROOT / "static/index.html").read_text(encoding="utf-8")
    targets = re.findall(r'data-launch-tool="([a-z]+)"', html)
    assert sorted("tool-" + key for key in targets) == sorted(EXPECTED_RAIL_PAIRS)
    for key in targets:
        assert html.count(f'id="tool-{key}-btn"') == 1