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

"""Tests for Target Compilation: 43 Skills, Agent Plugin (.agents/plugins/pharmakon-discovery-engine/), and Skill Bundles."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import yaml

from pkde.commands.dashboard import _load_roles_catalog
from pkde_plugin.build_targets import REPO_ROOT, build_agent_plugin, build_all_targets
from pkde_plugin.sync_skills_to_registry import (
    discover_skills,
    normalize_skill_id,
    package_all_skills_to_dir,
    parse_frontmatter,
)


def _assert_valid_single_line_frontmatter(raw_md: str, expected_name: str, label: str) -> None:
    """Verify both full YAML parsers and single-line regex parsers extract identical name and description."""
    fm_match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", raw_md, re.DOTALL)
    assert fm_match is not None, f"{label}: missing YAML frontmatter block"
    fm_block = fm_match.group(1)

    parsed_yaml = yaml.safe_load(fm_block)
    assert isinstance(parsed_yaml, dict), f"{label}: frontmatter is not a YAML mapping"
    fm = parse_frontmatter(raw_md)
    assert fm.get("name") == expected_name, f"{label}: name mismatch ({fm.get('name')!r} != {expected_name!r})"
    desc = str(fm.get("description", "")).strip()
    assert len(desc) >= 20, f"{label}: description too short ({desc!r})"
    assert expected_name.isascii(), f"{label}: non-ASCII name"
    assert desc.isascii(), f"{label}: non-ASCII description"

    # Also verify simple line-by-line regex harness parsers extract the exact same single-line values
    name_line_match = re.search(r"^name:\s*(.+)$", fm_block, re.MULTILINE)
    desc_line_match = re.search(r"^description:\s*(.+)$", fm_block, re.MULTILINE)
    assert name_line_match is not None, f"{label}: missing single-line name field"
    assert desc_line_match is not None, f"{label}: missing single-line description field"

    line_name = name_line_match.group(1).strip().strip('"').strip("'")
    line_desc = desc_line_match.group(1).strip().strip('"').strip("'")
    assert line_name == expected_name, f"{label}: line-parsed name {line_name!r} != {expected_name!r}"
    assert line_desc == desc, f"{label}: line-parsed description truncated or mismatched"


def test_all_43_skills_load_and_pass_frontmatter_discovery() -> None:
    root_skill = REPO_ROOT / "SKILL.md"
    assert root_skill.is_file()
    _assert_valid_single_line_frontmatter(
        root_skill.read_text(encoding="utf-8"),
        "pharmakon-discovery-engine",
        "SKILL.md",
    )

    skills_dir = REPO_ROOT / "skills"
    skill_dirs = [
        p for p in sorted(skills_dir.iterdir()) if p.is_dir() and (p / "SKILL.md").is_file()
    ]
    assert len(skill_dirs) == 43

    for sdir in skill_dirs:
        raw_md = (sdir / "SKILL.md").read_text(encoding="utf-8")
        _assert_valid_single_line_frontmatter(raw_md, sdir.name, f"skills/{sdir.name}/SKILL.md")

    discovered = discover_skills(skills_dir)
    assert len(discovered) == 43


def test_agent_plugin_and_22_subagents_generated(tmp_path: Path) -> None:
    """Compile all targets inside an isolated tmp_path staging repo (no live-repo mutation)."""
    staging = tmp_path / "staging-repo"
    staging.mkdir()
    shutil.copy2(REPO_ROOT / "SKILL.md", staging / "SKILL.md")
    shutil.copytree(REPO_ROOT / "skills", staging / "skills")
    shutil.copytree(REPO_ROOT / "templates", staging / "templates")
    (staging / "bin").mkdir()
    shutil.copy2(REPO_ROOT / "bin" / "pkde-mcp", staging / "bin" / "pkde-mcp")

    summary = build_all_targets(staging)
    assert summary["sanitized_skills_count"] == 43
    assert summary["skill_zip_bundles_count"] == 43

    plugins_json = staging / ".agents" / "plugins.json"
    assert plugins_json.is_file()
    pdata = json.loads(plugins_json.read_text(encoding="utf-8"))
    assert pdata["plugins"][0]["name"] == "pharmakon-discovery-engine"
    assert pdata["plugins"][0]["enabled"] is True

    plugin_dir = staging / ".agents" / "plugins" / "pharmakon-discovery-engine"
    assert (plugin_dir / "plugin.json").is_file()
    mcp_cfg = json.loads((plugin_dir / "mcp_config.json").read_text(encoding="utf-8"))
    assert mcp_cfg["mcpServers"]["pkde-engine"]["env"].get("PYTHONNOUSERSITE") == "1"

    rule_path = plugin_dir / "rules" / "pkde-scientific-integrity.md"
    assert rule_path.is_file()
    rule_text = rule_path.read_text(encoding="utf-8")
    assert "{source: raw/<category>/<file> $.path}" in rule_text
    assert "#$.path" not in rule_text

    plugin_skill_dirs = [
        p for p in sorted((plugin_dir / "skills").iterdir()) if p.is_dir() and (p / "SKILL.md").is_file()
    ]
    assert len(plugin_skill_dirs) == 43
    for psdir in plugin_skill_dirs:
        _assert_valid_single_line_frontmatter(
            (psdir / "SKILL.md").read_text(encoding="utf-8"),
            psdir.name,
            f".agents/plugins/pharmakon-discovery-engine/skills/{psdir.name}/SKILL.md",
        )

    agent_files = sorted((plugin_dir / "agents").glob("pkde-*.md"))
    assert len(agent_files) == 22

    catalog = _load_roles_catalog(staging / "templates")
    for role_name, role_info in catalog.items():
        agent_md_path = plugin_dir / "agents" / f"pkde-{role_name}.md"
        assert agent_md_path.is_file(), f"Missing subagent file {agent_md_path}"
        content = agent_md_path.read_text(encoding="utf-8")
        _assert_valid_single_line_frontmatter(content, f"pkde-{role_name}", str(agent_md_path))
        # Verify role prefix deduplication (no "Computational Biologist -- Computational biologist...")
        fm = parse_frontmatter(content)
        desc_lower = str(fm.get("description", "")).lower()
        assert not desc_lower.startswith("computational biologist -- computational biologist")
        for sk in role_info["skills"]:
            assert sk in content

    # Also verify checked-in plugin rule has the fixed citation syntax
    checked_in_rule = (
        REPO_ROOT / ".agents" / "plugins" / "pharmakon-discovery-engine" / "rules" / "pkde-scientific-integrity.md"
    ).read_text(encoding="utf-8")
    assert "{source: raw/<category>/<file> $.path}" in checked_in_rule
    assert "#$.path" not in checked_in_rule


def test_skill_zip_bundles_valid(tmp_path: Path) -> None:
    """Package all 43 skills into tmp_path so fresh clones pass without pre-built dist/."""
    bundles_dir = tmp_path / "skill-bundles"
    package_all_skills_to_dir(REPO_ROOT / "skills", bundles_dir)
    zips = sorted(bundles_dir.glob("*.zip"))
    assert len(zips) == 43
    for zpath in zips:
        with zipfile.ZipFile(zpath, "r") as zf:
            names = zf.namelist()
            assert "SKILL.md" in names, f"{zpath.name} missing SKILL.md"
            raw_md = zf.read("SKILL.md").decode("utf-8")
            _assert_valid_single_line_frontmatter(raw_md, zpath.stem, f"{zpath.name}:SKILL.md")

    # Confirm the two primary skills contain their executable scripts
    with zipfile.ZipFile(bundles_dir / "pharmakon-discovery-engine.zip", "r") as zf:
        pkde_names = zf.namelist()
        assert "scripts/start_live_session.py" in pkde_names
        assert "scripts/pkde_runner.py" in pkde_names
        assert "scripts/dispatch_workorder.py" in pkde_names

    with zipfile.ZipFile(bundles_dir / "pkde-dashboard.zip", "r") as zf:
        dash_names = zf.namelist()
        assert "scripts/render_dashboard.py" in dash_names


def test_build_agent_plugin_blocks_escaping_symlinks_and_handles_edge_cases(tmp_path: Path) -> None:
    """build_agent_plugin must ignore escaping symlinks; sync helpers handle non-dict YAML & bad env."""
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET", encoding="utf-8")

    mini_repo = tmp_path / "mini-repo"
    skill_dir = mini_repo / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: \"Valid single line description for demo skill.\"\n---\n\nBody.\n",
        encoding="utf-8",
    )
    (mini_repo / "templates").mkdir()
    try:
        (skill_dir / "leak.txt").symlink_to(secret_file)
    except OSError:
        pass
    else:
        build_agent_plugin(mini_repo)
        copied_skill = mini_repo / ".agents" / "plugins" / "pharmakon-discovery-engine" / "skills" / "demo-skill"
        assert (copied_skill / "SKILL.md").is_file()
        assert not (copied_skill / "leak.txt").exists()

    # normalize_skill_id never returns a leading hyphen or invalid stem
    assert normalize_skill_id("---") == "skill-tool"
    assert normalize_skill_id("a") == "a-tool"
    # Non-dict YAML frontmatter returns empty dict instead of crashing
    assert parse_frontmatter("---\n- item1\n- item2\n---\nBody\n") == {}

    # Importing build_targets works even when PyYAML is unavailable
    py_env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(REPO_ROOT), str(REPO_ROOT / "tools"), str(REPO_ROOT / "tools" / "vendor" / "hypex")]
        ),
    }
    res_noyaml = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules['yaml'] = None; import pkde_plugin.build_targets as bt; assert bt.yaml is None",
        ],
        env=py_env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res_noyaml.returncode == 0, res_noyaml.stderr

    # Invalid AGENT_REGISTRY_SYNC_CONCURRENCY must not crash --help
    res_help = subprocess.run(
        [sys.executable, "-m", "pkde_plugin.sync_skills_to_registry", "--help"],
        env={**py_env, "AGENT_REGISTRY_SYNC_CONCURRENCY": "not-an-int"},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res_help.returncode == 0, res_help.stderr


def test_bundled_scripts_and_references_synced() -> None:
    """Verify bundled scripts and references exist at both repository root and skill directory."""
    expected_rel_paths = [
        "scripts/start_live_session.py",
        "scripts/pkde_runner.py",
        "scripts/dispatch_workorder.py",
        "references/role-skill-matrix.md",
        "references/stage0-3-playbook.md",
    ]
    for rel in expected_rel_paths:
        root_file = REPO_ROOT / rel
        skill_file = REPO_ROOT / "skills" / "pharmakon-discovery-engine" / rel
        assert root_file.is_file(), f"Missing root resource: {root_file}"
        assert skill_file.is_file(), f"Missing skill resource: {skill_file}"
        assert root_file.read_text(encoding="utf-8") == skill_file.read_text(encoding="utf-8")


def test_multiarch_hypex_and_elo_binaries_and_dispatch() -> None:
    """Verify prebuilt Linux and macOS (amd64 & arm64) binaries for hypex and elo and wrapper dispatch."""
    import subprocess

    arch_root = REPO_ROOT / "tools" / "bin" / "arch"
    expected_targets = {
        "linux-amd64": b"\x7fELF",
        "linux-arm64": b"\x7fELF",
        "darwin-arm64": b"\xcf\xfa\xed\xfe",
        "darwin-amd64": b"\xcf\xfa\xed\xfe",
    }

    for target, magic in expected_targets.items():
        for tool in ("hypex", "elo"):
            bin_path = arch_root / target / tool
            assert bin_path.is_file(), f"Missing prebuilt binary: {bin_path}"
            assert bin_path.stat().st_size > 1_000_000, f"Binary too small: {bin_path}"
            with open(bin_path, "rb") as f:
                header = f.read(4)
            assert header == magic, f"Invalid binary magic header for {bin_path}: {header!r}"

    # Verify wrapper scripts dispatch to the native binary and output Usage: (POSIX)
    if sys.platform != "win32":
        for tool in ("hypex", "elo"):
            wrapper = REPO_ROOT / "bin" / tool
            res = subprocess.run([str(wrapper), "--help"], capture_output=True, text=True, timeout=10)
            assert res.returncode == 0
            assert "Usage:" in res.stdout

    # Verify install.sh provisions native binary launchers
    install_sh = (REPO_ROOT / "tools" / "install.sh").read_text(encoding="utf-8")
    assert "hypex: executed" not in install_sh
    assert "elo: executed" not in install_sh


