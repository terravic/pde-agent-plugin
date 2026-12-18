# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pyyaml>=6.0.1",
# ]
# ///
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

"""Packages and syncs science skills from a local directory or Git repository to an Agent Registry.

Discovers all skill packages containing a `SKILL.md`, packages them into `.zip`
archives under `dist/skill-bundles/`, and optionally registers/activates them in
a cloud Agent Registry.

Includes incremental change detection: skips uploading skills whose Agent
Registry update/create timestamp is newer than the latest Git commit affecting
that skill directory.

Usage:
    python3 -m pkde_plugin.sync_skills_to_registry --package-only --skills-dir skills --output-dir dist/skill-bundles
    python3 -m pkde_plugin.sync_skills_to_registry --project my-project --location global
    python3 -m pkde_plugin.sync_skills_to_registry --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]

logger = logging.getLogger("sync_skills_to_registry")

DEFAULT_REPO_URL = "https://example.org/pharmakon-discovery-engine.git"
DEFAULT_LOCATION = "global"
DEFAULT_CONCURRENCY = 5
DEFAULT_CLONE_DEPTH = 50
DEFAULT_CLI_TIMEOUT = 120
REGISTRY_CLI_BIN = os.environ.get("AGENT_REGISTRY_CLI", "agent-registry-cli")


def _registry_cli_bin() -> str:
    """Resolve the Agent Registry CLI executable dynamically from the environment."""
    return os.environ.get("AGENT_REGISTRY_CLI", REGISTRY_CLI_BIN).strip() or "agent-registry-cli"


def _fallback_parse_yaml_mapping(raw_yaml: str) -> dict[str, Any]:
    """Minimal line-based YAML mapping fallback used only when PyYAML is absent."""
    result: dict[str, Any] = {}
    for line in raw_yaml.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        if line[:1].isspace():
            continue
        key, _, val = stripped.partition(":")
        key = key.strip()
        val = val.strip()
        if not key or not val:
            continue
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            try:
                result[key] = json.loads(val) if val.startswith('"') else val[1:-1]
            except ValueError:
                result[key] = val[1:-1]
        else:
            result[key] = val
    return result


def parse_frontmatter(content: str) -> dict[str, Any]:
    """Parses YAML frontmatter from markdown file content."""
    pattern = r"^---\s*\n(.*?)\n---\s*\n"
    match = re.search(pattern, content, re.DOTALL)
    if not match:
        return {}
    try:
        parsed = (
            yaml.safe_load(match.group(1))
            if yaml is not None
            else _fallback_parse_yaml_mapping(match.group(1))
        )
        if parsed is None:
            return {}
        if not isinstance(parsed, dict):
            logger.warning("YAML frontmatter must be a mapping, got %s", type(parsed).__name__)
            return {}
        return parsed
    except Exception as e:
        logger.warning("Failed to parse YAML frontmatter: %s", e)
        return {}


def normalize_skill_id(raw_name: str) -> str:
    """Normalizes skill ID to lowercase alphanumeric and hyphens, enforcing min 4 chars."""
    normalized = str(raw_name).strip().lower().replace("_", "-")
    normalized = re.sub(r"[^a-z0-9\-]", "", normalized)
    normalized = re.sub(r"-{2,}", "-", normalized).strip("-")
    if not normalized:
        return "skill-tool"
    if len(normalized) < 4:
        normalized = f"{normalized}-tool"
    return normalized


def _is_safe_path_within(path: pathlib.Path, resolved_root: pathlib.Path) -> bool:
    """Returns True if path is not a symlink and resolves inside resolved_root."""
    if path.is_symlink():
        return False
    try:
        return path.resolve().is_relative_to(resolved_root)
    except (OSError, RuntimeError):
        return False


def package_skill_to_zip(skill_dir: pathlib.Path, zip_path: pathlib.Path) -> None:
    """Packages a skill directory into a zip archive file, omitting bulky media files."""
    excluded_extensions = {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".mp4",
        ".mov",
        ".zip",
        ".tar",
        ".gz",
    }
    resolved_skill_dir = skill_dir.resolve()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for file_path in skill_dir.rglob("*"):
            if not _is_safe_path_within(file_path, resolved_skill_dir):
                logger.warning(
                    "Skipping symlink or path resolving outside skill directory: %s",
                    file_path,
                )
                continue
            if file_path.is_file():
                if (
                    "__pycache__" in file_path.parts
                    or file_path.name.endswith(".pyc")
                    or file_path.name.startswith(".git")
                ):
                    continue
                if file_path.suffix.lower() in excluded_extensions:
                    continue
                arcname = file_path.relative_to(skill_dir).as_posix()
                z.write(file_path, arcname=arcname)


def _dir_mtime_utc(repo_dir: pathlib.Path, rel_path: pathlib.Path) -> datetime | None:
    try:
        resolved_repo = repo_dir.resolve()
        target = (repo_dir / rel_path).resolve()
        if not target.exists() or not target.is_relative_to(resolved_repo):
            return None
        mtimes = [target.stat().st_mtime]
        if target.is_dir():
            mtimes.extend(
                p.stat().st_mtime
                for p in target.rglob("*")
                if _is_safe_path_within(p, target) and p.exists()
            )
        return datetime.fromtimestamp(max(mtimes), tz=UTC)
    except Exception as e:
        logger.debug("Could not determine modification time for '%s': %s", rel_path, e)
    return None


def get_git_last_commit_time(
    repo_dir: pathlib.Path, rel_path: pathlib.Path
) -> datetime | None:
    """Returns the UTC datetime of the latest Git commit (or mtime fallback) for rel_path."""
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "log", "-1", "--format=%cI", "--", str(rel_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        ts_str = (res.stdout or "").strip()
        if res.returncode == 0 and ts_str:
            return datetime.fromisoformat(ts_str.replace("Z", "+00:00")).astimezone(UTC)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        logger.debug("Git commit time lookup fell back to mtime for '%s': %s", rel_path, e)
    return _dir_mtime_utc(repo_dir, rel_path)


def _batch_git_last_commit_times(
    repo_dir: pathlib.Path,
    skill_dirs: list[pathlib.Path],
) -> dict[pathlib.Path, datetime | None]:
    """Resolve latest Git commit times for *skill_dirs* in a single streaming git log pass."""
    if not skill_dirs:
        return {}
    resolved_repo = repo_dir.resolve()
    results: dict[pathlib.Path, datetime | None] = {}

    git_root: pathlib.Path | None = None
    try:
        top = subprocess.run(
            ["git", "-C", str(resolved_repo), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        if top.returncode == 0 and top.stdout.strip():
            git_root = pathlib.Path(top.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        git_root = None

    if git_root is not None and resolved_repo.is_relative_to(git_root):
        pending: dict[str, list[pathlib.Path]] = {}
        for sd in skill_dirs:
            try:
                rel_key = sd.resolve().relative_to(git_root).as_posix()
            except ValueError:
                continue
            pending.setdefault(rel_key, []).append(sd)

        scan_rel = resolved_repo.relative_to(git_root).as_posix()
        proc: subprocess.Popen[str] | None = None
        try:
            proc = subprocess.Popen(
                [
                    "git",
                    "-C",
                    str(git_root),
                    "-c",
                    "core.quotepath=false",
                    "log",
                    "-c",
                    "--format=%x00%cI",
                    "--name-only",
                    "--",
                    scan_rel,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            current_ts: datetime | None = None
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("\x00"):
                    try:
                        current_ts = datetime.fromisoformat(
                            line[1:].strip().replace("Z", "+00:00")
                        ).astimezone(UTC)
                    except ValueError:
                        current_ts = None
                    continue
                if current_ts is None:
                    continue
                # Match the changed file and every ancestor directory against pending skill dirs.
                cur = line
                while cur:
                    matched = pending.pop(cur, None)
                    if matched:
                        for sd in matched:
                            results[sd] = current_ts
                    slash = cur.rfind("/")
                    cur = cur[:slash] if slash != -1 else ""
                if "." in pending:
                    for sd in pending.pop("."):
                        results[sd] = current_ts
                if not pending:
                    break
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("Batched git commit lookup fell back to mtime: %s", exc)
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                if proc.stdout is not None:
                    proc.stdout.close()

    for sd in skill_dirs:
        if sd not in results:
            results[sd] = _dir_mtime_utc(repo_dir, sd.relative_to(repo_dir))
    return results


def discover_skills(
    repo_dir: pathlib.Path,
    *,
    include_git_times: bool = True,
) -> list[dict[str, Any]]:
    """Discovers all skills with SKILL.md inside the repository directory."""
    skills: list[dict[str, Any]] = []
    resolved_repo_dir = repo_dir.resolve()

    for skill_md_path in repo_dir.rglob("SKILL.md"):
        if not _is_safe_path_within(skill_md_path, resolved_repo_dir):
            logger.warning(
                "Skipping symlink or path resolving outside repository directory: %s",
                skill_md_path,
            )
            continue
        skill_dir = skill_md_path.parent
        resolved_skill_dir = skill_dir.resolve()
        content = skill_md_path.read_text(encoding="utf-8")
        frontmatter = parse_frontmatter(content)

        fm_name = frontmatter.get("name")
        raw_name = fm_name.strip() if isinstance(fm_name, str) and fm_name.strip() else skill_dir.name
        skill_id = normalize_skill_id(raw_name)
        fm_desc = frontmatter.get("description")
        description = fm_desc.strip() if isinstance(fm_desc, str) else ""
        meta_block = (
            frontmatter.get("metadata")
            if isinstance(frontmatter.get("metadata"), dict)
            else {}
        )
        raw_display = frontmatter.get("display_name") or meta_block.get("display_name")
        display_str = str(raw_display).strip() if isinstance(raw_display, (str, int, float)) else ""
        display_name = (
            display_str
            if display_str
            else raw_name.replace("-", " ").replace("_", " ").title()
        )

        if not description:
            body = re.sub(
                r"^---\s*\n.*?\n---\s*\n", "", content, flags=re.DOTALL
            ).strip()
            lines = [
                line.strip()
                for line in body.splitlines()
                if line.strip() and not line.startswith("#")
            ]
            description = lines[0] if lines else f"Skill {display_name}"

        files = [
            str(p.relative_to(skill_dir))
            for p in skill_dir.rglob("*")
            if _is_safe_path_within(p, resolved_skill_dir) and p.is_file()
        ]

        skills.append(
            {
                "skill_id": skill_id,
                "display_name": display_name,
                "description": description[:2048],
                "local_path": skill_dir,
                "files": files,
                "git_commit_time": None,
            }
        )

    if include_git_times and skills:
        commit_times = _batch_git_last_commit_times(
            repo_dir, [s["local_path"] for s in skills]
        )
        for item in skills:
            item["git_commit_time"] = commit_times.get(item["local_path"])

    skills.sort(key=lambda x: x["skill_id"])
    return skills


def is_skill_up_to_date(
    matched_item: dict[str, Any] | None,
    git_commit_time: datetime | None,
) -> bool:
    """Determines whether an existing skill in Agent Registry is up-to-date and active."""
    if not matched_item:
        return False

    state = matched_item.get("state")
    target_state = matched_item.get("targetState")
    default_rev = matched_item.get("defaultRevision")

    if (
        state != "STATE_ACTIVE"
        or target_state != "TARGET_STATE_ACTIVE"
        or not default_rev
    ):
        return False

    if git_commit_time is None:
        return False

    up_str = matched_item.get("updateTime") or matched_item.get("createTime")
    if not up_str:
        return False

    try:
        reg_time = datetime.fromisoformat(up_str.replace("Z", "+00:00"))
        return reg_time > git_commit_time
    except Exception:
        return False


class AgentRegistryClient:
    """Client for managing skills in an Agent Registry via CLI."""

    def __init__(self, project_id: str, location: str, timeout: int = DEFAULT_CLI_TIMEOUT):
        self.project_id = project_id
        self.location = location
        self.timeout = timeout

    def _run_cli(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self.timeout,
            check=False,
        )

    def list_existing_skills(self) -> dict[str, dict[str, Any]]:
        """Lists existing skills and returns mapping of skill_id to skill dictionary."""
        cmd = [
            _registry_cli_bin(),
            "skills",
            "list",
            f"--location={self.location}",
            f"--project={self.project_id}",
            "--format=json",
        ]
        try:
            res = self._run_cli(cmd)
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning("Could not list skills from Agent Registry: %s", e)
            return {}
        if res.returncode != 0:
            logger.warning("Could not list skills from Agent Registry: %s", res.stderr)
            return {}

        mapping: dict[str, dict[str, Any]] = {}
        try:
            items = json.loads(res.stdout or "[]")
            for item in items:
                name = item.get("name", "")
                if not name:
                    continue
                last_segment = name.split("/")[-1]
                mapping[last_segment] = item
                if last_segment.startswith("private-"):
                    mapping[last_segment.removeprefix("private-")] = item
                elif "-" in last_segment:
                    prefix, _, suffix = last_segment.partition("-")
                    if "." in prefix:
                        mapping[suffix] = item
        except Exception as e:
            logger.warning("Failed to parse existing skills JSON: %s", e)
        return mapping

    def get_latest_revision(self, target_skill: str) -> str | None:
        """Retrieves the full resource name of the latest revision for a skill."""
        cmd = [
            _registry_cli_bin(),
            "skills",
            "revisions",
            "list",
            f"--skill={target_skill}",
            f"--location={self.location}",
            f"--project={self.project_id}",
            "--format=json",
        ]
        try:
            res = self._run_cli(cmd)
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning("Could not list revisions for skill '%s': %s", target_skill, e)
            return None
        if res.returncode != 0:
            logger.warning(
                "Could not list revisions for skill '%s': %s", target_skill, res.stderr
            )
            return None
        try:
            items = json.loads(res.stdout or "[]")
            if items:
                return items[0].get("name")
        except Exception as e:
            logger.warning(
                "Failed to parse revisions JSON for skill '%s': %s", target_skill, e
            )
        return None

    def _run_cli_with_retry(
        self,
        cmd: list[str],
        *,
        retry_label: str,
        error_prefix: str,
        max_retries: int = 2,
    ) -> None:
        total_attempts = max_retries + 1
        for attempt in range(total_attempts):
            try:
                res = self._run_cli(cmd)
                if res.returncode == 0:
                    return
                err_msg = res.stderr.strip()
            except (OSError, subprocess.SubprocessError) as exc:
                err_msg = str(exc)
            if attempt < max_retries:
                logger.warning(
                    "%s failed (attempt %d/%d), retrying in %ds: %s",
                    retry_label,
                    attempt + 1,
                    total_attempts,
                    attempt + 1,
                    err_msg,
                )
                time.sleep(1.0 * (attempt + 1))
            else:
                raise RuntimeError(f"{error_prefix}: {err_msg}")

    def create_revision(
        self,
        target_skill: str,
        zip_path: pathlib.Path,
        max_retries: int = 2,
    ) -> str:
        """Creates a new revision with the zip payload for a skill and returns its resource name."""
        rev_id = f"rev-{int(time.time())}-{os.urandom(2).hex()}"
        rev_cmd = [
            _registry_cli_bin(),
            "skills",
            "revisions",
            "create",
            rev_id,
            f"--skill={target_skill}",
            f"--location={self.location}",
            f"--project={self.project_id}",
            f"--payload={zip_path}",
        ]
        self._run_cli_with_retry(
            rev_cmd,
            retry_label=f"Revision creation for '{target_skill}'",
            error_prefix=f"Failed to create revision '{rev_id}' for skill '{target_skill}'",
            max_retries=max_retries,
        )
        return f"projects/{self.project_id}/locations/{self.location}/skills/{target_skill}/revisions/{rev_id}"

    def activate_skill(
        self,
        target_skill: str,
        default_revision: str,
        display_name: str | None = None,
        description: str | None = None,
        max_retries: int = 2,
    ) -> None:
        """Updates a skill to set its default revision and target state to ACTIVE."""
        update_cmd = [
            _registry_cli_bin(),
            "skills",
            "update",
            target_skill,
            f"--location={self.location}",
            f"--project={self.project_id}",
            f"--default-revision={default_revision}",
            "--target-state=active",
        ]
        if display_name:
            update_cmd.append(f"--display-name={display_name}")
        if description:
            update_cmd.append(f"--description={description}")

        self._run_cli_with_retry(
            update_cmd,
            retry_label=f"Activation for '{target_skill}'",
            error_prefix=f"Failed to activate skill '{target_skill}'",
            max_retries=max_retries,
        )

    def sync_skill(
        self,
        skill_id: str,
        display_name: str,
        description: str,
        zip_path: pathlib.Path,
        existing_skills: dict[str, dict[str, Any]],
    ) -> None:
        """Creates or updates a skill in Agent Registry and ensures it is active with a revision."""
        matched_item = existing_skills.get(skill_id) or existing_skills.get(
            f"private-{skill_id}"
        )

        if not matched_item:
            logger.info("Creating new skill '%s' in Agent Registry...", skill_id)
            create_cmd = [
                _registry_cli_bin(),
                "skills",
                "create",
                skill_id,
                f"--location={self.location}",
                f"--project={self.project_id}",
                f"--display-name={display_name}",
                f"--description={description}",
            ]
            try:
                create_res = self._run_cli(create_cmd)
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(f"Failed to create skill '{skill_id}': {exc}") from exc
            if create_res.returncode != 0:
                raise RuntimeError(
                    f"Failed to create skill '{skill_id}': {create_res.stderr.strip()}"
                )
            target_skill = (
                skill_id if skill_id.startswith("private-") else f"private-{skill_id}"
            )
        else:
            target_skill = matched_item["name"].split("/")[-1]
            logger.info(
                "Skill '%s' already exists (%s); uploading revision...",
                skill_id,
                target_skill,
            )

        full_rev_name = self.create_revision(target_skill, zip_path)
        rev_id = full_rev_name.split("/")[-1]

        self.activate_skill(
            target_skill=target_skill,
            default_revision=full_rev_name,
            display_name=display_name,
            description=description,
        )
        logger.info(
            "[OK] Synced and activated skill '%s' (%s, revision: %s)",
            skill_id,
            target_skill,
            rev_id,
        )


def _sync_single_skill(
    item: dict[str, Any],
    client: AgentRegistryClient,
    temp_path: pathlib.Path,
    existing_skills: dict[str, dict[str, Any]],
) -> tuple[str, bool, str | None]:
    """Worker function to package, upload, and activate a single skill."""
    skill_id = item["skill_id"]
    display_name = item["display_name"]
    description = item["description"]
    local_path = item["local_path"]
    zip_path = temp_path / f"{skill_id}.zip"

    try:
        package_skill_to_zip(local_path, zip_path)
        logger.info(
            "[%s] Syncing skill (%d bytes payload)...",
            skill_id,
            zip_path.stat().st_size,
        )
        client.sync_skill(
            skill_id=skill_id,
            display_name=display_name,
            description=description,
            zip_path=zip_path,
            existing_skills=existing_skills,
        )
        return skill_id, True, None
    except Exception as e:
        logger.error("[%s] [FAIL] Failed to sync skill: %s", skill_id, e)
        return skill_id, False, str(e)
    finally:
        zip_path.unlink(missing_ok=True)


def activate_all_draft_skills(
    client: AgentRegistryClient, concurrency: int = DEFAULT_CONCURRENCY
) -> tuple[int, int]:
    """Activates all draft skills in the Agent Registry in parallel."""
    existing = client.list_existing_skills()
    logger.info("Checking %d skills for activation in Agent Registry...", len(existing))

    unique_skills: dict[str, dict[str, Any]] = {}
    for item in existing.values():
        name = item.get("name")
        if name and name not in unique_skills:
            unique_skills[name] = item

    to_activate: list[tuple[str, str | None]] = []
    for name, item in unique_skills.items():
        target_skill = name.split("/")[-1]
        state = item.get("state")
        target_state = item.get("targetState")
        default_rev = item.get("defaultRevision")

        if (
            state != "STATE_ACTIVE"
            or target_state != "TARGET_STATE_ACTIVE"
            or not default_rev
        ):
            to_activate.append((target_skill, default_rev))

    if not to_activate:
        logger.info("All skills are already active. Nothing to activate.")
        return 0, 0

    def _activate_single(
        target_skill: str, default_rev: str | None
    ) -> tuple[str, bool, str | None]:
        if not default_rev:
            default_rev = client.get_latest_revision(target_skill)
        if default_rev:
            try:
                client.activate_skill(
                    target_skill=target_skill, default_revision=default_rev
                )
                logger.info("[OK] Activated '%s'", target_skill)
                return target_skill, True, None
            except Exception as e:
                logger.warning("Could not activate '%s': %s", target_skill, e)
                return target_skill, False, str(e)
        else:
            err = f"Skill '{target_skill}' has no revisions; skipping activation."
            logger.warning(err)
            return target_skill, False, err

    effective_concurrency = max(1, min(concurrency, len(to_activate)))
    logger.info(
        "Activating %d draft skills in parallel (concurrency: %d)...",
        len(to_activate),
        effective_concurrency,
    )

    activated_count = 0
    failed_count = 0
    failed_skills: list[tuple[str, str | None]] = []

    with ThreadPoolExecutor(max_workers=effective_concurrency) as executor:
        futures = [
            executor.submit(_activate_single, target_skill, default_rev)
            for target_skill, default_rev in to_activate
        ]
        for future in as_completed(futures):
            target_skill, success, err = future.result()
            if success:
                activated_count += 1
            else:
                failed_count += 1
                failed_skills.append((target_skill, err))

    logger.info(
        "Activation complete. Successful: %d, Failed: %d.",
        activated_count,
        failed_count,
    )
    if failed_skills:
        logger.error("Failed activation summary:")
        for t_skill, err in failed_skills:
            logger.error("  - %s: %s", t_skill, err)

    return activated_count, failed_count


def package_all_skills_to_dir(
    skills_dir: pathlib.Path,
    output_dir: pathlib.Path,
) -> list[dict[str, Any]]:
    """Discover all skills in *skills_dir* and package each into *output_dir*/<skill_id>.zip."""
    output_dir.mkdir(parents=True, exist_ok=True)
    discovered = discover_skills(skills_dir, include_git_times=False)
    packaged: list[dict[str, Any]] = []
    for item in discovered:
        skill_id = item["skill_id"]
        zip_path = output_dir / f"{skill_id}.zip"
        package_skill_to_zip(item["local_path"], zip_path)
        packaged.append(
            {
                **item,
                "zip_path": zip_path,
            }
        )
    return packaged


def sync_skills(
    project_id: str,
    location: str,
    repo_url: str = DEFAULT_REPO_URL,
    skills_dir: str | pathlib.Path | None = None,
    output_dir: str | pathlib.Path | None = None,
    package_only: bool = False,
    dry_run: bool = False,
    force_update: bool = False,
    activate_only: bool = False,
    concurrency: int = DEFAULT_CONCURRENCY,
    clone_depth: int = DEFAULT_CLONE_DEPTH,
) -> list[dict[str, Any]]:
    """Syncs or packages skills from a local directory or Git repository."""
    if package_only:
        src_dir = pathlib.Path(skills_dir or "skills").resolve()
        out_dir = pathlib.Path(output_dir or "dist/skill-bundles").resolve()
        packaged = package_all_skills_to_dir(src_dir, out_dir)
        logger.info(
            "Packaged %d skills from %s into %s",
            len(packaged),
            src_dir,
            out_dir,
        )
        return packaged

    client = AgentRegistryClient(project_id=project_id, location=location)

    if activate_only:
        _, failed_count = activate_all_draft_skills(client, concurrency=concurrency)
        if failed_count > 0:
            sys.exit(1)
        return []

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = pathlib.Path(temp_dir)
        if skills_dir is not None:
            source_path = pathlib.Path(skills_dir).resolve()
            logger.info("Discovering skills from local directory %s ...", source_path)
        else:
            clean_url = str(repo_url or "").strip()
            if not clean_url or clean_url.startswith("-"):
                raise ValueError(f"Invalid --repo-url value: {repo_url!r}")
            if clone_depth < 1:
                raise ValueError(f"--clone-depth must be >= 1, got {clone_depth}")
            clone_dir = temp_path / "repo"
            logger.info("Cloning %s (depth=%d) into %s ...", clean_url, clone_depth, clone_dir)
            clone_res = subprocess.run(
                ["git", "clone", "--depth", str(clone_depth), "--", clean_url, str(clone_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                check=False,
            )
            if clone_res.returncode != 0:
                raise RuntimeError(
                    f"Failed to clone skills repo '{clean_url}': {clone_res.stderr.strip()}"
                )
            source_path = clone_dir / "skills" if (clone_dir / "skills").is_dir() else clone_dir

        discovered = discover_skills(source_path)
        logger.info(
            "Discovered %d skills with SKILL.md:", len(discovered)
        )

        if output_dir:
            out_dir = pathlib.Path(output_dir).resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
            for item in discovered:
                package_skill_to_zip(
                    item["local_path"], out_dir / f"{item['skill_id']}.zip"
                )

        logger.info(
            "\nConnecting to Agent Registry (project: %s, location: %s)...",
            project_id,
            location,
        )
        existing_skills = client.list_existing_skills()
        logger.info(
            "Found %d existing skill entries in Agent Registry.", len(existing_skills)
        )

        if dry_run:
            logger.info(
                "\n[DRY RUN] Evaluating sync status for %d skills:", len(discovered)
            )
            for item in discovered:
                skill_id = item["skill_id"]
                git_time = item.get("git_commit_time")
                matched_item = existing_skills.get(skill_id) or existing_skills.get(
                    f"private-{skill_id}"
                )
                up_to_date = (
                    is_skill_up_to_date(matched_item, git_time)
                    if not force_update
                    else False
                )

                git_str = git_time.isoformat()[:19] if git_time else "N/A"
                reg_str = (
                    (
                        (
                            matched_item.get("updateTime")
                            or matched_item.get("createTime")
                            or ""
                        )[:19]
                    )
                    if matched_item
                    else "None"
                )
                status = (
                    "[OK] Up-to-date (Would Skip)"
                    if up_to_date
                    else "[SYNC] Needs Sync (Would Sync)"
                )
                logger.info(
                    "  - %-38s | Git: %-19s | Registry: %-19s | %s",
                    skill_id,
                    git_str,
                    reg_str,
                    status,
                )
            return discovered

        to_sync: list[dict[str, Any]] = []
        skipped_count = 0

        for item in discovered:
            skill_id = item["skill_id"]
            git_commit_time = item.get("git_commit_time")
            matched_item = existing_skills.get(skill_id) or existing_skills.get(
                f"private-{skill_id}"
            )

            if not force_update and is_skill_up_to_date(matched_item, git_commit_time):
                reg_ts = (
                    matched_item.get("updateTime")
                    or matched_item.get("createTime")
                    or ""
                )[:19]
                git_ts = git_commit_time.isoformat()[:19] if git_commit_time else "N/A"
                logger.info(
                    "[OK] Skill '%s' is up-to-date (Registry: %s > Git: %s) -> Skipping",
                    skill_id,
                    reg_ts,
                    git_ts,
                )
                skipped_count += 1
            else:
                to_sync.append(item)

        if not to_sync:
            logger.info(
                "\nAll %d skills are up-to-date. Nothing to sync.", skipped_count
            )
            return discovered

        effective_concurrency = max(1, min(concurrency, len(to_sync)))
        logger.info(
            "\nSyncing %d skills in parallel (concurrency: %d)...",
            len(to_sync),
            effective_concurrency,
        )

        success_count = 0
        failure_count = 0
        failed_skills: list[tuple[str, str | None]] = []

        with ThreadPoolExecutor(max_workers=effective_concurrency) as executor:
            futures = {
                executor.submit(
                    _sync_single_skill,
                    item,
                    client,
                    temp_path,
                    existing_skills,
                ): item["skill_id"]
                for item in to_sync
            }
            for future in as_completed(futures):
                skill_id, success, err = future.result()
                if success:
                    success_count += 1
                else:
                    failure_count += 1
                    failed_skills.append((skill_id, err))

        logger.info(
            "\nSync complete. Successful: %d, Skipped (up-to-date): %d, Failed: %d",
            success_count,
            skipped_count,
            failure_count,
        )
        if failed_skills:
            logger.error("\nFailed skills summary:")
            for s_id, err in failed_skills:
                logger.error("  - %s: %s", s_id, err)
            sys.exit(1)
        return discovered


def _resolve_positive_int_opt(
    cli_val: int | None,
    env_name: str,
    default: int,
    flag_name: str,
    parser: argparse.ArgumentParser,
) -> int:
    if cli_val is not None:
        val = cli_val
    elif raw_env := os.environ.get(env_name, "").strip():
        try:
            val = int(raw_env)
        except ValueError:
            parser.error(f"Invalid {env_name}={raw_env!r}: must be a positive integer")
    else:
        val = default
    if val < 1:
        parser.error(f"{flag_name} must be >= 1 (got {val})")
    return val


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )
    parser = argparse.ArgumentParser(
        description="Package and sync skills from a local skills directory or Git repository."
    )
    parser.add_argument(
        "--project",
        default=os.environ.get("CLOUD_PROJECT"),
        help="Cloud Project ID (defaults to CLOUD_PROJECT env var).",
    )
    parser.add_argument(
        "--location",
        default=os.environ.get("AGENT_REGISTRY_LOCATION")
        or os.environ.get("SKILLS_REGISTRY_LOCATION")
        or os.environ.get("CLOUD_LOCATION")
        or DEFAULT_LOCATION,
        help=f"Agent Registry location (defaults to {DEFAULT_LOCATION}).",
    )
    parser.add_argument(
        "--skills-dir",
        default=None,
        help="Local directory containing skills (e.g., skills). If omitted, clones --repo-url.",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Optional local directory to write packaged .zip skill bundles (e.g., dist/skill-bundles).",
    )
    parser.add_argument(
        "--package-only",
        action="store_true",
        help="Only package skills into local .zip bundles (--output-dir).",
    )
    parser.add_argument(
        "--repo-url",
        default=DEFAULT_REPO_URL,
        help=f"Skills Git repository URL (defaults to {DEFAULT_REPO_URL}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Perform a dry run and evaluate which skills are up-to-date vs need sync.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force upload revisions for all skills even if they are up-to-date.",
    )
    parser.add_argument(
        "--activate-all",
        action="store_true",
        help="Activate all draft skills in the Agent Registry without re-syncing.",
    )
    parser.add_argument(
        "--concurrency",
        "-c",
        type=int,
        default=None,
        help=f"Number of parallel worker threads for syncing skills (defaults to {DEFAULT_CONCURRENCY}).",
    )
    parser.add_argument(
        "--clone-depth",
        type=int,
        default=None,
        help=f"Git clone depth for change detection history (defaults to {DEFAULT_CLONE_DEPTH}).",
    )

    args = parser.parse_args()
    concurrency = _resolve_positive_int_opt(
        args.concurrency,
        "AGENT_REGISTRY_SYNC_CONCURRENCY",
        DEFAULT_CONCURRENCY,
        "--concurrency",
        parser,
    )
    clone_depth = _resolve_positive_int_opt(
        args.clone_depth,
        "AGENT_REGISTRY_CLONE_DEPTH",
        DEFAULT_CLONE_DEPTH,
        "--clone-depth",
        parser,
    )

    if not args.package_only and not args.dry_run and not args.project:
        logger.error(
            "Error: --project or CLOUD_PROJECT environment variable must be specified (unless --package-only or --dry-run is used)."
        )
        sys.exit(1)

    sync_skills(
        project_id=args.project or "dry-run-project",
        location=args.location,
        repo_url=args.repo_url,
        skills_dir=args.skills_dir,
        output_dir=args.output_dir,
        package_only=args.package_only,
        dry_run=args.dry_run,
        force_update=args.force,
        activate_only=args.activate_all,
        concurrency=concurrency,
        clone_depth=clone_depth,
    )


if __name__ == "__main__":
    main()
