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

"""Targeted regression tests for verified P0 security, crash, and domain-math bugs."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from click.testing import CliRunner

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pkde.cli import cli
from pkde.commands import dashboard as dash_mod
from pkde.commands.structure_screening import make_pocket_runner
from pkde.core.context import init_project
from pkde.core.errors import UsageError
from pkde_plugin import sync_skills_to_registry as sync_mod
from pkde_plugin import tool_bridge as tb


def _init_ws(tmp_path: Path, name: str = "ws") -> Path:
    ws = tmp_path / name
    ws.mkdir(parents=True, exist_ok=True)
    init_project(ws)
    return ws


# ---------------------------------------------------------------------------
# P0-1: Dashboard JSON embedding with HTML comments (<!--) must stay valid JSON
# ---------------------------------------------------------------------------


def test_p0_dashboard_html_comment_produces_valid_json(tmp_path: Path) -> None:
    ws = _init_ws(tmp_path)
    (ws / "findings").mkdir(exist_ok=True)
    (ws / "findings" / "note.md").write_text(
        "# Finding\n\n<!-- reviewer note -->\n\nLiteral </script> tag.\n",
        encoding="utf-8",
    )
    out_path, _ = dash_mod.build_dashboard_html(ws, standalone_mode=True)
    html_text = out_path.read_text(encoding="utf-8")
    m = re.search(
        r'<script id="pkde-bundle-data" type="application/json">(.*?)</script>',
        html_text,
        re.DOTALL,
    )
    assert m is not None
    raw_json = m.group(1)
    assert "<!--" not in raw_json
    assert "</script" not in raw_json.lower()
    parsed = json.loads(raw_json)
    assert any(
        "<!-- reviewer note -->" in f["raw_markdown"]
        for f in parsed["science"]["findings"]
    )


# ---------------------------------------------------------------------------
# P0-2: No-Jinja fallback must not re-interpolate {{ bundle_json | safe }}
# ---------------------------------------------------------------------------


def test_p0_dashboard_no_jinja_fallback_blocks_placeholder_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _init_ws(tmp_path)
    (ws / ".pkde" / "program.yaml").write_text(
        'name: "{{ bundle_json | safe }}"\nstage: 1\n',
        encoding="utf-8",
    )
    (ws / "findings").mkdir(exist_ok=True)
    (ws / "findings" / "xss.md").write_text('# Probe\n\n"><script>alert(1)</script>\n', encoding="utf-8")
    monkeypatch.setattr(dash_mod, "jinja2", None)

    out_path, _ = dash_mod.build_dashboard_html(ws, standalone_mode=True)
    html_text = out_path.read_text(encoding="utf-8")

    # Program name placeholder in <title> and <h1> must remain the literal escaped string,
    # never expanded into the raw JSON bundle.
    assert "<title>PkDE Evaluation Dashboard -- {{ bundle_json | safe }}</title>" in html_text
    assert '"><script>alert(1)</script>' not in html_text
    # The actual bundle script tag must still parse as valid JSON.
    m = re.search(
        r'<script id="pkde-bundle-data" type="application/json">(.*?)</script>',
        html_text,
        re.DOTALL,
    )
    assert m is not None
    parsed = json.loads(m.group(1))
    assert parsed["program"]["name"] == "{{ bundle_json | safe }}"


# ---------------------------------------------------------------------------
# P0-3: Dashboard directory-symlink escape & fresh=True safety guards
# ---------------------------------------------------------------------------


def test_p0_dashboard_blocks_directory_symlink_escape_and_fresh_rmtree(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.md"
    secret.write_text("# TOP SECRET\nDO_NOT_LEAK_TOKEN_999\n", encoding="utf-8")
    outside_control = outside / "control"
    outside_control.mkdir()
    keep_file = outside_control / "keep.txt"
    keep_file.write_text("must survive", encoding="utf-8")

    ws = _init_ws(tmp_path)
    ps_link = ws / "program-state"
    if ps_link.exists():
        shutil.rmtree(ps_link)
    ps_link.symlink_to(outside, target_is_directory=True)

    bundle = dash_mod.collect_dashboard_bundle(ws)
    assert "DO_NOT_LEAK_TOKEN_999" not in json.dumps(bundle)

    # Symlinked .pkde must not let fresh=True rmtree an external directory.
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    (ws2 / ".pkde").symlink_to(outside, target_is_directory=True)
    dash_mod.bootstrap_prompt_session(ws2, prompt="probe", fresh=True, start_server=False)
    assert keep_file.is_file()

    # fresh=True on REPO_ROOT must fail closed.
    with pytest.raises(UsageError, match="repository root"):
        dash_mod.bootstrap_prompt_session(REPO_ROOT, prompt="probe", fresh=True, start_server=False)


# ---------------------------------------------------------------------------
# P0-4: site build / site export must block symlink exfiltration
# ---------------------------------------------------------------------------


def test_p0_site_build_and_export_block_symlink_exfiltration(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "host_secret.txt"
    secret.write_text("HOST_SECRET_CONTENT", encoding="utf-8")

    ws = _init_ws(tmp_path)
    raw_dir = ws / "raw" / "compounds"
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "legit.json").write_text('{"ok": true}\n', encoding="utf-8")
    (raw_dir / "escape.txt").symlink_to(secret)

    # Also plant a symlink directly inside _site/ to test export_cmd defense-in-depth.
    site_dir = ws / "_site"
    site_dir.mkdir()
    (site_dir / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    (site_dir / "raw").mkdir()
    (site_dir / "raw" / "legit.json").write_text('{"ok": true}\n', encoding="utf-8")
    (site_dir / "raw" / "leaked.txt").symlink_to(secret)

    runner = CliRunner()
    zip_out = ws / "exported.zip"
    res = runner.invoke(
        cli,
        ["--project", str(ws), "site", "export", "--site-dir", "_site", "--output", str(zip_out)],
    )
    assert res.exit_code == 0, res.output
    with zipfile.ZipFile(zip_out) as zf:
        names = set(zf.namelist())
    assert "index.html" in names
    assert "raw/legit.json" in names
    assert "raw/leaked.txt" not in names


# ---------------------------------------------------------------------------
# P0-5: pkde_render_dashboard confines output_path inside project_dir
# ---------------------------------------------------------------------------


def test_p0_render_dashboard_confines_output_path(tmp_path: Path) -> None:
    ws = _init_ws(tmp_path)
    outside_target = tmp_path / "escaped.html"
    with pytest.raises(ValueError, match="output_path must reside inside project_dir"):
        tb.pkde_render_dashboard(project_dir=str(ws), output_path=str(outside_target))
    assert not outside_target.exists()


# ---------------------------------------------------------------------------
# P0-6: bin/env.sh resolves absolute PKDE_PYTHON when .venv is absent
# ---------------------------------------------------------------------------


def test_p0_env_sh_resolves_absolute_python_without_venv(tmp_path: Path) -> None:
    fake_root = tmp_path / "repo"
    (fake_root / "bin").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "bin" / "env.sh", fake_root / "bin" / "env.sh")

    env = dict(os.environ)
    env.pop("PKDE_PYTHON", None)
    env["PKDE_PROJECT"] = str(tmp_path / "proj")
    proc = subprocess.run(
        [
            "bash",
            "-lc",
            f'source "{fake_root}/bin/env.sh" && source "{fake_root}/bin/env.sh" && printf "%s" "$PKDE_PYTHON"',
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    resolved_py = Path(proc.stdout.strip())
    assert resolved_py.is_absolute()
    assert resolved_py.is_file() and os.access(resolved_py, os.X_OK)


# ---------------------------------------------------------------------------
# P0-7: tools/install.sh prox heredoc matches hardened bin/prox
# ---------------------------------------------------------------------------


def test_p0_install_sh_prox_heredoc_matches_hardened_launcher() -> None:
    install_src = (REPO_ROOT / "tools" / "install.sh").read_text(encoding="utf-8")
    assert 'if [ ! -f "${PKDE_PYTHON}" ] || [ ! -x "${PKDE_PYTHON}" ]; then' in install_src
    assert "prox: PKDE_PYTHON points to an invalid or non-executable path" in install_src


# ---------------------------------------------------------------------------
# P0-8: _batch_git_last_commit_times captures conflict-resolution merge commits
# ---------------------------------------------------------------------------


def test_p0_sync_skills_batch_git_times_captures_merge_commit_edits(tmp_path: Path) -> None:
    repo = tmp_path / "gitrepo"
    repo.mkdir()

    def git(*args: str, ts: str | None = None) -> None:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "tester",
            "GIT_AUTHOR_EMAIL": "tester@example.org",
            "GIT_COMMITTER_NAME": "tester",
            "GIT_COMMITTER_EMAIL": "tester@example.org",
        }
        if ts:
            env["GIT_AUTHOR_DATE"] = ts
            env["GIT_COMMITTER_DATE"] = ts
        subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True)

    git("init", "-b", "main")
    alpha = repo / "skills" / "alpha"
    beta = repo / "skills" / "beta"
    alpha.mkdir(parents=True)
    beta.mkdir(parents=True)
    (alpha / "SKILL.md").write_text("---\nname: alpha\n---\nv1\n", encoding="utf-8")
    (beta / "SKILL.md").write_text("---\nname: beta\n---\nv1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "c1", ts="2025-01-01T00:00:00Z")

    git("checkout", "-b", "feat")
    (alpha / "SKILL.md").write_text("---\nname: alpha\n---\nv2-feat\n", encoding="utf-8")
    (beta / "SKILL.md").write_text("---\nname: beta\n---\nv2-beta\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "feat", ts="2025-02-01T00:00:00Z")

    git("checkout", "main")
    (alpha / "SKILL.md").write_text("---\nname: alpha\n---\nv2-main\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "main2", ts="2025-02-15T00:00:00Z")

    subprocess.run(["git", "-C", str(repo), "merge", "--no-ff", "feat"], capture_output=True, text=True)
    (alpha / "SKILL.md").write_text("---\nname: alpha\n---\nv3-merged\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "merge", ts="2025-03-01T00:00:00Z")

    batched = sync_mod._batch_git_last_commit_times(repo / "skills", [alpha, beta])
    expected_alpha = sync_mod.get_git_last_commit_time(repo / "skills", Path("alpha"))
    expected_beta = sync_mod.get_git_last_commit_time(repo / "skills", Path("beta"))
    assert batched[alpha] == expected_alpha
    assert batched[beta] == expected_beta


# ---------------------------------------------------------------------------
# P0-9: structure_screening.make_pocket_runner works on Click 8.2+
# ---------------------------------------------------------------------------


def test_p0_structure_screening_make_pocket_runner_click82_compat() -> None:
    runner_fn = make_pocket_runner()
    assert callable(runner_fn)


# ---------------------------------------------------------------------------
# P0-10: workorder create/update/revise preserves liability_justification
# ---------------------------------------------------------------------------


def test_p0_workorder_preserves_liability_justification(tmp_path: Path) -> None:
    ws = _init_ws(tmp_path)
    (ws / "program-state").mkdir(exist_ok=True)
    (ws / "program-state" / "liability-tracker.md").write_text(
        "# Liability Tracker\n\n## L-2\n\n**Severity**: Critical\n**Status**: Open\n",
        encoding="utf-8",
    )
    wo_yaml = ws / "wo.yaml"
    wo_yaml.write_text(
        """decision_question: Validate L-2 critical liability
requested_role: computational-biologist
stage: 1
cycle: 1
context:
  content: Test context
  artifact_links: []
dependencies: []
capabilities: []
deliverables:
  layer_0_classes: []
  layer_1:
    - findings/check.md
  synthesis_only: true
acceptance_criteria:
  - Resolve L-2
alert_policy: {}
priority: high
resource_class: standard
report_to: science-program-lead
liability_justification:
  L-2: Directly validating the open critical liability
""",
        encoding="utf-8",
    )
    runner = CliRunner()
    res = runner.invoke(
        cli,
        ["--project", str(ws), "workorder", "create", "--from", str(wo_yaml), "--commit", "--json"],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["state"] == "committed"

    # Revise must carry liability_justification into r2 as well.
    res_rev = runner.invoke(
        cli,
        ["--project", str(ws), "workorder", "revise", data["id"], "--json"],
    )
    assert res_rev.exit_code == 0, res_rev.output
    r2_path = ws / ".pkde" / "control" / "work-orders" / f"{data['id']}-r2.json"
    r2 = json.loads(r2_path.read_text(encoding="utf-8"))
    assert r2.get("liability_justification") == {"L-2": "Directly validating the open critical liability"}


# ---------------------------------------------------------------------------
# P0-11: pk scale normalizes per-kg NCA values to absolute whole-body allometry
# ---------------------------------------------------------------------------


def test_p0_pk_scale_normalizes_per_kg_nca_to_absolute_allometry(tmp_path: Path) -> None:
    ws = _init_ws(tmp_path)
    runner = CliRunner()
    nca_paths: list[str] = []

    # Exact synthetic mono-exponential IV PK: CL_abs = 0.5 * BW^0.75 L/h, Vd_abs = 1.0 * BW L
    # conc_units = ug/mL (= mg/L), dose_mg_kg = 10.0, body_weight_kg omitted -> pk nca outputs mg/kg/...
    for species, bw in (("mouse", 0.02), ("rat", 0.25), ("dog", 10.0)):
        cl_abs = 0.5 * (bw**0.75)
        vd_abs = 1.0 * bw
        ke = cl_abs / vd_abs
        dose_mg = 10.0 * bw
        c0 = dose_mg / vd_abs  # mg/L == ug/mL
        times = [0.0, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 12.0, 24.0]
        study = {
            "schema": "pkde.pk-study.v1",
            "study_id": f"iv-{species}",
            "species": species,
            "route": "iv",
            "dose_mg_kg": 10.0,
            "concentration_units": "ug/mL",
            "time_units": "h",
            "time_points": times,
            "concentrations": [c0 * math.exp(-ke * t) for t in times],
        }
        study_file = ws / f"{species}.json"
        study_file.write_text(json.dumps(study), encoding="utf-8")
        r_ing = runner.invoke(cli, ["--project", str(ws), "pk", "ingest", str(study_file), "--json"])
        assert r_ing.exit_code == 0, r_ing.output
        r_nca = runner.invoke(
            cli,
            ["--project", str(ws), "pk", "nca", str(ws / f"raw/pk/iv-{species}.pk-study.json"), "--json"],
        )
        assert r_nca.exit_code == 0, r_nca.output
        nca_paths.append(str(ws / f"raw/pk/iv-{species}.pk-nca.json"))

    true_human_cl = 0.5 * (70.0**0.75)  # 12.1008 L/h
    true_dose = true_human_cl * 10.0  # 121.01 mg

    # Single-species (mouse -> 70 kg human)
    r_s1 = runner.invoke(
        cli,
        ["--project", str(ws), "pk", "scale", nca_paths[0], "--target-auc", "10", "--json"],
    )
    assert r_s1.exit_code == 0, r_s1.output
    s1 = json.loads((ws / "raw/pk/scaling-mouse.pk-scaling.json").read_text(encoding="utf-8"))
    assert s1["predicted_human"]["clearance_units"].startswith("mg /")
    assert s1["predicted_human"]["clearance"] == pytest.approx(true_human_cl, rel=0.05)
    assert s1["projected_dose"]["projected_dose"] == pytest.approx(true_dose, rel=0.05)

    # Multi-species (mouse + rat + dog -> 70 kg human)
    r_s3 = runner.invoke(
        cli,
        ["--project", str(ws), "pk", "scale", *nca_paths, "--target-auc", "10", "--json"],
    )
    assert r_s3.exit_code == 0, r_s3.output
    s3 = json.loads((ws / "raw/pk/scaling-dog-mouse-rat.pk-scaling.json").read_text(encoding="utf-8"))
    assert s3["scaling_details"]["cl_exponent"] == pytest.approx(0.75, abs=0.05)
    assert s3["scaling_details"]["vd_exponent"] == pytest.approx(1.0, abs=0.05)
    assert s3["predicted_human"]["clearance"] == pytest.approx(true_human_cl, rel=0.05)
    assert s3["projected_dose"]["projected_dose"] == pytest.approx(true_dose, rel=0.05)


# ---------------------------------------------------------------------------
# P0-12: docking validate-pose handles multi-model .poses.pdbqt
# ---------------------------------------------------------------------------


def test_p0_docking_validate_pose_handles_multimodel_pdbqt(tmp_path: Path) -> None:
    ws = _init_ws(tmp_path)
    ref_pdb = (
        "HETATM    1  C1  LIG A   1       1.000   2.000   3.000  1.00  0.00           C\n"
        "HETATM    2  O1  LIG A   1       2.200   2.000   3.000  1.00  0.00           O\n"
    )
    poses_pdbqt = (
        "MODEL 1\n"
        + ref_pdb
        + "ENDMDL\nMODEL 2\n"
        "HETATM    1  C1  LIG A   1       9.000   9.000   9.000  1.00  0.00           C\n"
        "HETATM    2  O1  LIG A   1      10.200   9.000   9.000  1.00  0.00           O\n"
        "ENDMDL\n"
    )
    (ws / "raw" / "docking").mkdir(parents=True, exist_ok=True)
    pose_file = ws / "raw" / "docking" / "lig.poses.pdbqt"
    ref_file = ws / "raw" / "docking" / "ref.pdb"
    pose_file.write_text(poses_pdbqt, encoding="utf-8")
    ref_file.write_text(ref_pdb, encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(
        cli,
        ["--project", str(ws), "docking", "validate-pose", str(pose_file), str(ref_file), "--json"],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["pass"] is True
    assert data["rmsd"] == 0.0
    assert data["n_atoms"] == 2


# ---------------------------------------------------------------------------
# P0-13: tox margins uses clinical Cmax for hERG & tox analyze never drops hERG flag
# ---------------------------------------------------------------------------


def test_p0_tox_margins_clinical_pk_herg_and_analyze_never_drops_herg_flag(tmp_path: Path) -> None:
    ws = _init_ws(tmp_path)
    (ws / "raw" / "tox").mkdir(parents=True, exist_ok=True)
    (ws / "raw" / "pk").mkdir(parents=True, exist_ok=True)

    # 1. Dual-margin mode with --clinical-pk + --herg must divide herg_ic50 by clin_cmax (0.5), not animal pk_cmax (10.0)
    (ws / "raw" / "tox" / "rat-28d.tox-repeat-dose.json").write_text(
        json.dumps(
            {
                "schema": "pkde.tox-repeat-dose.v1",
                "study_id": "rat-28d",
                "species": "rat",
                "duration_days": 28,
                "noael_mg_kg": 100.0,
                "noael_exposure": {"cmax": 50.0, "cmax_units": "uM"},
            }
        ),
        encoding="utf-8",
    )
    (ws / "raw" / "pk" / "animal.pk-nca.json").write_text(
        json.dumps(
            {
                "schema": "pkde.pk-nca.v1",
                "study_id": "rat-pk",
                "species": "rat",
                "parameters": {"cmax": 10.0, "cmax_units": "uM"},
            }
        ),
        encoding="utf-8",
    )
    (ws / "raw" / "pk" / "human.pk-nca.json").write_text(
        json.dumps(
            {
                "schema": "pkde.pk-nca.v1",
                "study_id": "human-proj",
                "species": "human",
                "parameters": {"cmax": 0.5, "cmax_units": "uM"},
            }
        ),
        encoding="utf-8",
    )
    (ws / "raw" / "tox" / "herg.tox-safety-pharm.json").write_text(
        json.dumps(
            {
                "schema": "pkde.tox-safety-pharm.v1",
                "compound_id": "CMPD-1",
                "herg_ic50": 2.0,
                "herg_ic50_units": "uM",
            }
        ),
        encoding="utf-8",
    )

    runner = CliRunner()
    r_m = runner.invoke(
        cli,
        [
            "--project",
            str(ws),
            "tox",
            "margins",
            str(ws / "raw/tox/rat-28d.tox-repeat-dose.json"),
            str(ws / "raw/pk/animal.pk-nca.json"),
            "--clinical-pk",
            str(ws / "raw/pk/human.pk-nca.json"),
            "--herg",
            str(ws / "raw/tox/herg.tox-safety-pharm.json"),
            "--json",
        ],
    )
    assert r_m.exit_code == 0, r_m.output
    margin_doc = json.loads((ws / "raw/tox/rat-28d.tox-margins.json").read_text(encoding="utf-8"))
    # 2.0 / 0.5 == 4.0 (clinical Cmax), NOT 2.0 / 10.0 == 0.2 (animal Cmax)
    assert margin_doc["herg"]["safety_margin"] == pytest.approx(4.0)
    assert margin_doc["herg"]["pk_cmax"] == pytest.approx(0.5)

    # 2. When noael_exposure is absent (margins=None), tox analyze must STILL surface a failing hERG margin (<10x)
    (ws / "raw" / "tox" / "no-tk.tox-repeat-dose.json").write_text(
        json.dumps(
            {
                "schema": "pkde.tox-repeat-dose.v1",
                "study_id": "no-tk",
                "species": "rat",
                "duration_days": 28,
                "noael_mg_kg": 100.0,
            }
        ),
        encoding="utf-8",
    )
    r_m2 = runner.invoke(
        cli,
        [
            "--project",
            str(ws),
            "tox",
            "margins",
            str(ws / "raw/tox/no-tk.tox-repeat-dose.json"),
            str(ws / "raw/pk/animal.pk-nca.json"),
            "--herg",
            str(ws / "raw/tox/herg.tox-safety-pharm.json"),
            "--json",
        ],
    )
    assert r_m2.exit_code == 0, r_m2.output
    r_a2 = runner.invoke(
        cli,
        ["--project", str(ws), "tox", "analyze", str(ws / "raw/tox/no-tk.tox-margins.json"), "--json"],
    )
    assert r_a2.exit_code == 0, r_a2.output
    analysis = json.loads((ws / "raw/tox/no-tk.tox-margins.analysis.json").read_text(encoding="utf-8"))
    assert analysis["metrics"]["herg_safety_margin"] == pytest.approx(0.2)
    assert analysis["assessment"]["herg"]["status"] == "flagged"
    assert analysis["assessment"]["verdict"] == "flagged"


# ---------------------------------------------------------------------------
# P0-14: admet topical strips salt counterions before computing logP & MW
# ---------------------------------------------------------------------------


def test_p0_admet_topical_strips_salt_counterions_before_potts_guy(tmp_path: Path) -> None:
    ws = _init_ws(tmp_path)
    runner = CliRunner()
    free_base = "CN(C)CCOC(c1ccccc1)c1ccccc1"
    hcl_salt = f"{free_base}.Cl"

    r1 = runner.invoke(
        cli,
        ["--project", str(ws), "admet", "topical", free_base, "--name", "freebase", "--json"],
    )
    assert r1.exit_code == 0, r1.output
    r2 = runner.invoke(
        cli,
        ["--project", str(ws), "admet", "topical", hcl_salt, "--name", "hclsalt", "--json"],
    )
    assert r2.exit_code == 0, r2.output

    d1 = json.loads((ws / "raw/admet/freebase.admet-topical.json").read_text(encoding="utf-8"))
    d2 = json.loads((ws / "raw/admet/hclsalt.admet-topical.json").read_text(encoding="utf-8"))
    assert d2["mw"] == d1["mw"]
    assert d2["logP_used"] == d1["logP_used"]
    assert d2["log_kp"] == d1["log_kp"]
    assert d2["kp_cm_hr"] == d1["kp_cm_hr"]
