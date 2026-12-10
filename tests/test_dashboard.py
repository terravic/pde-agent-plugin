# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for the Unified Multi-Agent + PkDE Interactive Scientific Dashboard (`pkde dashboard`)."""

from __future__ import annotations

from pathlib import Path

from pkde.commands.dashboard import (
    ALL_10_CHECKS,
    _classify_viewer,
    _detect_domain_studio,
    _load_roles_catalog,
    build_dashboard_html,
    collect_dashboard_bundle,
)
from pkde.core.context import init_project
from tests._fixture_workspace import populate_demo_workspace


def test_dashboard_created_on_init_and_incremental_population(tmp_path: Path) -> None:
    ws = tmp_path / "live-program"
    init_project(ws)
    dash_file = ws / "dashboard.html"
    assert dash_file.is_file(), "dashboard.html should be created immediately upon init_project"
    initial_html = dash_file.read_text(encoding="utf-8")
    assert "window.__PKDE_BUNDLE__" in initial_html


def test_viewer_classification_covers_all_14_types() -> None:
    samples = {
        "KRAS_G12D.afdb.json": "plddt",
        "KRAS_G12D.pae.json": "pae",
        "KRAS.gnomad-constraint.json": "constraint",
        "KRAS.tissue.json": "expression",
        "kras_resistance.tournament.json": "tournament",
        "KRAS_G12D_SIIP.pockets.json": "pockets",
        "MRTX1133.predict.json": "admet",
        "MRTX1133_SIIP.docking_result.json": "docking_scores",
        "MRTX1133_SIIP.contacts.json": "contacts",
        "MRTX1133.3d.sdf": "sdf_3d",
        "KRAS_G12D.cif": "structure_3d",
        "MRTX1133_SIIP.poses.pdbqt": "docking_3d",
        "MRTX1133_series.brics.json": "brics",
        "KRAS_G12D_panel.json": "json",
    }
    seen_types = set()
    for filename, expected_vtype in samples.items():
        vtype, _ = _classify_viewer(filename)
        assert vtype == expected_vtype, f"Expected {expected_vtype} for {filename}, got {vtype}"
        seen_types.add(vtype)
    assert len(seen_types) == 14


def test_detect_domain_studio_covers_all_specialist_domains() -> None:
    assert _detect_domain_studio("KRAS_G12D_panel.json", "pkde.bioactivity", {}, {}) == ("bioactivity_studio", "Bioactivity, Dose-Response & Selectivity Studio")
    assert _detect_domain_studio("rat_iv_po.pk.json", "pkde.pk", {}, {}) == ("pk_studio", "PK / NCA / Scaling & DDI Studio")
    assert _detect_domain_studio("repeat_dose_14d.json", "pkde.tox", {}, {}) == ("tox_studio", "Preclinical Toxicology & Safety Studio")
    assert _detect_domain_studio("MRTX1133.descriptors.json", "pkde.descriptors", {}, {}) == ("medchem_studio", "MedChem Descriptors, Alerts & SAR Studio")
    assert _detect_domain_studio("rs12345.alphagenome.json", "pkde.genomics", {}, {}) == ("omics_studio", "Genomics, Variant Effect & Transcriptomics Studio")
    assert _detect_domain_studio("kras.trials.json", "pkde.pipeline", {}, {}) == ("competitive_studio", "Clinical Pipeline, Patent & Manufacturing Studio")


def test_roles_catalog_loads_all_22_roles() -> None:
    catalog = _load_roles_catalog()
    assert len(catalog) == 22
    for role, info in catalog.items():
        assert info["role"] == role
        assert isinstance(info["skills"], list)
        assert len(info["skills"]) >= 1, f"Role {role} should have at least 1 skill"


def test_dashboard_bundle_and_standalone_html(tmp_path: Path) -> None:
    ws = tmp_path / "kras-program"
    populate_demo_workspace(ws)

    bundle = collect_dashboard_bundle(ws)
    assert bundle["program"]["name"] == "KRAS-G12D-Selective-Inhibitor"
    metrics = bundle["program"]["summary_metrics"]
    assert metrics["n_work_orders"] == 5
    assert metrics["n_runs"] == 5
    assert metrics["n_validated"] == 5
    assert metrics["validation_pass_rate"] == 100.0
    assert metrics["n_artifacts"] >= 14
    assert metrics["n_findings"] == 5
    assert metrics["n_relays"] >= 5
    assert metrics["n_relays_addressed"] == metrics["n_relays"]
    assert metrics["n_concepts"] == 1
    assert metrics["n_assessments"] == 1
    assert metrics["n_decisions"] == 1
    assert metrics["n_retrospectives"] == 1

    # Verify multi-agent graph nodes, edges, context snapshots, retrospectives, and environment
    agent_sys = bundle["agent_system"]
    nodes = agent_sys["nodes"]
    edges = agent_sys["edges"]
    assert len(nodes) >= 7  # orchestrator + controller + 5 dispatched specialists
    assert len(edges) >= 5
    assert len(agent_sys["contexts"]) == 5
    assert len(agent_sys["retrospectives"]) == 1
    assert "cli_binaries" in agent_sys["environment"]
    assert "python_libraries" in agent_sys["environment"]

    # Verify every WO node (5 specialists + 5 validator child nodes) has 10-check validation matrix and injected skills
    wo_nodes = [n for n in nodes if n.get("work_order_id")]
    assert len(wo_nodes) == 10
    for wn in wo_nodes:
        assert len(wn["injected_skills"]) >= 1
        assert len(wn["validation"]["checks"]) == len(ALL_10_CHECKS)

    # Verify WO-003 specialist node records its 1-cycle mechanical correction loop and context snapshot
    wo3_spec = next(n for n in wo_nodes if n["work_order_id"] == "WO-003" and n["category"] == "Specialist")
    assert wo3_spec["correction_cycle"] == 1
    assert wo3_spec["context_snapshot"] is not None
    assert len(wo3_spec["context_snapshot"]["hash"]) == 64

    # Verify KRAS_G12D_panel.json is routed to bioactivity_studio while keeping viewer_type == 'json'
    bio_art = next(a for a in bundle["science"]["artifacts"] if a["name"] == "KRAS_G12D_panel.json")
    assert bio_art["viewer_type"] == "json"
    assert bio_art["domain_studio"] == "bioactivity_studio"

    # Verify Stage 0-3 concepts, assessments, and decisions are collected
    tg = bundle["science"]["triage_and_gates"]
    assert len(tg["concepts"]) == 1 and tg["concepts"][0]["id"] == "IC-001"
    assert len(tg["assessments"]) == 1 and tg["assessments"][0]["id"] == "AR-001"
    assert len(tg["decisions"]) == 1 and tg["decisions"][0]["id"] == "DR-001"

    # Verify default dashboard.html was written and updated in the workspace
    out_html = ws / "dashboard.html"
    out_path, _ = build_dashboard_html(ws, standalone_mode=True)
    assert out_html.is_file()
    html_text = out_html.read_text(encoding="utf-8")
    assert "window.__PKDE_BUNDLE__" in html_text
    assert "KRAS-G12D-Selective-Inhibitor" in html_text
    assert "buildLineageForest" in html_text
    assert "renderPlotWithFallback" in html_text
    assert "renderSvgChartFallback" in html_text
    assert "canUseWebGL" in html_text
    assert "renderSoftware3DMoleculeFallback" in html_text
    assert "renderEmbeddedBioactivityStudio" in html_text
    assert "renderEmbeddedPkStudio" in html_text
    assert "renderEmbeddedToxStudio" in html_text
    assert "renderEmbeddedMedChemStudio" in html_text
    assert "renderEmbeddedOmicsStudio" in html_text
    assert "renderEmbeddedCompetitiveStudio" in html_text
    assert "renderRetrosAndEnv" in html_text
    assert "renderTelemetryConsole" in html_text
    assert "renderTelemetryFullView" in html_text
    assert "navigateTelemetryEvent" in html_text
    assert "scheduleLiveRefresh" in html_text
    assert "renderStudioListOnly" in html_text
    assert "renderFindingsNavOnly" in html_text
    assert 'data-mode="telemetry"' in html_text
    assert 'id="telemetry-drawer"' in html_text
    assert 'id="telemetry-view"' in html_text
    assert ':root[data-theme="light"] .lease-pill' in html_text
    assert agent_sys["environment"]["bootstrap_ready"] is True
    assert out_path == out_html


def test_prompt_bootstrap_and_passive_cli_telemetry(tmp_path: Path) -> None:
    from pkde_plugin.tool_bridge import (
        pkde_bootstrap_session,
        pkde_exec,
        pkde_log_agent_message,
    )

    ws = tmp_path / "prompt-session"
    prompt_text = "Evaluate aspirin physicochemical properties and ADMET profile."

    # 1. Bootstrap session from user prompt (without binding a background port in unit test)
    boot = pkde_bootstrap_session(
        prompt=prompt_text,
        program_name="Aspirin-Fast-Track",
        stage=1,
        project_dir=str(ws),
        start_server=False,
    )
    assert boot["ok"] is True
    assert boot["prompt"] == prompt_text
    assert (ws / "dashboard.html").is_file()

    # 2. Log an explicit inter-agent communication
    comm = pkde_log_agent_message(
        from_agent="science-program-lead",
        to_agent="pkde-medicinal-chemist",
        summary="Dispatching fast-path compound descriptor and alert profiling for aspirin.",
        project_dir=str(ws),
    )
    assert comm["ok"] is True

    # 3. Execute two-phase CLI commands and verify passive CLI telemetry capture
    r1 = pkde_exec(
        'compound profile "CC(=O)Oc1ccccc1C(=O)O" --name aspirin --json',
        project_dir=str(ws),
    )
    assert r1["ok"] is True
    r2 = pkde_exec("compound analyze aspirin --json", project_dir=str(ws))
    assert r2["ok"] is True

    # 4. Write a Layer 1 finding report to verify filesystem discovery telemetry
    finding_path = ws / "findings" / "medicinal-chemistry" / "aspirin-profile.md"
    finding_path.parent.mkdir(parents=True, exist_ok=True)
    finding_path.write_text(
        "# Aspirin Medicinal Chemistry Profile\n\n"
        "## Summary\nAspirin MW is 180.16.\n\n"
        "## Verdict\nPASS\n\n"
        "## Evidence\n- Verified.\n",
        encoding="utf-8",
    )

    bundle = collect_dashboard_bundle(ws)
    assert bundle["program"]["user_prompt"] == prompt_text
    assert bundle["program"]["name"] == "Aspirin-Fast-Track"

    nodes = bundle["agent_system"]["nodes"]
    user_node = next((n for n in nodes if n["id"] == "user"), None)
    assert user_node is not None
    assert prompt_text in user_node["decision_question"]

    messages = bundle["agent_system"]["messages"]
    tags = {m.get("tag") for m in messages}
    assert "PROMPT" in tags
    assert "COMM" in tags
    assert "TOOL:RUN" in tags
    assert "TOOL:DONE" in tags
    assert "TOOL:P1" in tags
    assert "TOOL:P2" in tags
    assert "FINDING" in tags

    # Verify structured deep-link metadata on every telemetry message
    for m in messages:
        assert m.get("id")
        assert m.get("category") in ("prompt", "agent", "comm", "tool", "finding", "gate", "lease")
        assert m.get("target_kind") in ("overview", "agent", "finding", "artifact", "relay")
        assert m.get("action_label")


def test_background_server_start_status_stop(tmp_path: Path) -> None:
    import socket
    from pkde.commands.dashboard import (
        ensure_dashboard_server,
        get_dashboard_server_status,
        stop_dashboard_server,
    )

    ws = tmp_path / "server-lifecycle"
    init_project(ws)

    # Pick an available ephemeral port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]

    try:
        srv = ensure_dashboard_server(ws, host="127.0.0.1", port=free_port)
        assert srv["running"] is True
        assert srv["port"] == free_port

        st = get_dashboard_server_status(ws, host="127.0.0.1", port=free_port)
        assert st["running"] is True
    finally:
        stopped = stop_dashboard_server(ws, host="127.0.0.1", port=free_port)
        assert stopped["stopped"] is True


def test_dashboard_safe_write_fallback_and_temp_cleanup(tmp_path: Path) -> None:
    """Verify dashboard build falls back cleanly when os.replace is blocked and leaves no .tmp.html files."""
    from unittest.mock import patch

    ws = tmp_path / "sandbox-dash"
    ws.mkdir(parents=True, exist_ok=True)

    stranded = ws / "tmp_stranded_12345.tmp.html"
    stranded.write_text("stale temp content", encoding="utf-8")

    with patch("pkde.commands.dashboard.os.replace", side_effect=PermissionError("rename blocked")):
        out_path, _ = build_dashboard_html(ws, output_path=ws / "dashboard.html")

    assert out_path.is_file()
    assert "PkDE" in out_path.read_text(encoding="utf-8")
    assert list(ws.glob("*.tmp.html")) == []


def test_dashboard_theme_and_palette_compliance(tmp_path: Path) -> None:
    """Verify generated dashboard.html adheres to theme and color palette specifications."""
    import re

    ws = tmp_path / "design-check-ws"
    populate_demo_workspace(ws)
    out_path, _ = build_dashboard_html(ws, standalone_mode=True)
    html_text = out_path.read_text(encoding="utf-8")

    # Strip embedded JSON bundle so we inspect the UI template/CSS/JS itself
    ui_only = re.sub(
        r'<script id="pkde-bundle-data" type="application/json">.*?</script>',
        "",
        html_text,
        flags=re.DOTALL,
    )

    # 1. Exact Light Mode and Dark Mode hex tokens for light and dark themes
    for required_token in (
        "#FAFAF9",  # Light Background
        "#FFFFFF",  # Light Cards & Surfaces
        "#E7E5E4",  # Light Borders
        "#1C1917",  # Light Text Primary
        "#575653",  # Light Text Secondary
        "#0D0E11",  # Dark Background
        "#16171D",  # Dark Cards & Surfaces
        "#292A30",  # Dark Borders
        "#ECE8E2",  # Dark Text Primary
        "#9A9895",  # Dark Text Secondary
    ):
        assert required_token in ui_only, f"Missing required theme color token {required_token}"

    # 2. Exact Dynamic Data Visualization Color Palette tokens for data visualization
    for viz_token in (
        "#0D9488",  # Vibrant Teal
        "#D97706",  # Energetic Amber
        "#4F46E5",  # Vivid Indigo
        "#059669",  # Functional Emerald
        "#E11D48",  # Deep Rose
    ):
        assert viz_token in ui_only, f"Missing required visualization color {viz_token}"

    # 3. Typography and surface styling constraints
    for disallowed_token in (
        "Roboto",
        "'Inter'",
        "linear-gradient",
        "radial-gradient",
        "#a855f7",
        "#7c3aed",
        "#c084fc",
        "#818cf8",
        "#9467bd",
        "168, 85, 247",
        "Physics",
    ):
        assert disallowed_token not in ui_only, f"Disallowed UI element found in UI code: {disallowed_token}"

    # 4. Component titles in dashboard layout
    assert "Interactive Relationship Node Map" in ui_only
    assert "Structural Data Diagram" in ui_only

    # 5. Three-icon Light / Dark / System theme selector buttons
    selector_match = re.search(
        r'<div[^>]*id="theme-selector"[^>]*>(.*?)</div>',
        ui_only,
        flags=re.DOTALL,
    )
    assert selector_match is not None
    for mode, btn_id in (
        ("light", "theme-btn-light"),
        ("dark", "theme-btn-dark"),
        ("system", "theme-btn-system"),
    ):
        btn_match = re.search(
            rf'<button[^>]*id="{btn_id}"[^>]*data-theme-mode="{mode}"[^>]*>(.*?)</button>',
            selector_match.group(1),
            flags=re.DOTALL,
        )
        assert btn_match is not None, f"Missing theme icon button {btn_id}"
        inner = btn_match.group(1).strip()
        assert "<svg" in inner, f"Expected SVG icon inside {btn_id}"
        text_outside_svg = re.sub(r"<svg.*?</svg>", "", inner, flags=re.DOTALL).strip()
        assert text_outside_svg == "", f"Expected icon-only button for {btn_id}, got text: {text_outside_svg!r}"

    assert "setThemeMode" in ui_only
    assert "resolveSystemTheme" in ui_only


def test_host_system_theme_detection_across_platforms( monkeypatch ) -> None:
    """Verify _detect_host_system_theme detects macOS, Linux, and Windows system themes."""
    import subprocess
    from types import SimpleNamespace
    from pkde.commands.dashboard import _detect_host_system_theme

    # 1. macOS (darwin) Dark mode
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="Dark\n"),
    )
    assert _detect_host_system_theme() == {"os_platform": "macos", "system_theme": "dark"}

    # 2. macOS (darwin) Light mode (AppleInterfaceStyle absent -> returncode 1)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=1, stdout=""),
    )
    assert _detect_host_system_theme() == {"os_platform": "macos", "system_theme": "light"}

    # 3. Linux via GTK_THEME or gsettings
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("GTK_THEME", "Adwaita:dark")
    assert _detect_host_system_theme() == {"os_platform": "linux", "system_theme": "dark"}

    monkeypatch.delenv("GTK_THEME", raising=False)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="'prefer-light'\n"),
    )
    assert _detect_host_system_theme() == {"os_platform": "linux", "system_theme": "light"}

    # 4. Windows (win32) via winreg AppsUseLightTheme
    import sys
    import types

    monkeypatch.setattr("sys.platform", "win32")

    class _FakeKey:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    fake_winreg = types.ModuleType("winreg")
    fake_winreg.HKEY_CURRENT_USER = object()  # type: ignore[attr-defined]
    fake_winreg.OpenKey = lambda *a, **kw: _FakeKey()  # type: ignore[attr-defined]
    fake_winreg.QueryValueEx = lambda key, name: (1, 4)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)
    assert _detect_host_system_theme() == {"os_platform": "windows", "system_theme": "light"}

    fake_winreg.QueryValueEx = lambda key, name: (0, 4)  # type: ignore[attr-defined]
    assert _detect_host_system_theme() == {"os_platform": "windows", "system_theme": "dark"}
