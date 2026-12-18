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

"""Targeted regression tests for P1 and P2 fixes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
import zipfile
from pathlib import Path
from unittest import mock

import pytest
from click.testing import CliRunner

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pkde.cli import cli
from pkde.commands import alphafold as af_mod
from pkde.commands import alphagenome as ag_mod
from pkde.commands import dashboard as dash_mod
from pkde.commands import doctor as doctor_mod
from pkde.commands import workorder as wo_mod
from pkde.common import _resolve_active_work_order_attribution
from pkde.core import controlstore, http, provenance, thresholds
from pkde.core.context import init_project
from pkde.core.errors import ArtifactError, Refusal, UsageError
from pkde_plugin import sync_skills_to_registry as sync_mod
from pkde_plugin import tool_bridge as tb


def _init_ws(tmp_path: Path, name: str = "ws") -> Path:
    ws = tmp_path / name
    ws.mkdir(parents=True, exist_ok=True)
    init_project(ws)
    return ws


# ---------------------------------------------------------------------------
# P1-1: Active work-order attribution resolves running/starting run_id
# ---------------------------------------------------------------------------


def test_active_work_order_attribution_resolves_running_run_id(tmp_path: Path) -> None:
    ws = _init_ws(tmp_path)
    controlstore.ensure_control_dirs(ws)
    controlstore.record_path(ws, "work-order", "WO-001-r1").write_text(
        json.dumps(
            {
                "id": "WO-001",
                "revision": 1,
                "state": "in_progress",
                "requested_role": "chemistry",
            }
        ),
        encoding="utf-8",
    )
    controlstore.record_path(ws, "run", "RUN-001").write_text(
        json.dumps(
            {
                "run_id": "RUN-001",
                "work_order_id": "WO-001",
                "state": "starting",
                "created_at": "2026-01-01T00:00:01Z",
            }
        ),
        encoding="utf-8",
    )
    controlstore.record_path(ws, "run", "RUN-002").write_text(
        json.dumps(
            {
                "run_id": "RUN-002",
                "work_order_id": "WO-001",
                "state": "running",
                "created_at": "2026-01-01T00:00:05Z",
            }
        ),
        encoding="utf-8",
    )

    wo_id, run_id, _slug = _resolve_active_work_order_attribution(ws, "chemistry")
    assert wo_id == "WO-001"
    assert run_id == "RUN-002"


# ---------------------------------------------------------------------------
# P1-2: PKDE_DASHBOARD_PORT parity across CLI, bootstrap, and start_live_session
# ---------------------------------------------------------------------------


def test_dashboard_port_env_respected_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _init_ws(tmp_path)
    monkeypatch.setenv("PKDE_DASHBOARD_PORT", "9123")
    res = dash_mod.bootstrap_prompt_session(
        ws, prompt="Test port env", start_server=False
    )
    assert res["server"]["port"] == 9123
    assert res["url"].rstrip("/").endswith(":9123")

    # Invalid PKDE_DASHBOARD_PORT fails closed on CLI `dashboard start`
    monkeypatch.setenv("PKDE_DASHBOARD_PORT", "not-a-port")
    runner = CliRunner()
    out = runner.invoke(cli, ["--project", str(ws), "dashboard", "start"])
    assert out.exit_code != 0
    assert "PKDE_DASHBOARD_PORT" in (out.output or "")

    # start_live_session.py also honors and validates PKDE_DASHBOARD_PORT
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "start_live_session.py"),
            "--prompt",
            "Test invalid port",
            "--project",
            str(ws),
            "--no-serve",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PKDE_DASHBOARD_PORT": "badport"},
        timeout=30,
        check=False,
    )
    assert proc.returncode != 0
    assert "PKDE_DASHBOARD_PORT" in proc.stderr

    proc_ok = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "start_live_session.py"),
            "--prompt",
            "Test valid env port",
            "--project",
            str(ws),
            "--no-serve",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PKDE_DASHBOARD_PORT": "9234"},
        timeout=30,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    payload = json.loads(proc_ok.stdout)
    assert payload["server"]["port"] == 9234


# ---------------------------------------------------------------------------
# P1-3: AlphaFold predict --input resolves against project root & guards symlinks,
#       and AF3 / AG endpoints read env dynamically
# ---------------------------------------------------------------------------


def test_alphafold_predict_resolves_input_against_project_and_blocks_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _init_ws(tmp_path)
    outside = tmp_path / "secret.json"
    outside.write_text(
        json.dumps(
            {
                "name": "job1",
                "modelSeeds": [1],
                "sequences": [{"protein": {"id": "A", "sequence": "MKT"}}],
                "dialect": "alphafold3",
                "version": 1,
            }
        ),
        encoding="utf-8",
    )
    link = ws / "af3_link.json"
    link.symlink_to(outside)

    fake_sdk = types.SimpleNamespace(
        init=lambda **kw: None,
        Endpoint=types.SimpleNamespace(list=lambda **kw: []),
    )
    monkeypatch.setitem(sys.modules, "cloud_ai_sdk", fake_sdk)
    monkeypatch.setenv("PKDE_AF3_PROJECT", "demo-proj")

    runner = CliRunner()
    # Relative symlink under project root must be refused
    res_sym = runner.invoke(
        cli, ["--project", str(ws), "alphafold", "predict", "--input", "af3_link.json"]
    )
    assert res_sym.exit_code != 0
    assert "symlink" in (res_sym.output or "").lower()

    # Regular file under project root resolves via project root even from another CWD
    real_in = ws / "af3_in.json"
    real_in.write_text(outside.read_text(encoding="utf-8"), encoding="utf-8")
    seen: dict[str, str] = {}

    def _fake_init(**kw: str) -> None:
        seen.update(kw)

    fake_sdk.init = _fake_init
    monkeypatch.setenv("PKDE_AF3_REGION", "europe-west4")
    monkeypatch.chdir(tmp_path)
    res_rel = runner.invoke(
        cli, ["--project", str(ws), "alphafold", "predict", "--input", "af3_in.json"]
    )
    assert res_rel.exit_code != 0  # fails at empty Endpoint.list, after init
    assert seen == {"project": "demo-proj", "location": "europe-west4"}


def test_alphagenome_rawpredict_url_reads_env_dynamically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PKDE_AG_PROJECT", "live-proj")
    monkeypatch.setenv("PKDE_AG_REGION", "us-east1")
    monkeypatch.setenv("PKDE_AG_ENDPOINT_ID", "ep-42")
    monkeypatch.setenv("PKDE_AG_ENDPOINT_DNS", "ep-42.example.invalid")
    url = ag_mod._rawpredict_url()
    assert (
        url
        == "https://ep-42.example.invalid/v1/projects/live-proj/locations/us-east1/endpoints/ep-42:rawPredict"
    )


# ---------------------------------------------------------------------------
# P1-4: Pacing parity (doctor vs http) + hostless URL safety
# ---------------------------------------------------------------------------


def test_doctor_pacing_fails_closed_when_shared_required_and_hostless_url_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Doctor must report FAIL when PKDE_PACE_REQUIRE_SHARED=1 and pace tier != shared
    monkeypatch.setenv("PKDE_PACE_REQUIRE_SHARED", "1")
    monkeypatch.setattr(
        http,
        "resolve_pace_state",
        lambda create=False: (None, "memory", "no shared dir"),
    )
    report = doctor_mod.Report()
    doctor_mod._check_pacing(report)
    pacing_checks = [c for c in report.checks if c.name == "HTTP pacing"]
    assert len(pacing_checks) == 1
    assert pacing_checks[0].status == doctor_mod.FAIL

    # Hostless URL must not crash with EISDIR under disk-backed pacing
    monkeypatch.delenv("PKDE_PACE_REQUIRE_SHARED", raising=False)
    pace_dir = tmp_path / "pace"
    pace_dir.mkdir()
    monkeypatch.setattr(
        http,
        "resolve_pace_state",
        lambda create=False: (pace_dir, "shared", None),
    )
    http._pace("file:///local/path", qps=1000.0)
    assert (pace_dir / "_unknown").exists()


# ---------------------------------------------------------------------------
# P1-5: Resource-lease TOCTOU protection & subagent_bindings validation
# ---------------------------------------------------------------------------


def test_lease_readonly_expiry_and_concurrent_ownership_recheck(
    tmp_path: Path,
) -> None:
    ws = _init_ws(tmp_path)
    lease_path = controlstore.write_record(
        ws,
        "lease",
        "af3-gpu",
        {
            "resource": "af3-gpu",
            "state": "held",
            "work_order_id": "WO-OLD",
            "work_order_revision": 1,
            "run_id": "RUN-OLD",
            "holder_agent": "pkde-structure",
            "granted_at": "2020-01-01T00:00:00Z",
            "ttl_minutes": 30,
            "expires_at": "2020-01-01T00:00:00Z",
            "extensions": 0,
        },
    )
    # Read-only check treats expired lease as non-busy WITHOUT mutating disk unlocked
    busy, existing = tb._is_resource_lease_busy(ws, "af3-gpu", persist_expiry=False)
    assert busy is False
    assert existing is None
    assert json.loads(lease_path.read_text(encoding="utf-8"))["state"] == "held"

    # Locked acquisition persists expiry and grants lease to new WO
    ok, _, rec = tb._acquire_resource_lease(ws, "af3-gpu", "WO-NEW", 1, "RUN-1", "structure")
    assert ok is True
    assert rec is not None and rec["work_order_id"] == "WO-NEW"

    # Simulate TOCTOU: _iter_active_wo_leases sees WO-OLD before lock, but disk already holds WO-NEW
    fake_iter = [(lease_path, {"resource": "af3-gpu", "state": "held", "work_order_id": "WO-OLD"}, "af3-gpu", "af3-gpu")]
    with mock.patch.object(tb, "_iter_active_wo_leases", return_value=iter(fake_iter)):
        assert tb._renew_resource_leases_for_wo(ws, "WO-OLD") == []
        assert tb._release_resource_leases_for_wo(ws, "WO-OLD") == []
    disk_after = json.loads(lease_path.read_text(encoding="utf-8"))
    assert disk_after["work_order_id"] == "WO-NEW"
    assert disk_after["state"] == "held"


def test_manage_cohort_rejects_non_string_or_empty_subagent_bindings(
    tmp_path: Path,
) -> None:
    ws = _init_ws(tmp_path)
    res_none = tb.pkde_manage_cohort(
        action="bind_subagent",
        subagent_bindings={"WO-001": None},  # type: ignore[dict-item]
        project_dir=str(ws),
    )
    assert res_none["ok"] is False
    assert res_none["status"] == "INVALID_BINDINGS"

    res_empty = tb.pkde_manage_cohort(
        action="bind_subagent",
        subagent_bindings='{"WO-001": "   "}',
        project_dir=str(ws),
    )
    assert res_empty["ok"] is False
    assert res_empty["status"] == "INVALID_BINDINGS"


# ---------------------------------------------------------------------------
# P1-6: UTF-8 BOM support & custom run boundary validation
# ---------------------------------------------------------------------------


def test_utf8_bom_support_and_custom_run_validation(tmp_path: Path) -> None:
    ws = _init_ws(tmp_path)

    # provenance.read_json with UTF-8 BOM
    bom_json = ws / "bom.json"
    bom_json.write_bytes(b"\xef\xbb\xbf" + json.dumps({"ok": True}).encode("utf-8"))
    assert provenance.read_json(bom_json) == {"ok": True}

    # provenance.read_json with invalid UTF-8 raises ArtifactError (not UnicodeDecodeError)
    bad_utf8 = ws / "bad.json"
    bad_utf8.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ArtifactError):
        provenance.read_json(bad_utf8)

    # thresholds._load_program_file with UTF-8 BOM
    thresh_file = ws / ".pkde" / "thresholds.yaml"
    thresh_file.write_bytes(b"\xef\xbb\xbfsets:\n  docking:\n    values:\n      strong: -9.5\n")
    loaded = thresholds._load_program_file(ws)
    assert loaded["sets"]["docking"]["values"]["strong"] == -9.5

    # workorder._load_yaml with UTF-8 BOM
    wo_yaml = ws / "wo.yaml"
    wo_yaml.write_bytes(b"\xef\xbb\xbfobjective: test bom\n")
    assert wo_mod._load_yaml(wo_yaml)["objective"] == "test bom"

    # custom ingest CSV with UTF-8 BOM preserves clean column name (no \ufeff prefix)
    bom_csv = ws / "compounds.csv"
    bom_csv.write_bytes(b"\xef\xbb\xbfcompound_id,ic50_nm\nCMP-1,12.5\n")
    runner = CliRunner()
    res_ingest = runner.invoke(
        cli,
        [
            "--project",
            str(ws),
            "custom",
            "ingest",
            str(bom_csv),
            "--class",
            "assays",
            "--name",
            "bom-assay",
        ],
    )
    assert res_ingest.exit_code == 0, res_ingest.output
    out_art = ws / "raw" / "assays" / "bom-assay.custom.json"
    data = json.loads(out_art.read_text(encoding="utf-8"))
    assert data["columns"][0] == "compound_id"
    assert data["records"][0]["id"] == "CMP-1"

    # custom run rejects --timeout <= 0 and unbalanced quotes in --cmd cleanly
    res_to = runner.invoke(
        cli,
        [
            "--project",
            str(ws),
            "custom",
            "run",
            "--cmd",
            "echo hi",
            "--input",
            str(bom_csv),
            "--class",
            "assays",
            "--name",
            "bad-timeout",
            "--timeout",
            "0",
        ],
    )
    assert res_to.exit_code != 0
    assert "timeout" in (res_to.output or "").lower()

    res_quotes = runner.invoke(
        cli,
        [
            "--project",
            str(ws),
            "custom",
            "run",
            "--cmd",
            'python3 -c "unterminated',
            "--input",
            str(bom_csv),
            "--class",
            "assays",
            "--name",
            "bad-quotes",
        ],
    )
    assert res_quotes.exit_code != 0
    assert "quoting" in (res_quotes.output or "").lower()


# ---------------------------------------------------------------------------
# P2: Dashboard failure_detail, symlink pointer guard, HTML SSE/shortcuts,
#     doctor cache invalidation, site export self-archive skip, registry CLI env
# ---------------------------------------------------------------------------


def test_dashboard_failure_detail_symlink_pointer_and_template_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _init_ws(tmp_path)
    controlstore.ensure_control_dirs(ws)
    controlstore.record_path(ws, "work-order", "WO-010-r1").write_text(
        json.dumps(
            {
                "id": "WO-010",
                "revision": 1,
                "state": "failed",
                "requested_role": "docking",
            }
        ),
        encoding="utf-8",
    )
    controlstore.record_path(ws, "run", "RUN-010").write_text(
        json.dumps(
            {
                "run_id": "RUN-010",
                "work_order_id": "WO-010",
                "work_order_revision": 1,
                "state": "failed",
                "failure_class": "tool_error",
                "failure_detail": "Vina binary exited 2",
            }
        ),
        encoding="utf-8",
    )
    bundle = dash_mod.collect_dashboard_bundle(ws)
    wo_nodes = [
        n
        for n in bundle["agent_system"]["nodes"]
        if n.get("work_order_id") == "WO-010"
    ]
    assert len(wo_nodes) == 1
    assert wo_nodes[0]["failure_detail"] == "Vina binary exited 2"

    # Symlinked active-project.json pointer must be refused
    real_ptr = tmp_path / "real_ptr.json"
    real_ptr.write_text(json.dumps({"project_root": str(ws)}), encoding="utf-8")
    sym_ptr = tmp_path / "sym_ptr.json"
    sym_ptr.symlink_to(real_ptr)
    assert dash_mod.read_active_project_pointer(tmp_path, pointer_path=sym_ptr) is None

    # dashboard.html must guard modifier keys on shortcuts & use real artifact/retro fields
    tmpl = (REPO_ROOT / "tools" / "pkde" / "site_templates" / "dashboard.html").read_text(
        encoding="utf-8"
    )
    assert "if (e.ctrlKey || e.metaKey || e.altKey) return;" in tmpl
    assert "a.sha256" not in tmpl
    assert "r.updated_at" not in tmpl


def test_doctor_binary_help_cache_invalidates_on_mtime_change(tmp_path: Path) -> None:
    script = tmp_path / "fakebin"
    script.write_text("#!/bin/sh\necho version-1\n", encoding="utf-8")
    script.chmod(0o755)
    out1 = doctor_mod._probe_binary_help(str(script))
    assert out1[0] == 0 and "version-1" in out1[1]

    script.write_text("#!/bin/sh\necho version-2\n", encoding="utf-8")
    st = script.stat()
    os.utime(script, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    out2 = doctor_mod._probe_binary_help(str(script))
    assert out2[0] == 0 and "version-2" in out2[1]


def test_site_export_skips_self_output_inside_site_dir(tmp_path: Path) -> None:
    ws = _init_ws(tmp_path)
    site_dir = ws / "_site"
    (site_dir / "assets").mkdir(parents=True)
    (site_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    (site_dir / "assets" / "app.js").write_text("console.log(1);", encoding="utf-8")
    out_zip = site_dir / "bundle.zip"

    runner = CliRunner()
    res = runner.invoke(
        cli,
        [
            "--project",
            str(ws),
            "site",
            "export",
            "--site-dir",
            str(site_dir),
            "--output",
            str(out_zip),
        ],
    )
    assert res.exit_code == 0, res.output
    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
    assert "index.html" in names
    assert "assets/app.js" in names
    assert "bundle.zip" not in names


def test_sync_skills_resolves_registry_cli_from_env_dynamically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_REGISTRY_CLI", "/custom/bin/reg-cli")
    assert sync_mod._registry_cli_bin() == "/custom/bin/reg-cli"
