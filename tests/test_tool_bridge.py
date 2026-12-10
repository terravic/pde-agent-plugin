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

"""Tests for the Portable Tool Bridge (`pkde_plugin/tool_bridge.py`) and MCP Server."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import pkde_plugin
from pkde.core import controlstore
from pkde.core.env import CLI_VERSION
from pkde.core.provenance import sha256_file
from pkde_plugin import mcp_server, tool_bridge
from pkde_plugin.mcp_server import mcp
from pkde_plugin.tool_bridge import (
    pkde_dispatch_workorder,
    pkde_exec,
    pkde_manage_cohort,
    pkde_render_dashboard,
    pkde_validate_and_gate,
)


def test_pkde_exec_doctor(tmp_path: Path) -> None:
    ws = tmp_path / "ws-doctor"
    res = pkde_exec("doctor --json", project_dir=str(ws))
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert isinstance(res["data"], dict)
    assert (ws / "dashboard.html").is_file()


def test_workorder_lifecycle_correction_loop_and_lease_release(tmp_path: Path) -> None:
    ws = tmp_path / "ws-lifecycle"

    # 1. Dispatch Work Order with af3 resource lease
    dispatch = pkde_dispatch_workorder(
        {
            "decision_question": "Assess target genetics for BRAF.",
            "requested_role": "computational-biologist",
            "stage": 1,
            "cycle": 1,
            "resource_class": "af3",
            "deliverables": {
                "layer_0_classes": ["pkde.genetics"],
                "layer_1": ["findings/computational-biology/braf-genetics.md"],
            },
        },
        project_dir=str(ws),
    )
    assert dispatch["ok"] is True
    assert dispatch["status"] == "DISPATCHED"
    wo_id = dispatch["work_order_id"]
    run_id = dispatch["run_id"]
    assert Path(dispatch["context_snapshot_path"]).is_file()
    assert Path(dispatch["lease_path"]).is_file()

    # 2. Verify second dispatch requesting the same 'af3' lease is blocked with RESOURCE_BUSY
    busy = pkde_dispatch_workorder(
        {
            "decision_question": "Concurrent AF3 job should be blocked while lease is held.",
            "requested_role": "structural-biologist",
            "resource_class": "af3",
            "deliverables": {
                "layer_0_classes": ["structures"],
                "layer_1": ["findings/structural-biology/braf-af3.md"],
            },
        },
        project_dir=str(ws),
    )
    assert busy["ok"] is False
    assert busy["status"] == "RESOURCE_BUSY"

    # 3. Validate before deliverables exist -> triggers Cycle 1 CORRECTION_REQUIRED
    gate1 = pkde_validate_and_gate(wo_id, run_id, project_dir=str(ws))
    assert gate1["ok"] is False
    assert gate1["status"] == "CORRECTION_REQUIRED"
    assert gate1["retry_allowed"] is True
    assert gate1["correction_cycle"] == 1
    assert "deliverables_exist" in gate1["checks_failed"]
    assert f"CORRECTION REQUIRED {wo_id}" in gate1["correction_prompt"]

    # 4. Write valid Layer 0 artifact (.json + .meta.json + .analysis.json) and Layer 1 report
    raw_file = ws / "raw/genomics/BRAF.gnomad-constraint.json"
    raw_file.parent.mkdir(parents=True, exist_ok=True)
    raw_file.write_text(
        json.dumps({"gene": "BRAF", "constraint": {"pLI": 0.99}}, indent=2) + "\n",
        encoding="utf-8",
    )
    digest = sha256_file(raw_file)

    (ws / "raw/genomics/BRAF.gnomad-constraint.json.meta.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "record_type": "provenance",
                "command": "pkde genetics fetch BRAF --json",
                "cli_version": CLI_VERSION,
                "work_order_id": wo_id,
                "outputs": [
                    {
                        "path": "raw/genomics/BRAF.gnomad-constraint.json",
                        "sha256": digest,
                    }
                ],
                "mandatory_relays": [
                    {"code": "BRAF_PLI_HIGH", "detail": "Monitor WT BRAF."}
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (ws / "raw/genomics/BRAF.gnomad-constraint.json.analysis.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "record_type": "analysis",
                "source": "raw/genomics/BRAF.gnomad-constraint.json",
                "threshold_set": "genetics-v1",
                "work_order_id": wo_id,
                "verdict": "pass",
                "summary": "BRAF pLI is 0.99.",
                "mandatory_relays": [
                    {"code": "BRAF_PLI_HIGH", "detail": "Monitor WT BRAF."}
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    finding_file = ws / "findings/computational-biology/braf-genetics.md"
    finding_file.parent.mkdir(parents=True, exist_ok=True)
    finding_file.write_text(
        f"# BRAF Genetics ({wo_id}-r1)\n\n"
        "## Summary\n"
        "BRAF has pLI of 0.99 {source: raw/genomics/BRAF.gnomad-constraint.json $.constraint.pLI}.\n\n"
        "## Key Findings\n"
        "- **Relay: `BRAF_PLI_HIGH`** -- Addressed.\n\n"
        "## Verdict\nPASS\n\n"
        "## Evidence\n- [BRAF JSON](../../raw/genomics/BRAF.gnomad-constraint.json)\n\n"
        "## Implications\nProceed.\n",
        encoding="utf-8",
    )

    # 5. Re-run validation -> PASSED and releases af3 lease
    gate2 = pkde_validate_and_gate(wo_id, run_id, project_dir=str(ws))
    assert gate2["ok"] is True
    assert gate2["status"] == "PASSED"
    assert gate2["ready_for_scientific_review"] is True
    assert "af3" in gate2["released_leases"]

    # 6. Render interactive dashboard
    dash = pkde_render_dashboard(project_dir=str(ws))
    assert dash["ok"] is True
    assert Path(dash["output_path"]).is_file()


def test_data_integrity_failure_halts_without_retry(tmp_path: Path) -> None:
    ws = tmp_path / "ws-integrity"
    dispatch = pkde_dispatch_workorder(
        {
            "decision_question": "Verify data integrity halt on mismatched source claim.",
            "requested_role": "computational-biologist",
            "deliverables": {
                "layer_0_classes": ["pkde.genetics"],
                "layer_1": ["findings/computational-biology/bad-claim.md"],
            },
        },
        project_dir=str(ws),
    )
    wo_id = dispatch["work_order_id"]
    run_id = dispatch["run_id"]

    raw_file = ws / "raw/genomics/TP53.gnomad-constraint.json"
    raw_file.parent.mkdir(parents=True, exist_ok=True)
    raw_file.write_text(
        json.dumps({"gene": "TP53", "constraint": {"pLI": 0.95}}, indent=2) + "\n",
        encoding="utf-8",
    )
    digest = sha256_file(raw_file)
    (ws / "raw/genomics/TP53.gnomad-constraint.json.meta.json").write_text(
        json.dumps(
            {
                "record_type": "provenance",
                "cli_version": CLI_VERSION,
                "work_order_id": wo_id,
                "outputs": [
                    {
                        "path": "raw/genomics/TP53.gnomad-constraint.json",
                        "sha256": digest,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (ws / "raw/genomics/TP53.gnomad-constraint.json.analysis.json").write_text(
        json.dumps(
            {
                "record_type": "analysis",
                "source": "raw/genomics/TP53.gnomad-constraint.json",
                "threshold_set": "genetics-v1",
                "work_order_id": wo_id,
            }
        ),
        encoding="utf-8",
    )

    # Claim pLI is 0.12 when actual JSON has 0.95 -> triggers source_tags_resolve DATA_INTEGRITY failure
    finding = ws / "findings/computational-biology/bad-claim.md"
    finding.parent.mkdir(parents=True, exist_ok=True)
    finding.write_text(
        f"# TP53 ({wo_id}-r1)\n\n"
        "## Summary\n"
        "Claimed pLI is 0.12 {source: raw/genomics/TP53.gnomad-constraint.json $.constraint.pLI}.\n\n"
        "## Key Findings\n- Mismatched number.\n\n"
        "## Implications\nHalt.\n",
        encoding="utf-8",
    )

    gate = pkde_validate_and_gate(wo_id, run_id, project_dir=str(ws))
    assert gate["ok"] is False
    assert gate["status"] == "DATA_INTEGRITY_FAILURE"
    assert gate["retry_allowed"] is False
    assert "source_tags_resolve" in gate["checks_failed"]


async def test_mcp_server_exposes_all_8_tools_with_complete_boolean_annotations() -> None:
    assert mcp.name == "pkde-engine"
    tools = await mcp.list_tools()
    by_name = {t.name: t for t in tools}

    expected_hints = {
        "pkde_bootstrap_session": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "pkde_exec": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "pkde_dispatch_workorder": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "pkde_dispatch_cohort": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "pkde_manage_cohort": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "pkde_log_agent_message": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "pkde_validate_and_gate": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "pkde_render_dashboard": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    }

    assert set(by_name.keys()) == set(expected_hints.keys())

    for tool_name, expected in expected_hints.items():
        tool = by_name[tool_name]
        assert tool.annotations is not None, f"{tool_name} is missing ToolAnnotations"
        dumped = tool.annotations.model_dump(by_alias=True, exclude_none=True)
        for hint_key, expected_val in expected.items():
            assert hint_key in dumped, f"{tool_name} missing {hint_key}"
            assert isinstance(dumped[hint_key], bool), f"{tool_name}.{hint_key} must be bool"
            assert dumped[hint_key] is expected_val, (
                f"{tool_name}.{hint_key} expected {expected_val}, got {dumped[hint_key]}"
            )


def test_cli_workorder_dispatch_and_validate_gate(tmp_path: Path) -> None:
    """Verify workorder dispatch and validate-and-gate execute natively via ./bin/pkde CLI."""
    ws = tmp_path / "ws-cli-dispatch"
    spec_json = json.dumps(
        {
            "decision_question": "Assess target genetics for BRAF via CLI dispatch.",
            "requested_role": "computational-biologist",
            "stage": 1,
            "cycle": 1,
            "deliverables": {
                "layer_0_classes": ["pkde.genetics"],
                "layer_1": ["findings/computational-biology/braf.md"],
            },
        }
    )
    res_dispatch = pkde_exec(
        f"workorder dispatch --spec {json.dumps(spec_json)} --json",
        project_dir=str(ws),
        auto_refresh_dashboard=False,
    )
    assert res_dispatch["ok"] is True
    data = res_dispatch["data"]
    assert isinstance(data, dict)
    assert data["status"] == "DISPATCHED"
    wo_id = data["work_order_id"]
    run_id = data["run_id"]

    res_gate = pkde_exec(
        f"workorder validate-and-gate {wo_id} --run-id {run_id} --json",
        project_dir=str(ws),
        auto_refresh_dashboard=False,
    )
    gate_data = res_gate["data"]
    assert isinstance(gate_data, dict)
    assert gate_data["status"] == "CORRECTION_REQUIRED"
    assert gate_data["work_order_id"] == wo_id


def test_hermetic_pythonpath_isolation(tmp_path: Path) -> None:
    """Verify bin/env.sh, bin/pkde, and _build_env isolate from incompatible host PYTHONPATH."""
    import os
    import subprocess
    from unittest.mock import patch
    from pkde_plugin.tool_bridge import REPO_ROOT, _build_env

    poison_dir = tmp_path / "poison_site_packages"
    poison_numpy = poison_dir / "numpy"
    poison_numpy.mkdir(parents=True, exist_ok=True)
    (poison_numpy / "__init__.py").write_text(
        "raise ModuleNotFoundError(\"No module named 'numpy._core._multiarray_umath'\")\n",
        encoding="utf-8",
    )

    with patch.dict(os.environ, {"PYTHONPATH": str(poison_dir), "PKDE_OFFLINE": "1"}):
        built_env = _build_env(tmp_path / "ws")
        assert str(poison_dir) not in built_env["PYTHONPATH"].split(os.pathsep)
        assert built_env["PKDE_TOOLS_HOME"] == str(REPO_ROOT / "tools")

        if sys.platform != "win32":
            proc = subprocess.run(
                [str(REPO_ROOT / "bin" / "pkde"), "doctor", "--json"],
                cwd=str(REPO_ROOT),
                env={**os.environ, "PYTHONPATH": str(poison_dir), "PKDE_OFFLINE": "1"},
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert proc.returncode == 0, f"Doctor failed under poisoned PYTHONPATH: {proc.stderr}"
            payload = json.loads(proc.stdout)
            assert payload["ok"] is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell wrapper")
def test_doctor_offline_degraded_mode(tmp_path: Path) -> None:
    """Verify pkde doctor reports execution_mode='degraded_offline' when outbound network is unavailable."""
    import os
    import subprocess
    from pkde_plugin.tool_bridge import REPO_ROOT

    env = {
        **os.environ,
        "PKDE_OFFLINE": "1",
        "PKDE_PROJECT": str(tmp_path / "ws-offline"),
    }
    subprocess.run(
        [str(REPO_ROOT / "bin" / "pkde"), "init", str(tmp_path / "ws-offline")],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    proc_json = subprocess.run(
        [str(REPO_ROOT / "bin" / "pkde"), "doctor", "--json"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_json.returncode == 0
    doc = json.loads(proc_json.stdout)
    assert doc["execution_mode"] == "degraded_offline"
    assert doc["network_reachable"] is False

    proc_txt = subprocess.run(
        [str(REPO_ROOT / "bin" / "pkde"), "doctor"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_txt.returncode == 0
    assert "DEGRADED (LOCAL-ONLY SANDBOX)" in proc_txt.stdout
    assert "ENVIRONMENT_BLOCKED" in proc_txt.stdout


def test_cross_platform_env_drift_and_missing_libraries_do_not_block_or_hang(
    tmp_path: Path,
) -> None:
    """Verify pkde CLI and doctor work when optional packages are missing or OS/arch differs (e.g. macOS arm64)."""
    import os
    import subprocess
    import sys
    from pkde_plugin.tool_bridge import REPO_ROOT

    ws = tmp_path / "ws-cross-platform"
    script = """
import sys
import platform

# Simulate missing optional packages (numpy, yaml, jinja2, mistune, scipy, sklearn, meeko)
for mod in ("numpy", "yaml", "jinja2", "mistune", "scipy", "sklearn", "meeko"):
    sys.modules[mod] = None

# Simulate running on macOS ARM64 (darwin-arm64) so envstamp detects platform drift
platform.machine = lambda: "arm64"
platform.system = lambda: "Darwin"

from pkde.cli import cli
from click.testing import CliRunner

runner = CliRunner()
res_init = runner.invoke(cli, ["init", sys.argv[1]])
assert res_init.exit_code == 0, res_init.output

res_doc = runner.invoke(cli, ["--project", sys.argv[1], "doctor", "--json"])
assert res_doc.exit_code == 0, res_doc.output
import json
data = json.loads(res_doc.output)
assert data["ok"] is True
assert data["execution_mode"] != "blocked"
checks_by_name = {c["name"]: c for c in data["checks"]}
assert checks_by_name["environment stamp"]["status"] == "warn"
assert checks_by_name["environment stamp"]["kind"] == "housekeeping"
assert checks_by_name["package numpy"]["status"] == "warn"
assert checks_by_name["package numpy"]["kind"] == "capability"

# Verify --strict promotes HOUSEKEEPING warnings (like environment stamp drift) to FAIL
res_strict = runner.invoke(cli, ["--project", sys.argv[1], "doctor", "--strict", "--json"])
assert res_strict.exit_code == 1
strict_data = json.loads(res_strict.output)
assert strict_data["ok"] is False

# Verify dashboard build works even with jinja2, mistune, and yaml missing
res_dash = runner.invoke(cli, ["--project", sys.argv[1], "dashboard", "build", "--standalone", "--json"])
assert res_dash.exit_code == 0, res_dash.output
"""
    env = {
        **os.environ,
        "PKDE_OFFLINE": "1",
        "PYTHONPATH": f"{REPO_ROOT}:{REPO_ROOT / 'tools'}:{REPO_ROOT / 'tools/vendor/hypex'}",
    }
    proc = subprocess.run(
        [sys.executable, "-c", script, str(ws)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"Cross-platform/missing-lib test failed:\n{proc.stderr}\n{proc.stdout}"
    assert (ws / "dashboard.html").is_file()


def test_stdlib_mcp_fallback_when_mcp_package_missing(tmp_path: Path) -> None:
    """Verify pkde_plugin.mcp_server falls back to stdlib JSON-RPC 2.0 server when mcp is not installed."""
    import os
    import subprocess
    import sys
    from pkde_plugin.tool_bridge import REPO_ROOT

    script = """
import sys
import json
for k in list(sys.modules):
    if k == "mcp" or k.startswith("mcp."):
        del sys.modules[k]
sys.modules["mcp"] = None
sys.modules["mcp.types"] = None
sys.modules["mcp.server"] = None
sys.modules["mcp.server.mcpserver"] = None
sys.modules["mcp.server.fastmcp"] = None

import importlib
import pkde_plugin.mcp_server as srv
importlib.reload(srv)

init_resp = srv.mcp.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
assert init_resp["result"]["serverInfo"]["name"] == "pkde-engine"

list_resp = srv.mcp.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
tool_names = {t["name"] for t in list_resp["result"]["tools"]}
assert "pkde_exec" in tool_names
assert "pkde_dispatch_workorder" in tool_names
assert "pkde_dispatch_cohort" in tool_names
assert "pkde_manage_cohort" in tool_names
assert len(tool_names) == 8
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        env={
            **os.environ,
            "PYTHONPATH": f"{REPO_ROOT}:{REPO_ROOT / 'tools'}:{REPO_ROOT / 'tools/vendor/hypex'}",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"Stdlib MCP fallback failed:\n{proc.stderr}"


def test_active_pointer_s006_confinement_in_bridge_and_env_sh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S-006: active-project.json pointing outside repo or non-dict JSON must be rejected."""
    fake_repo = tmp_path / "repo"
    (fake_repo / ".pkde-workspace").mkdir(parents=True)
    outside = tmp_path / "outside_evil"
    (outside / ".pkde").mkdir(parents=True)

    ptr = fake_repo / ".pkde-workspace" / "active-project.json"
    ptr.write_text(json.dumps({"project_root": str(outside)}), encoding="utf-8")

    monkeypatch.delenv("PKDE_DISABLE_ACTIVE_POINTER", raising=False)
    monkeypatch.setattr(tool_bridge, "REPO_ROOT", fake_repo)
    assert tool_bridge._resolve_active_pointer_workspace() is None

    # Non-dict JSON must also fail safely without crashing
    ptr.write_text('["not-a-dict"]', encoding="utf-8")
    assert tool_bridge._resolve_active_pointer_workspace() is None

    # Verify bin/env.sh also enforces S-006 repo confinement
    if sys.platform != "win32":
        (fake_repo / "bin").mkdir()
        shutil.copy2(tool_bridge.TOOLS_DIR.parent / "bin" / "env.sh", fake_repo / "bin" / "env.sh")
        ptr.write_text(json.dumps({"project_root": str(outside)}), encoding="utf-8")
        res = subprocess.run(
            ["bash", "-c", f'source "{fake_repo / "bin" / "env.sh"}"; printf "%s" "$PKDE_PROJECT"'],
            env={
                "PATH": os.environ.get("PATH", ""),
                "PKDE_PYTHON": sys.executable,
            },
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert Path(res.stdout).resolve() == (fake_repo / ".pkde-workspace" / "default-program").resolve()


def test_resource_class_traversal_rejected_and_corrupt_lease_tolerated(tmp_path: Path) -> None:
    """Unvalidated resource_class must not overwrite outside files or orphan WO/RUN records."""
    ws = tmp_path / "ws-lease-sec"
    outside_secret = tmp_path / "outside_secret.json"
    outside_secret.write_text(
        json.dumps({"state": "held", "work_order_id": "WO-999", "expires_at": "2000-01-01T00:00:00Z"}),
        encoding="utf-8",
    )

    bad = pkde_dispatch_workorder(
        {
            "requested_role": "structural-biologist",
            "decision_question": "Attempt traversal via resource_class",
            "resource_class": "../../../outside_secret",
            "deliverables": {
                "layer_0_classes": ["structures"],
                "layer_1": ["findings/structural-biology/test.md"],
            },
        },
        project_dir=str(ws),
    )
    assert bad["ok"] is False
    assert bad["status"] == "INVALID_SPEC"
    assert json.loads(outside_secret.read_text(encoding="utf-8"))["state"] == "held"
    assert controlstore.list_records(ws, "work-order") == []
    assert controlstore.list_records(ws, "run") == []

    # Corrupt lease file must not crash _renew_resource_leases_for_wo
    good = pkde_dispatch_workorder(
        {
            "requested_role": "structural-biologist",
            "decision_question": "Hold valid af3 lease",
            "resource_class": "af3",
            "deliverables": {
                "layer_0_classes": ["structures"],
                "layer_1": ["findings/structural-biology/valid.md"],
            },
        },
        project_dir=str(ws),
    )
    assert good["ok"] is True
    (ws / ".pkde" / "control" / "leases" / "corrupt.json").write_text("{corrupt", encoding="utf-8")
    renew = pkde_manage_cohort(
        action="renew_lease",
        work_order_id=good["work_order_id"],
        project_dir=str(ws),
    )
    assert renew["ok"] is True
    assert renew["status"] == "LEASE_RENEWED"


def test_fail_closed_cohort_action_gate_ids_and_spec_types(tmp_path: Path) -> None:
    """Unknown cohort actions, comma-only/blank WO IDs, and bad spec types must fail closed."""
    ws = tmp_path / "ws-fail-closed"
    bad_act = pkde_manage_cohort(action="typo_action", project_dir=str(ws))
    assert bad_act["ok"] is False
    assert bad_act["status"] == "INVALID_ACTION"

    comma_gate = pkde_validate_and_gate(",", project_dir=str(ws))
    assert comma_gate["ok"] is False
    assert comma_gate["status"] == "INVALID_WORK_ORDER_ID"

    blank_gate = pkde_validate_and_gate("   ", project_dir=str(ws))
    assert blank_gate["ok"] is False
    assert blank_gate["status"] == "INVALID_WORK_ORDER_ID"

    # Whitespace-padded WO ID strips cleanly rather than returning NOT_FOUND
    disp = pkde_dispatch_workorder(
        {
            "requested_role": "computational-biologist",
            "decision_question": "Check padded WO ID trimming",
            "deliverables": {
                "layer_0_classes": ["genomics"],
                "layer_1": ["findings/computational-biology/pad.md"],
            },
        },
        project_dir=str(ws),
    )
    assert disp["ok"] is True
    padded_gate = pkde_validate_and_gate(f"  {disp['work_order_id']}  ", project_dir=str(ws))
    assert padded_gate["status"] != "NOT_FOUND"
    assert padded_gate["work_order_id"] == disp["work_order_id"]

    # Bad spec types must return INVALID_SPEC instead of raising TypeError/ValueError
    base_spec = {
        "requested_role": "computational-biologist",
        "decision_question": "Validate spec types",
        "deliverables": {
            "layer_0_classes": ["genomics"],
            "layer_1": ["findings/computational-biology/x.md"],
        },
    }
    for bad_override in (
        {"stage": None},
        {"stage": "not-a-stage"},
        {"cycle": "abc"},
        {"cycle": 0},
        {"dependencies": "WO-001"},
        {"deliverables": {"layer_0_classes": ["genomics"], "layer_1": [""]}},
    ):
        res = pkde_dispatch_workorder({**base_spec, **bad_override}, project_dir=str(ws))
        assert res["ok"] is False, bad_override
        assert res["status"] == "INVALID_SPEC", (bad_override, res)


def test_build_env_exports_tools_home_and_clears_stale_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_build_env must export PKDE_TOOLS_HOME and never leak stale ambient PKDE_* attribution."""
    monkeypatch.setenv("PKDE_WORK_ORDER_ID", "WO-OLD")
    monkeypatch.setenv("PKDE_RUN_ID", "RUN-OLD")
    monkeypatch.setenv("PKDE_AGENT_ROLE", "medicinal-chemist")
    monkeypatch.setenv("PKDE_AGENT_SLUG", "pkde-medicinal-chemist-wo-old")

    env_new = tool_bridge._build_env(
        tmp_path / "ws",
        work_order_id="WO-NEW",
        agent_role="structural-biologist",
    )
    assert env_new["PKDE_TOOLS_HOME"] == str(tool_bridge.TOOLS_DIR)
    assert env_new["PKDE_WORK_ORDER_ID"] == "WO-NEW"
    assert env_new["PKDE_AGENT_ROLE"] == "structural-biologist"
    assert env_new["PKDE_AGENT_SLUG"] == "pkde-structural-biologist-wo-new"
    assert "PKDE_RUN_ID" not in env_new

    env_plain = tool_bridge._build_env(tmp_path / "ws")
    for var in ("PKDE_WORK_ORDER_ID", "PKDE_RUN_ID", "PKDE_AGENT_ROLE", "PKDE_AGENT_SLUG"):
        assert var not in env_plain


def test_pkde_exec_boundary_errors_and_leading_project_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invalid PKDE_PYTHON/PKDE_EXEC_TIMEOUT/quotes fail closed; leading --project reconciles workspace."""
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"

    # Unbalanced quotes
    bad_q = pkde_exec('doctor "--unterminated', project_dir=str(ws1), auto_refresh_dashboard=False)
    assert bad_q["ok"] is False and bad_q["exit_code"] == 2

    # Invalid PKDE_PYTHON fails closed naming PKDE_PYTHON
    monkeypatch.setenv("PKDE_PYTHON", "/nonexistent/python999")
    with pytest.raises(RuntimeError, match="PKDE_PYTHON"):
        tool_bridge._resolve_pkde_python()
    bad_py = pkde_exec("doctor --json", project_dir=str(ws1), auto_refresh_dashboard=False)
    assert bad_py["ok"] is False and "PKDE_PYTHON" in str(bad_py["error"])
    monkeypatch.delenv("PKDE_PYTHON", raising=False)

    # Invalid PKDE_EXEC_TIMEOUT values fail closed
    for bad_t in ("not-a-number", "0", "-5", "nan", "inf"):
        monkeypatch.setenv("PKDE_EXEC_TIMEOUT", bad_t)
        res_t = pkde_exec("doctor --json", project_dir=str(ws1), auto_refresh_dashboard=False)
        assert res_t["ok"] is False and "PKDE_EXEC_TIMEOUT" in str(res_t["error"])
    monkeypatch.delenv("PKDE_EXEC_TIMEOUT", raising=False)

    # Leading --project reconciles project_dir and dashboard refresh target
    res_proj = pkde_exec(
        ["--project", str(ws2), "doctor", "--json"],
        project_dir=str(ws1),
        auto_refresh_dashboard=True,
    )
    assert res_proj["ok"] is True
    assert Path(res_proj["project_dir"]).resolve() == ws2.resolve()
    assert (ws2 / "dashboard.html").is_file()


def test_mcp_bootstrap_session_honors_pkde_dashboard_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """mcp_server.pkde_bootstrap_session must default host=None so PKDE_DASHBOARD_HOST is honored."""
    captured: dict[str, object] = {}

    def _fake_bootstrap(project_root, **kwargs):
        captured.update(kwargs)
        return {"ok": True, "host": kwargs["host"], "project_dir": str(project_root)}

    monkeypatch.setenv("PKDE_DASHBOARD_HOST", "0.0.0.0")
    monkeypatch.setattr(tool_bridge, "bootstrap_prompt_session", _fake_bootstrap)
    res = mcp_server.pkde_bootstrap_session(
        prompt="Verify host env propagation",
        project_dir=str(tmp_path / "ws-host"),
        start_server=False,
    )
    assert res["ok"] is True
    assert captured["host"] == "0.0.0.0"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell launchers")
def test_shell_launchers_zsh_invalid_python_and_sibling_tools_bin() -> None:
    """Verify bin/env.sh fails closed on bad PKDE_PYTHON, works in zsh, and tools/bin/pkde + bin/prox work."""
    repo = tool_bridge.REPO_ROOT

    # 1. Invalid PKDE_PYTHON fails closed in bin/env.sh
    bad_env = subprocess.run(
        ["bash", "-c", f'PKDE_PYTHON=/nonexistent/python999 source "{repo / "bin" / "env.sh"}"'],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert bad_env.returncode != 0
    assert "PKDE_PYTHON" in bad_env.stderr

    # 2. zsh sourcing resolves PKDE_ROOT to repo root (not parent directory)
    if shutil.which("zsh"):
        zsh_res = subprocess.run(
            ["zsh", "-c", f'source "{repo / "bin" / "env.sh"}"; printf "%s" "$PKDE_ROOT"'],
            cwd=str(repo.parent),
            env={"PATH": os.environ.get("PATH", ""), "PKDE_DISABLE_ACTIVE_POINTER": "1"},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert zsh_res.returncode == 0, zsh_res.stderr
        assert Path(zsh_res.stdout).resolve() == repo.resolve()

    # 3. tools/bin/pkde runs cleanly
    tb_pkde = subprocess.run(
        [str(repo / "tools" / "bin" / "pkde"), "--version"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert tb_pkde.returncode == 0, tb_pkde.stderr
    assert "pkde" in tb_pkde.stdout.lower()

    # 4. bin/prox shows prog_name 'prox' and fails closed on bad PKDE_PYTHON
    prox_help = subprocess.run(
        [str(repo / "bin" / "prox"), "--help"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert prox_help.returncode == 0, prox_help.stderr
    assert "Usage: prox" in prox_help.stdout

    prox_bad = subprocess.run(
        [str(repo / "bin" / "prox"), "--help"],
        env={**os.environ, "PKDE_PYTHON": "/nonexistent/python999"},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert prox_bad.returncode != 0
    assert "PKDE_PYTHON" in prox_bad.stderr


def test_pkde_plugin_exports_all_8_bridge_functions() -> None:
    expected = {
        "pkde_bootstrap_session",
        "pkde_exec",
        "pkde_dispatch_workorder",
        "pkde_dispatch_cohort",
        "pkde_manage_cohort",
        "pkde_log_agent_message",
        "pkde_validate_and_gate",
        "pkde_render_dashboard",
    }
    assert set(pkde_plugin.__all__) == expected
    for name in expected:
        assert callable(getattr(pkde_plugin, name))




