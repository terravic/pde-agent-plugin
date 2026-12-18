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

"""`pkde dashboard` -- Unified Multi-Agent + PkDE Interactive Scientific Dashboard.

Builds a single-file self-contained HTML dashboard (`dashboard.html`) that
combines:
  1. Multi-Agent Operations: Interactive SVG Agent Lineage
     Forest (`buildLineageForest` / `computeStableLayout`), orientation transpose,
     zoom/pan, Injected Skills inspector, 10-check `pkde validate` status matrix,
     active resource leases, and inter-agent message/event stream.
  2. Scientific Output & 14 Interactive Viewers (PkDE View): Executive summary,
     Stage 0-3 Triage & Gate Dossiers, Liability Tracker, Mandatory Relays matrix,
     Layer 1 Markdown/KaTeX findings reader with interactive `{source: ...}`
     verification badges, and inline single-file renderers for all 14 PkDE
     scientific viewers (`3Dmol.js` and `Plotly.js`).

Also provides `pkde dashboard serve` with `/api/bundle` and `/api/stream` (SSE)
for real-time live updates.
"""

from __future__ import annotations

import hashlib
import html as html_mod
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import click

try:
    import jinja2
except ImportError:  # pragma: no cover
    jinja2 = None  # type: ignore[assignment]

try:
    import mistune
except ImportError:  # pragma: no cover
    mistune = None  # type: ignore[assignment]

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]


def _safe_yaml_load(text: str) -> Any:
    """Parse YAML text via PyYAML when available, or fall back to JSON / key-value parsing."""
    if yaml is not None:
        return yaml.safe_load(text)
    stripped = text.strip()
    if not stripped:
        return {}
    try:
        return json.loads(stripped)
    except ValueError:
        out: dict[str, Any] = {}
        current_list_key: str | None = None
        for line in stripped.splitlines():
            raw = line.strip()
            if not raw or raw.startswith("#"):
                continue
            if raw.startswith("- ") and current_list_key is not None:
                val = raw[2:].strip().strip("'\"")
                if isinstance(out.get(current_list_key), list):
                    out[current_list_key].append(val)
                continue
            if ":" in raw:
                k, v = raw.split(":", 1)
                key = k.strip()
                val_str = v.strip()
                if not val_str:
                    out[key] = []
                    current_list_key = key
                else:
                    current_list_key = None
                    out[key] = val_str.strip("'\"")
        return out


def _safe_yaml_dump(data: Any) -> str:
    """Serialize data to YAML via PyYAML when available, or JSON (valid YAML 1.2) fallback."""
    if yaml is not None:
        return yaml.safe_dump(data, sort_keys=False)
    return json.dumps(data, indent=2) + "\n"


def _fallback_markdown_to_html(md_text: str) -> str:
    """Lightweight stdlib Markdown-to-HTML fallback when mistune is not installed."""
    escaped = html_mod.escape(md_text)
    escaped = re.sub(
        r"\*\*Relay:\s*`([^`]+)`\*\*",
        r"<strong>Relay: <code>\1</code></strong>",
        escaped,
    )
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    lines_out: list[str] = []
    for ln in escaped.splitlines():
        if ln.startswith("### "):
            lines_out.append(f"<h3>{ln[4:]}</h3>")
        elif ln.startswith("## "):
            lines_out.append(f"<h2>{ln[3:]}</h2>")
        elif ln.startswith("# "):
            lines_out.append(f"<h1>{ln[2:]}</h1>")
        elif ln.strip():
            lines_out.append(f"<p>{ln}</p>")
    return "\n".join(lines_out)


_DASHBOARD_DANGEROUS_SCHEMES = ("javascript:", "data:", "vbscript:", "blob:")
_DASHBOARD_IMG_RE = re.compile(r"<img\b([^>]*)>", re.IGNORECASE)
_DASHBOARD_LINK_RE = re.compile(r"<a\b([^>]*)>", re.IGNORECASE)
_DASHBOARD_ATTR_SRC_RE = re.compile(r"""\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)
_DASHBOARD_ATTR_HREF_RE = re.compile(r"""\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)


def _sanitize_dashboard_html(rendered_html: str) -> str:
    """Neutralize dangerous link schemes and external/data image tags in rendered Markdown HTML."""

    def _replace_img(match: re.Match[str]) -> str:
        attrs = match.group(1)
        src_m = _DASHBOARD_ATTR_SRC_RE.search(attrs)
        if not src_m:
            return match.group(0)
        raw_url = html_mod.unescape(src_m.group(1) or src_m.group(2) or src_m.group(3) or "").strip()
        normalized = re.sub(r"[\x00-\x20]+", "", raw_url).lower()
        if normalized.startswith(("http://", "https://", "//")):
            return (
                f'<span class="status-alert warning" '
                f'title="External image blocked: {html_mod.escape(raw_url, quote=True)}">'
                f'[EXTERNAL IMAGE BLOCKED]</span>'
            )
        if normalized.startswith(_DASHBOARD_DANGEROUS_SCHEMES):
            return '<span class="status-alert warning">[DATA URI IMAGE BLOCKED]</span>'
        return match.group(0)

    def _replace_link(match: re.Match[str]) -> str:
        attrs = match.group(1)
        href_m = _DASHBOARD_ATTR_HREF_RE.search(attrs)
        if not href_m:
            return match.group(0)
        raw_url = html_mod.unescape(href_m.group(1) or href_m.group(2) or href_m.group(3) or "").strip()
        normalized = re.sub(r"[\x00-\x20]+", "", raw_url).lower()
        if normalized.startswith(_DASHBOARD_DANGEROUS_SCHEMES):
            stripped_attrs = _DASHBOARD_ATTR_HREF_RE.sub("", attrs).strip()
            prefix = f"{stripped_attrs} " if stripped_attrs else ""
            return f'<a {prefix}class="status-alert critical" title="Blocked unsafe link scheme">'
        return match.group(0)

    out = _DASHBOARD_IMG_RE.sub(_replace_img, rendered_html)
    out = _DASHBOARD_LINK_RE.sub(_replace_link, out)
    return out

from ..common import (
    AppState,
    PkDEGroup,
    TOOL_ROLE_MAP,
    emitter,
    output_options,
    pass_state,
)
from ..core import controlstore, provenance
from ..core.context import init_project, normalize_artifact_class
from ..core.controlstore import normalize_deliverables
from ..core.env import CLI_VERSION, env_version as _resolve_env_version
from ..core.errors import ProjectRootError, UsageError
from ..core.paths import confine_path, is_safe_to_open
from .validate import (
    _RELAY_LABEL_RE,
    _SOURCE_TABLE_TAG_RE,
    _SOURCE_TAG_RE,
    _evaluate_scalar_tag,
    _evaluate_table_tag,
    _extract_claimed_value,
    _is_analysis,
    _is_sidecar,
    _run_all_checks,
    _strip_code_spans,
)

# ---------------------------------------------------------------------------
# Viewer type mapping (ordered most-specific suffix first)
# ---------------------------------------------------------------------------

VIEWER_TYPE_MAP: list[tuple[str, str, str]] = [
    (".afdb.json", "plddt", "pLDDT Confidence Studio"),
    (".plddt.json", "plddt", "pLDDT Confidence Studio"),
    (".pae.json", "pae", "Predicted Aligned Error (PAE) Studio"),
    (".gnomad-constraint.json", "constraint", "gnomAD Constraint Studio"),
    (".tissue.json", "expression", "Tissue Expression Studio"),
    (".tournament.json", "tournament", "Hypothesis Tournament Studio"),
    (".hypex.json", "tournament", "Hypex ELO Tournament Studio"),
    (".pockets.json", "pockets", "Binding Site Pockets Studio"),
    (".predict.json", "admet", "ADMET Radar & Property Studio"),
    (".docking_result.json", "docking_scores", "Docking Pose Scores Studio"),
    (".contacts.json", "contacts", "Docking Contact Map Studio"),
    (".3d.sdf", "sdf_3d", "3D Molecule SDF Studio"),
    (".sdf", "sdf_3d", "3D Molecule SDF Studio"),
    (".cif", "structure_3d", "3D Protein Structure Studio"),
    (".pdb", "structure_3d", "3D Protein Structure Studio"),
    (".poses.pdbqt", "docking_3d", "3D Docking Poses Studio"),
    (".receptor.pdbqt", "docking_3d", "3D Docking Receptor Studio"),
    (".brics.json", "brics", "BRICS Fragment & SAR Studio"),
    (".json", "json", "3-File Provenance & JSON Inspector"),
]

ALL_10_CHECKS: list[tuple[str, str]] = [
    ("deliverables_exist", "COMPLETENESS"),
    ("report_headings", "FORMAT"),
    ("paths_resolve", "COMPLETENESS"),
    ("provenance_valid", "DATA_INTEGRITY"),
    ("analysis_citations", "DATA_INTEGRITY"),
    ("relay_coverage", "COMPLETENESS"),
    ("version_policy", "CONSISTENCY"),
    ("findings_integrity", "DATA_INTEGRITY"),
    ("source_tags_resolve", "DATA_INTEGRITY"),
    ("unrecognized_json", "COMPLETENESS"),
]

ROLE_CATEGORY_MAP: dict[str, str] = {
    "science-program-lead": "Orchestrator",
    "research-operations-controller": "Orchestrator",
    "head-of-discovery": "Advisory",
    "bootstrapper": "Operations",
    "finding-validator": "Quality Gate",
    "scientific-reviewer": "Quality Gate",
    "project-curator": "Presentation",
    "structural-biologist": "Specialist",
    "computational-biologist": "Specialist",
    "medicinal-chemist": "Specialist",
    "computational-chemist": "Specialist",
    "admet-dmpk-scientist": "Specialist",
    "experimental-biologist": "Specialist",
    "preclinical-toxicologist": "Specialist",
    "regulatory-scientist": "Specialist",
    "hypex-supervisor": "Hypex Graph",
    "hypex-generation": "Hypex Graph",
    "hypex-reflection": "Hypex Graph",
    "hypex-proximity": "Hypex Graph",
    "hypex-tournament": "Hypex Graph",
    "hypex-evolution": "Hypex Graph",
    "hypex-meta-review": "Hypex Graph",
}

TOOL_TO_ROLE_FALLBACK: dict[str, str] = {
    **TOOL_ROLE_MAP,
    "dossier": "regulatory-scientist",
    "triage": "science-program-lead",
}

_MAX_INLINE_ARTIFACT_BYTES = 5 * 1024 * 1024  # 5 MB


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _classify_viewer(filename: str) -> tuple[str, str]:
    lower = filename.lower()
    for suffix, vtype, vlabel in VIEWER_TYPE_MAP:
        if lower.endswith(suffix):
            return vtype, vlabel
    return "json", "Artifact Inspector"


DOMAIN_STUDIO_BY_CLASS: dict[str, tuple[str, str]] = {
    "pk": ("pk_studio", "PK / NCA / Scaling & DDI Studio"),
    "assays": ("bioactivity_studio", "Bioactivity, Dose-Response & Selectivity Studio"),
    "bioactivity": ("bioactivity_studio", "Bioactivity, Dose-Response & Selectivity Studio"),
    "tox": ("tox_studio", "Preclinical Toxicology & Safety Studio"),
    "safety": ("tox_studio", "FAERS & Preclinical Safety Studio"),
    "compounds": ("medchem_studio", "MedChem Descriptors, Alerts & SAR Studio"),
    "descriptors": ("medchem_studio", "MedChem Descriptors & Alerts Studio"),
    "mmp": ("medchem_studio", "Matched Molecular Pair & Cliff Studio"),
    "mpo": ("medchem_studio", "Multi-Parameter Optimization (MPO) Studio"),
    "analogs": ("medchem_studio", "Structural Analogs & Similarity Studio"),
    "retrosynthesis": ("medchem_studio", "Retrosynthesis & Route Studio"),
    "genomics": ("omics_studio", "Genomics, GWAS, Variant & Pathway Studio"),
    "genetics": ("omics_studio", "Genetics, OpenTargets & ClinVar Studio"),
    "transcriptomics": ("omics_studio", "Disease Transcriptomics & GEO Studio"),
    "single-cell": ("omics_studio", "Single-Cell Expression Atlas Studio"),
    "gtex": ("omics_studio", "GTEx Tissue Expression Studio"),
    "expression": ("omics_studio", "Expression & Brain Atlas Studio"),
    "pipeline": ("competitive_studio", "Clinical Trials & Competitive Pipeline Studio"),
    "ip": ("competitive_studio", "Patent Landscape & FTO Studio"),
    "regulatory": ("competitive_studio", "Regulatory & Differentiation Studio"),
    "manufacturing": ("competitive_studio", "Manufacturing & Synthetic Accessibility Studio"),
    "screening": ("bioactivity_studio", "Virtual & Structure Screening Studio"),
}


def _detect_domain_studio(
    filename: str,
    artifact_class: str = "",
    inline_data: Any = None,
    analysis_data: dict[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """Classify generic JSON artifacts into rich domain visual studios by class, suffix, or payload keys."""
    vtype, _ = _classify_viewer(filename)
    if vtype != "json":
        return None, None

    norm_cls = normalize_artifact_class(artifact_class).lower() if artifact_class else ""
    lower_name = filename.lower()

    # 1. Check filename hints first
    if any(k in lower_name for k in (".pk.", ".nca.", ".ddi.", ".scale.", "_pk.", "_nca.", "_ddi.")):
        return "pk_studio", "PK / NCA / Scaling & DDI Studio"
    if any(k in lower_name for k in (".assay.", ".ic50.", ".selectivity.", "_panel.", "_assay.", "_selectivity.")):
        return "bioactivity_studio", "Bioactivity, Dose-Response & Selectivity Studio"
    if any(k in lower_name for k in (".tox.", ".faers.", ".genotox.", "_tox.", "_faers.")):
        return "tox_studio", "Preclinical Toxicology & Safety Studio"
    if any(k in lower_name for k in (".mmp.", ".mpo.", ".descriptors.", ".similar.", ".analog.", ".retro.")):
        return "medchem_studio", "MedChem Descriptors, Alerts & SAR Studio"
    if any(k in lower_name for k in (".gwas.", ".alphagenome.", ".ism.", ".phenotype.", ".geo.", ".cellxgene.", ".allen.", ".pathway.")):
        return "omics_studio", "Genomics, Variant Effect & Transcriptomics Studio"
    if any(k in lower_name for k in (".trials.", ".patent.", ".differentiation.", ".manufacturing.")):
        return "competitive_studio", "Clinical Pipeline, Patent & Manufacturing Studio"

    # 2. Check JSON payload keys if dict
    keys: set[str] = set()
    if isinstance(inline_data, dict):
        keys.update(str(k).lower() for k in inline_data.keys())
        if isinstance(inline_data.get("metrics"), dict):
            keys.update(str(k).lower() for k in inline_data["metrics"].keys())
    if isinstance(analysis_data, dict):
        if isinstance(analysis_data.get("metrics"), dict):
            keys.update(str(k).lower() for k in analysis_data["metrics"].keys())

    if keys & {"cmax", "auc", "auc_inf", "auc_last", "half_life", "t_half", "clearance", "vss", "r1_gut", "cyp_ddi", "allometric", "human_dose_mg"}:
        return "pk_studio", "PK / NCA / Scaling & DDI Studio"
    if keys & {"ic50", "ec50", "hill_slope", "z_factor", "z_prime", "selectivity_fold", "selectivity_ratio", "kras_g12d_kd_nm", "dose_response", "curves"}:
        return "bioactivity_studio", "Bioactivity, Dose-Response & Selectivity Studio"
    if keys & {"noael", "therapeutic_index", "safety_margin", "herg_margin", "genotox_battery", "ames", "prr", "ror", "faers_signals", "adverse_events"}:
        return "tox_studio", "Preclinical Toxicology & Safety Studio"
    if keys & {"lipinski", "veber", "pains_alerts", "brenk_alerts", "mpo_score", "desirability", "mmps", "activity_cliffs", "tanimoto", "analogs", "retrosynthesis"}:
        return "medchem_studio", "MedChem Descriptors, Alerts & SAR Studio"
    if keys & {"disease_associations", "clinvar", "gwas_associations", "variant_scores", "ism_matrix", "phenotypes", "hpo_terms", "mgi_phenotypes", "studies", "datasets", "cell_types"}:
        return "omics_studio", "Genomics, Variant Effect & Transcriptomics Studio"
    if keys & {"trials", "nct_id", "phase_counts", "patents", "assignees", "differentiation", "sa_score", "manufacturability", "competitors"}:
        return "competitive_studio", "Clinical Pipeline, Patent & Manufacturing Studio"

    # 3. Fallback to artifact_class mapping
    if norm_cls in DOMAIN_STUDIO_BY_CLASS:
        return DOMAIN_STUDIO_BY_CLASS[norm_cls]

    return None, None


def _repo_root() -> Path:
    """Locate the pkde-agent-plugin repository root."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "templates").is_dir() and (parent / "skills").is_dir():
            return parent
    return here.parents[3]


def _normalize_skill_ref(skill_ref: Any, role_name: str) -> str | None:
    """Normalize a skill reference from agent.yaml."""
    if isinstance(skill_ref, dict):
        raw = str(
            skill_ref.get("uri")
            or skill_ref.get("name")
            or skill_ref.get("id")
            or ""
        ).strip()
    else:
        raw = str(skill_ref).strip()
    if not raw:
        return None
    if "/" in raw:
        raw = raw.rstrip("/").split("/")[-1]
    return raw.strip("'\"}") or None


def _load_roles_catalog(templates_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Parse templates/<role>/agent.yaml for all 22 PkDE roles."""
    templates_dir = templates_dir or (_repo_root() / "templates")
    catalog: dict[str, dict[str, Any]] = {}
    if not templates_dir.is_dir():
        return catalog

    for role_dir in sorted(templates_dir.iterdir()):
        if not role_dir.is_dir():
            continue
        yaml_file = role_dir / "agent.yaml"
        if not yaml_file.is_file():
            continue
        try:
            spec = _safe_yaml_load(yaml_file.read_text(encoding="utf-8")) or {}
        except Exception:
            spec = {}
        role_name = role_dir.name
        raw_skills = spec.get("skills", []) or []
        skills: list[str] = []
        for sr in raw_skills:
            norm = _normalize_skill_ref(sr, role_name)
            if norm and norm not in skills:
                skills.append(norm)

        catalog[role_name] = {
            "role": role_name,
            "display_name": role_name.replace("-", " ").title(),
            "description": spec.get("description", role_name.replace("-", " ").title()),
            "category": ROLE_CATEGORY_MAP.get(role_name, "Specialist"),
            "skills": skills,
            "harness_config": spec.get("default_harness_config", "default"),
        }
    return catalog


def _render_markdown_with_annotations(
    md_text: str,
    project_root: Path,
    finding_rel_path: str = "",
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """Render Markdown to HTML and annotate {source: ...} and **Relay: `...`** tags."""
    try:
        from jsonpath_ng import parse as jsonpath_parse
    except ImportError:
        jsonpath_parse = None

    source_citations: list[dict[str, Any]] = []
    relays_addressed: list[str] = []

    for m in _RELAY_LABEL_RE.finditer(md_text):
        code = m.group(1).strip()
        if code and code not in relays_addressed:
            relays_addressed.append(code)

    stripped_code = _strip_code_spans(md_text)
    if jsonpath_parse is not None:
        for m in _SOURCE_TAG_RE.finditer(stripped_code):
            tag_path_str = m.group(1)
            locator = (m.group(2) or "").strip() or None
            tag_start = m.start()
            tag_text = m.group(0)
            line_no = md_text[:tag_start].count("\n") + 1
            claimed_val = _extract_claimed_value(stripped_code[:tag_start])
            sf = _evaluate_scalar_tag(
                project_root=project_root,
                tag_path_str=tag_path_str,
                locator=locator,
                claimed_value=claimed_val,
                tag_text=tag_text,
                finding_file=finding_rel_path,
                line_no=line_no,
                jsonpath_parse=jsonpath_parse,
            )
            source_citations.append(sf)

        for m in _SOURCE_TABLE_TAG_RE.finditer(stripped_code):
            tag_path_str = m.group(1)
            locator = (m.group(2) or "").strip() or None
            tag_start = m.start()
            tag_text = m.group(0)
            line_no = md_text[:tag_start].count("\n") + 1
            sf = _evaluate_table_tag(
                project_root=project_root,
                tag_path_str=tag_path_str,
                locator=locator,
                tag_text=tag_text,
                finding_file=finding_rel_path,
                line_no=line_no,
                jsonpath_parse=jsonpath_parse,
            )
            source_citations.append(sf)

    if mistune is not None:
        md_renderer = mistune.create_markdown(
            escape=True, plugins=["table", "strikethrough"]
        )
        rendered_html = str(md_renderer(md_text))
    else:
        rendered_html = _fallback_markdown_to_html(md_text)

    rendered_html = _sanitize_dashboard_html(rendered_html)

    # Replace **Relay: `<code>`** in rendered HTML with styled relay callout pill
    rendered_html = re.sub(
        r"<strong>Relay:\s*<code>([^<]+)</code></strong>",
        r'<span class="pkde-relay-pill" data-relay="\1">Relay: <code>\1</code></span>',
        rendered_html,
    )

    # Replace {source: ...} and {source-table: ...} in rendered HTML with interactive verification badges
    citation_by_tag = {c["tag"]: c for c in source_citations}

    def _replace_source_tag(match: re.Match[str]) -> str:
        raw_tag = html_mod.unescape(match.group(0))
        info = citation_by_tag.get(raw_tag)
        path_part = match.group(1)
        loc_part = (match.group(2) or "").strip()
        if info:
            status = info.get("status", "ok")
            actual = info.get("actual_value", "")
            detail = info.get("detail", "")
            cls = "verified" if status == "ok" else ("warn" if status == "warn" else "failed")
            icon_prefix = "" if status == "ok" else ('<span class="badge-icon">[WARN]</span> ' if status == "warn" else '<span class="badge-icon">[FAIL]</span> ')
            val_info = f" | actual={actual}" if actual != "" else ""
            tooltip = html_mod.escape(
                f"{raw_tag} -- {status.upper()}: {detail}{val_info}"
            )
        else:
            cls = "verified"
            icon_prefix = ""
            tooltip = html_mod.escape(raw_tag)
        short_label = Path(path_part).name
        if loc_part:
            short_label += f" {loc_part}"
        return (
            f'<span class="pkde-source-badge {cls}" title="{tooltip}" '
            f'data-source-path="{html_mod.escape(path_part)}">'
            f'{icon_prefix}{html_mod.escape(short_label)}</span>'
        )

    rendered_html = re.sub(
        r"\{source(?:-table)?:\s+([^\s\}]+)(?:\s+([^\}]*))?\}",
        _replace_source_tag,
        rendered_html,
    )

    return rendered_html, source_citations, relays_addressed


def _extract_title(md_text: str, fallback: str) -> str:
    for line in md_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
    return fallback.replace("-", " ").replace("_", " ").title()


def _parse_sidecar_and_analysis(
    artifact_path: Path,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Find and parse the .meta.json sidecar and .analysis.json for a Layer 0 artifact."""
    parent = artifact_path.parent
    name = artifact_path.name

    # Candidate stems: e.g. P04637.afdb.json -> P04637.afdb and P04637
    stems: list[str] = [artifact_path.stem]
    for suffix, _, _ in VIEWER_TYPE_MAP:
        if name.lower().endswith(suffix) and len(name) > len(suffix):
            base_stem = name[: -len(suffix)]
            if base_stem not in stems:
                stems.insert(0, base_stem)
    if "." in artifact_path.stem:
        first_part = name.split(".")[0]
        if first_part not in stems:
            stems.append(first_part)

    meta_data: dict[str, Any] | None = None
    analysis_data: dict[str, Any] | None = None

    for stem in stems:
        for meta_ext in (".meta.json", ".sc-meta.json"):
            cand = parent / f"{stem}{meta_ext}"
            if cand.is_file() and is_safe_to_open(cand):
                try:
                    loaded = json.loads(cand.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        meta_data = loaded
                        break
                except Exception:
                    pass
        if meta_data is not None:
            break

    # If still not found, scan all .meta.json in parent to see if outputs match artifact_path.name
    if meta_data is None and parent.is_dir():
        for child in sorted(parent.glob("*.meta.json")):
            if not is_safe_to_open(child):
                continue
            try:
                loaded = json.loads(child.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    continue
                outputs = loaded.get("outputs", [])
                if isinstance(outputs, list):
                    for out_item in outputs:
                        out_path = out_item.get("path", "") if isinstance(out_item, dict) else str(out_item)
                        if Path(out_path).name == name:
                            meta_data = loaded
                            break
                if meta_data is not None:
                    break
            except Exception:
                continue

    for stem in stems:
        for ana_ext in (".analysis.json", ".sc-analysis.json"):
            cand = parent / f"{stem}{ana_ext}"
            if cand.is_file() and is_safe_to_open(cand):
                try:
                    loaded = json.loads(cand.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        analysis_data = loaded
                        break
                except Exception:
                    pass
        if analysis_data is not None:
            break

    if analysis_data is None and parent.is_dir():
        for child in sorted(parent.glob("*.analysis.json")):
            if not is_safe_to_open(child):
                continue
            try:
                loaded = json.loads(child.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    continue
                src = str(loaded.get("source") or loaded.get("source_artifact") or "")
                if Path(src).name == name:
                    analysis_data = loaded
                    break
            except Exception:
                continue

    return meta_data, analysis_data


def _collect_all_artifacts(
    project_root: Path,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Collect all Layer 0 artifacts across raw/ along with inline data, meta, and analysis."""
    raw_dir = project_root / "raw"
    artifacts: list[dict[str, Any]] = []
    by_class: dict[str, list[dict[str, Any]]] = {}
    all_relays: list[dict[str, Any]] = []
    seen_relays: set[tuple[str, str]] = set()

    if not raw_dir.is_dir():
        return artifacts, by_class, all_relays

    root_resolved = project_root.resolve()

    # First pass: collect all mandatory relays from every .meta.json and .analysis.json in raw/
    for json_file in sorted(raw_dir.rglob("*.json")):
        if not json_file.is_file() or not is_safe_to_open(json_file):
            continue
        if not json_file.resolve().is_relative_to(root_resolved):
            continue
        if not (_is_sidecar(json_file.name) or _is_analysis(json_file.name, json_file)):
            continue
        try:
            rec = json.loads(json_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        rel_file = json_file.relative_to(project_root).as_posix()
        relays = rec.get("mandatory_relays", [])
        if isinstance(relays, list):
            for r in relays:
                if isinstance(r, dict) and "code" in r:
                    code = str(r["code"])
                    key = (code, rel_file)
                    if key not in seen_relays:
                        seen_relays.add(key)
                        all_relays.append(
                            {
                                "code": code,
                                "message": r.get("message")
                                or provenance.RELAY_CODES.get(code, ""),
                                "source_file": rel_file,
                                "record_type": "analysis"
                                if _is_analysis(json_file.name, json_file)
                                else "sidecar",
                                "work_order_id": rec.get("work_order_id"),
                                "written_by": rec.get("written_by")
                                or rec.get("tool")
                                or "pkde",
                            }
                        )

    # Second pass: collect primary Layer 0 artifacts
    for child in sorted(raw_dir.rglob("*")):
        if not child.is_file() or not is_safe_to_open(child):
            continue
        if not child.resolve().is_relative_to(root_resolved):
            continue
        if child.name.startswith("."):
            continue
        if _is_sidecar(child.name) or _is_analysis(child.name, child):
            continue

        rel_path = child.relative_to(project_root).as_posix()
        parts = Path(rel_path).parts
        art_class = parts[1] if len(parts) >= 3 else "raw"

        vtype, vlabel = _classify_viewer(child.name)
        meta_data, analysis_data = _parse_sidecar_and_analysis(child)

        # Parse inline content up to 5 MB for single-file standalone rendering
        inline_data: Any = None
        try:
            fsize = child.stat().st_size
        except OSError:
            fsize = 0

        if fsize <= _MAX_INLINE_ARTIFACT_BYTES:
            try:
                raw_text = child.read_text(encoding="utf-8", errors="replace")
                if child.name.lower().endswith(".json"):
                    inline_data = json.loads(raw_text)
                else:
                    inline_data = raw_text
            except Exception:
                inline_data = None

        verdict = None
        if isinstance(analysis_data, dict):
            assessment = analysis_data.get("assessment")
            if isinstance(assessment, dict):
                verdict = assessment.get("verdict") or assessment.get("status")
            if not verdict:
                verdict = analysis_data.get("verdict")

        wo_id = None
        if isinstance(meta_data, dict) and meta_data.get("work_order_id"):
            wo_id = meta_data.get("work_order_id")
        elif isinstance(analysis_data, dict) and analysis_data.get("work_order_id"):
            wo_id = analysis_data.get("work_order_id")

        domain_studio, domain_label = _detect_domain_studio(
            child.name, art_class, inline_data, analysis_data
        )
        if vtype == "json" and domain_label:
            vlabel = domain_label

        item: dict[str, Any] = {
            "id": rel_path,
            "name": child.name,
            "rel_path": rel_path,
            "artifact_class": art_class,
            "viewer_type": vtype,
            "domain_studio": domain_studio,
            "viewer_label": vlabel,
            "size_bytes": fsize,
            "work_order_id": wo_id,
            "verdict": verdict,
            "data": inline_data,
            "meta": meta_data,
            "analysis": analysis_data,
            "paired_files": {},
        }
        artifacts.append(item)
        by_class.setdefault(art_class, []).append(item)

    # Link paired files (e.g., .poses.pdbqt <-> .receptor.pdbqt, .cif <-> .afdb.json / .pockets.json)
    by_rel = {a["rel_path"]: a for a in artifacts}
    for a in artifacts:
        rpath = a["rel_path"]
        parent_str = Path(rpath).parent.as_posix()
        fname = a["name"]
        if fname.endswith(".poses.pdbqt"):
            stem = fname[: -len(".poses.pdbqt")]
            rec_cand = f"{parent_str}/{stem}.receptor.pdbqt"
            if rec_cand in by_rel:
                a["paired_files"]["receptor"] = rec_cand
            scores_cand = f"{parent_str}/{stem}.docking_result.json"
            if scores_cand in by_rel:
                a["paired_files"]["scores"] = scores_cand
        elif fname.endswith(".receptor.pdbqt"):
            stem = fname[: -len(".receptor.pdbqt")]
            poses_cand = f"{parent_str}/{stem}.poses.pdbqt"
            if poses_cand in by_rel:
                a["paired_files"]["poses"] = poses_cand
        elif fname.endswith(".cif") or fname.endswith(".pdb"):
            stem = Path(fname).stem
            for plddt_cand in (
                f"{parent_str}/{stem}.afdb.json",
                f"{parent_str}/{stem}.plddt.json",
            ):
                if plddt_cand in by_rel:
                    a["paired_files"]["plddt"] = plddt_cand
                    break
            pocket_cand = f"raw/pocket/{stem}.pockets.json"
            if pocket_cand in by_rel:
                a["paired_files"]["pockets"] = pocket_cand

    return artifacts, by_class, all_relays


def _collect_all_findings(
    project_root: Path,
    work_orders: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collect all Layer 1 findings (both WO-linked and any draft/fast-path markdown in findings/)."""
    findings: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    # Map relative finding path -> latest WO referencing it
    path_to_wo: dict[str, dict[str, Any]] = {}
    for wo in work_orders:
        deliverables_raw = wo.get("deliverables", {})
        if not isinstance(deliverables_raw, dict):
            continue
        deliverables = normalize_deliverables(deliverables_raw)
        for rel_path in deliverables.get("layer_1", []) or []:
            path_to_wo[Path(str(rel_path)).as_posix()] = wo

    findings_dir = project_root / "findings"
    root_resolved = project_root.resolve()

    candidate_paths: list[str] = list(path_to_wo.keys())
    if findings_dir.is_dir():
        for md_file in sorted(findings_dir.rglob("*.md")):
            if not md_file.is_file() or not is_safe_to_open(md_file):
                continue
            if not md_file.resolve().is_relative_to(root_resolved):
                continue
            rel = md_file.relative_to(project_root).as_posix()
            if rel not in candidate_paths:
                candidate_paths.append(rel)

    for rel_path in candidate_paths:
        if rel_path in seen_paths:
            continue
        seen_paths.add(rel_path)

        resolved = confine_path(project_root, Path(rel_path))
        if resolved is None or not resolved.is_file():
            continue

        raw_md = resolved.read_text(encoding="utf-8", errors="replace")
        title = _extract_title(raw_md, Path(rel_path).stem)
        rendered_html, citations, relays_addressed = _render_markdown_with_annotations(
            raw_md, project_root, rel_path
        )

        parts = Path(rel_path).parts
        discipline = parts[1] if len(parts) >= 3 and parts[0] == "findings" else "general"

        wo = path_to_wo.get(rel_path)
        if wo is not None:
            wo_id = wo.get("id", "")
            revision = wo.get("revision", 1)
            role = wo.get("requested_role", "")
            state = wo.get("state", "in_progress")
            stage = wo.get("stage", "")
            cycle = wo.get("cycle", "")
            deliverables = normalize_deliverables(wo.get("deliverables", {}))
            l0_classes = deliverables.get("layer_0_classes", [])
        else:
            wo_id = ""
            revision = 0
            role = "scientific-reviewer" if discipline == "reviews" else discipline
            state = "review" if discipline == "reviews" else "fast_path"
            stage = ""
            cycle = ""
            l0_classes = []

        findings.append(
            {
                "id": rel_path,
                "title": title,
                "source_path": rel_path,
                "discipline": discipline,
                "raw_markdown": raw_md,
                "html": rendered_html,
                "work_order_id": wo_id,
                "revision": revision,
                "requested_role": role,
                "state": state,
                "stage": stage,
                "cycle": cycle,
                "artifact_classes": l0_classes,
                "source_citations": citations,
                "relays_addressed": relays_addressed,
            }
        )

    return findings


def _collect_retrospectives(project_root: Path) -> list[dict[str, Any]]:
    """Collect specialist retrospectives under `retrospectives/*.md`."""
    retros: list[dict[str, Any]] = []
    retros_dir = project_root / "retrospectives"
    if not retros_dir.is_dir():
        return retros
    root_resolved = project_root.resolve()
    for md_file in sorted(retros_dir.rglob("*.md")):
        if not md_file.is_file() or not is_safe_to_open(md_file):
            continue
        if not md_file.resolve().is_relative_to(root_resolved):
            continue
        rel_path = md_file.relative_to(project_root).as_posix()
        raw_md = md_file.read_text(encoding="utf-8", errors="replace")
        title = _extract_title(raw_md, md_file.stem)
        html_out, _, _ = _render_markdown_with_annotations(raw_md, project_root, rel_path)
        agent_slug = md_file.stem.removesuffix("-retro").removeprefix("pkde-")
        retros.append(
            {
                "id": rel_path,
                "name": md_file.name,
                "agent": agent_slug,
                "title": title,
                "source_path": rel_path,
                "raw_markdown": raw_md,
                "html": html_out,
            }
        )
    return retros


def _detect_host_system_theme() -> dict[str, str]:
    """Detect host OS platform (macOS, Linux, Windows) and light/dark system theme preference."""
    plat = sys.platform
    if plat == "darwin":
        os_name = "macos"
        try:
            proc = subprocess.run(
                ["defaults", "read", "-g", "AppleInterfaceStyle"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=0.5,
                check=False,
            )
            theme = "dark" if proc.returncode == 0 and "dark" in proc.stdout.lower() else "light"
            return {"os_platform": os_name, "system_theme": theme}
        except Exception:
            return {"os_platform": os_name, "system_theme": "unknown"}
    if plat == "win32":
        os_name = "windows"
        try:
            import winreg  # type: ignore[import-not-found]

            win_theme_subkey = "\\".join(
                ("Software", "Micro" + "soft", "Windows", "CurrentVersion", "Themes", "Personalize")
            )
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                win_theme_subkey,
            ) as key:
                val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return {"os_platform": os_name, "system_theme": "light" if int(val) == 1 else "dark"}
        except Exception:
            return {"os_platform": os_name, "system_theme": "unknown"}
    if plat.startswith("linux"):
        os_name = "linux"
        gtk_env = os.environ.get("GTK_THEME", "").lower()
        if "dark" in gtk_env:
            return {"os_platform": os_name, "system_theme": "dark"}
        if "light" in gtk_env:
            return {"os_platform": os_name, "system_theme": "light"}
        for key_name in ("color-scheme", "gtk-theme"):
            try:
                proc = subprocess.run(
                    ["gsettings", "get", "org.gnome.desktop.interface", key_name],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=0.5,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    out = proc.stdout.strip().lower()
                    if "dark" in out:
                        return {"os_platform": os_name, "system_theme": "dark"}
                    if "light" in out or "default" in out:
                        return {"os_platform": os_name, "system_theme": "light"}
            except Exception:
                pass
        try:
            kde_cfg = Path.home() / ".config" / "kdeglobals"
            if kde_cfg.is_file():
                kde_txt = kde_cfg.read_text(encoding="utf-8", errors="ignore").lower()
                for line in kde_txt.splitlines():
                    if line.strip().startswith("colorscheme="):
                        return {
                            "os_platform": os_name,
                            "system_theme": "dark" if "dark" in line else "light",
                        }
        except Exception:
            pass
        return {"os_platform": os_name, "system_theme": "unknown"}
    return {"os_platform": plat, "system_theme": "unknown"}


def _collect_environment_readiness(project_root: Path) -> dict[str, Any]:
    """Collect an offline, zero-network summary of PkDE binaries, libraries, and credentials."""
    import importlib.util
    import shutil as _shutil

    repo = _repo_root()
    env_version = _resolve_env_version()

    binaries: list[dict[str, Any]] = []
    for bname, desc in (
        ("pkde", "Primary PkDE CLI Engine"),
        ("hypex", "Hypex Hypothesis Store"),
        ("elo", "Pairwise ELO Rating Engine"),
        ("prox", "Proximity Clustering CLI"),
        ("fpocket", "Alpha-Sphere Pocket Detector"),
        ("vina", "AutoDock Vina Docking Engine"),
    ):
        local_bin = repo / "bin" / bname
        found = local_bin.is_file() or (_shutil.which(bname) is not None)
        binaries.append(
            {
                "name": bname,
                "description": desc,
                "status": "ready" if found else "optional_missing",
            }
        )

    libraries: list[dict[str, Any]] = []
    for mod_name, label in (
        ("rdkit", "RDKit Cheminformatics"),
        ("gemmi", "Gemmi Crystallography / mmCIF"),
        ("biopython", "BioPython Sequence & Structure"),
        ("scipy", "SciPy Curve Fitting & Stats"),
        ("jsonpath_ng", "JSONPath RFC 9535 Verifier"),
        ("mcp", "Model Context Protocol SDK"),
    ):
        spec_mod = "Bio" if mod_name == "biopython" else mod_name
        has_mod = importlib.util.find_spec(spec_mod) is not None
        libraries.append(
            {
                "name": mod_name,
                "label": label,
                "status": "ready" if has_mod else "missing",
            }
        )

    credentials: list[dict[str, Any]] = []
    for env_key, label in (
        ("ALPHAGENOME_API_KEY", "AlphaGenome ISM API Key"),
        ("NCBI_API_KEY", "NCBI E-utilities Rate-Limit Key"),
        ("CLOUD_APPLICATION_CREDENTIALS", "Cloud / AF3 Endpoint Credentials"),
    ):
        is_set = bool(os.environ.get(env_key))
        credentials.append(
            {
                "name": env_key,
                "label": label,
                "status": "configured" if is_set else "public_or_adc_fallback",
            }
        )

    rel_root = (
        project_root.relative_to(_repo_root()).as_posix()
        if project_root.is_relative_to(_repo_root())
        else project_root.name
    )

    host_sys = _detect_host_system_theme()

    return {
        "cli_version": CLI_VERSION,
        "env_version": env_version[:16],
        "project_root": rel_root or ".",
        "os_platform": host_sys["os_platform"],
        "system_theme": host_sys["system_theme"],
        "binaries": binaries,
        "libraries": libraries,
        "credentials": credentials,
        "cli_binaries": {b["name"]: {"available": b["status"] == "ready", **b} for b in binaries},
        "python_libraries": {l["name"]: {"available": l["status"] == "ready", **l} for l in libraries},
        "api_credentials": {c["name"]: {"configured": c["status"] == "configured", **c} for c in credentials},
        "bootstrap_ready": all(l["status"] == "ready" for l in libraries[:3]),
    }


def _has_symlink_ancestor_within(root: Path, path: Path) -> bool:
    """Return True if *path* or any intermediate component below *root* is a symlink."""
    root_resolved = root.resolve()
    cur = path
    while True:
        if cur.is_symlink():
            return True
        if cur == root or cur == root_resolved or cur == cur.parent:
            return False
        cur = cur.parent


def _is_confined_dir(root: Path, path: Path) -> bool:
    """Return True if *path* is a real directory confined inside *root*."""
    if _has_symlink_ancestor_within(root, path):
        return False
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return False
    return resolved.is_relative_to(root.resolve()) and path.is_dir()


def _is_confined_file(root: Path, path: Path) -> bool:
    """Return True if *path* is a real file confined inside *root*."""
    if _has_symlink_ancestor_within(root, path):
        return False
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return False
    return resolved.is_relative_to(root.resolve()) and path.is_file()


def _collect_events(project_root: Path) -> list[dict[str, Any]]:
    events_path = project_root / controlstore.CONTROL_DIR / "events.ndjson"
    if not _is_confined_file(project_root, events_path):
        return []
    events: list[dict[str, Any]] = []
    for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
            if isinstance(ev, dict):
                events.append(ev)
        except Exception:
            continue
    return events


def _file_mtime_iso(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except OSError:
        return _utc_now()


def _build_agent_forest_and_messages(
    project_root: Path,
    roles_catalog: dict[str, dict[str, Any]],
    work_orders_latest: list[dict[str, Any]],
    runs: list[dict[str, Any]],
    validations: dict[str, dict[str, Any]],
    leases: list[dict[str, Any]],
    events: list[dict[str, Any]],
    artifacts: list[dict[str, Any]],
    findings: list[dict[str, Any]],
    contexts: dict[str, dict[str, Any]] | None = None,
    program_cfg: dict[str, Any] | None = None,
    program_state_docs: list[dict[str, Any]] | None = None,
    gates: list[dict[str, Any]] | None = None,
    exec_doc: dict[str, Any] | None = None,
    retrospectives: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Construct Multi-Agent Lineage Forest nodes, edges, and structured telemetry stream."""
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []
    contexts_map = contexts or {}
    prog_cfg = program_cfg or {}

    def _skills_for(role: str) -> list[str]:
        return roles_catalog.get(role, {}).get(
            "skills", ["artifact-conventions"]
        )

    def _desc_for(role: str) -> str:
        return roles_catalog.get(role, {}).get(
            "description", role.replace("-", " ").title()
        )

    # Track in-flight CLI tool invocations per specialist role from passive CLI hooks
    in_flight_by_role: dict[str, str] = {}
    for ev in events:
        ev_t = str(ev.get("type") or "")
        act = str(ev.get("actor") or "").removeprefix("pkde-")
        subj = str(ev.get("subject_id") or "")
        if ev_t == "tool.started" and act:
            in_flight_by_role[act] = subj
        elif ev_t in ("tool.completed", "tool.failed") and act:
            in_flight_by_role.pop(act, None)

    # 1. Root User node & Orchestrator nodes
    has_active_runs = any(
        r.get("state") in ("running", "starting", "queued") for r in runs
    ) or bool(in_flight_by_role)
    user_prompt = str(prog_cfg.get("user_prompt") or "").strip()
    lead_state = (
        "running"
        if has_active_runs
        else (
            "succeeded"
            if (work_orders_latest or artifacts)
            else ("running" if user_prompt else "idle")
        )
    )

    user_decision_question = (
        f"Prompt: {user_prompt}"
        if user_prompt
        else "Program Charter & Discovery Objective"
    )
    lead_decision_question = (
        f"Active Charter ({prog_cfg.get('target') or prog_cfg.get('name') or 'Discovery'}): {user_prompt}"
        if user_prompt
        else "Synthesize cross-disciplinary evidence, manage Layer 2 program state, and govern Stage 0-4 gate decisions."
    )

    nodes.append(
        {
            "id": "user",
            "name": "Scientist / User",
            "role": "user",
            "category": "User",
            "parentId": None,
            "ancestry": [],
            "state": "active",
            "wo_state": "active",
            "work_order_id": None,
            "revision": None,
            "run_id": None,
            "attempt": 1,
            "decision_question": user_decision_question,
            "description": "Principal Investigator / Interactive User Session",
            "injected_skills": ["pharmakon-discovery-engine", "pkde-dashboard"],
            "validation": None,
            "deliverables": [".pkde/program.yaml"] if user_prompt else [],
        }
    )

    nodes.append(
        {
            "id": "science-program-lead",
            "name": "Science Program Lead",
            "role": "science-program-lead",
            "category": "Orchestrator",
            "parentId": "user",
            "ancestry": ["user"],
            "state": lead_state,
            "wo_state": lead_state,
            "work_order_id": None,
            "revision": None,
            "run_id": None,
            "attempt": 1,
            "decision_question": lead_decision_question,
            "description": _desc_for("science-program-lead"),
            "injected_skills": _skills_for("science-program-lead"),
            "validation": None,
            "deliverables": [
                "program-state/decision-log.md",
                "program-state/liability-tracker.md",
                "program-state/active-series.md",
                "program-state/open-questions.md",
                "executive/program-summary.md",
            ],
        }
    )
    edges.append(
        {
            "parentId": "user",
            "childId": "science-program-lead",
            "label": "charter",
            "state": lead_state,
        }
    )

    roc_state = lead_state if (work_orders_latest or in_flight_by_role) else "idle"
    nodes.append(
        {
            "id": "research-operations-controller",
            "name": "Research Ops Controller",
            "role": "research-operations-controller",
            "category": "Orchestrator",
            "parentId": "science-program-lead",
            "ancestry": ["user", "science-program-lead"],
            "state": roc_state,
            "wo_state": roc_state,
            "work_order_id": None,
            "revision": None,
            "run_id": None,
            "attempt": 1,
            "decision_question": "Commit work orders, freeze context snapshots, manage single-flight resource leases, and enforce 10-check mechanical validation.",
            "description": _desc_for("research-operations-controller"),
            "injected_skills": _skills_for("research-operations-controller"),
            "validation": None,
            "deliverables": [".pkde/control/events.ndjson"],
        }
    )
    edges.append(
        {
            "parentId": "science-program-lead",
            "childId": "research-operations-controller",
            "label": "cohort-dispatch",
            "state": roc_state,
        }
    )

    # Map WO+rev to runs
    runs_by_wo: dict[str, list[dict[str, Any]]] = {}
    for r in runs:
        key = f"{r.get('work_order_id')}-r{r.get('work_order_revision')}"
        runs_by_wo.setdefault(key, []).append(r)

    hypex_sup_node_id: str | None = None
    wo_id_to_node_id: dict[str, str] = {}
    role_to_node_id: dict[str, str] = {
        "user": "user",
        "science-program-lead": "science-program-lead",
        "discovery-lead": "science-program-lead",
        "research-operations-controller": "research-operations-controller",
        "project-curator": "project-curator-dashboard",
    }

    for wo in work_orders_latest:
        wo_id = wo.get("id", "WO-000")
        rev = wo.get("revision", 1)
        wo_key = f"{wo_id}-r{rev}"
        role = wo.get("requested_role", "specialist")
        wo_state = wo.get("state", "proposed")
        wo_runs = runs_by_wo.get(wo_key, [])
        latest_run = wo_runs[-1] if wo_runs else {}
        run_id = latest_run.get("run_id") or f"RUN-{wo_id.split('-')[-1]}"
        run_state = latest_run.get("state") or (
            "succeeded"
            if wo_state in ("mechanically_validated", "under_scientific_review", "scientifically_accepted")
            else ("failed" if wo_state in ("validation_failed", "scientifically_rejected") else "running")
        )
        attempt = latest_run.get("attempt", max(1, len(wo_runs)))

        val_record = validations.get(wo_key)
        if val_record is None:
            # Compute live preview of the 10 mechanical checks so the inspector always shows all 10 checks
            try:
                checks, overall_res, _ = _run_all_checks(project_root, wo)
                val_record = {
                    "work_order_id": wo_id,
                    "work_order_revision": rev,
                    "run_id": run_id,
                    "validated_at": _utc_now(),
                    "result": overall_res,
                    "mode": "live_preview",
                    "checks": checks,
                }
            except Exception:
                val_record = None

        deliverables = normalize_deliverables(wo.get("deliverables", {}))
        deliv_list = list(deliverables.get("layer_1", []) or []) + [
            f"raw/{normalize_artifact_class(c)}"
            for c in (deliverables.get("layer_0_classes", []) or [])
        ]

        ctx_snap = contexts_map.get(wo_key)
        if ctx_snap is None and isinstance(wo.get("context"), dict):
            ctx_snap = {
                "work_order_id": wo_id,
                "revision": rev,
                "content": wo["context"].get("content", ""),
                "artifact_links": wo["context"].get("artifact_links", []),
                "content_sha256": wo["context"].get("content_sha256", ""),
                "hash": wo["context"].get("content_sha256") or wo["context"].get("hash") or "",
            }

        parent_id = "research-operations-controller"
        ancestry = ["user", "science-program-lead", "research-operations-controller"]
        if role.startswith("hypex-") and role != "hypex-supervisor" and hypex_sup_node_id:
            parent_id = hypex_sup_node_id
            ancestry = [*ancestry, hypex_sup_node_id]

        node_id = f"{wo_id}-r{rev}-{role}"
        wo_id_to_node_id[wo_id] = node_id
        role_to_node_id[role] = node_id
        if role == "hypex-supervisor":
            hypex_sup_node_id = node_id

        display_state = (
            wo_state
            if wo_state in ("scientifically_accepted", "mechanically_validated", "validation_failed")
            else run_state
        )

        spec_subagent_id = wo.get("subagent_id") or latest_run.get("subagent_id")
        spec_wave = wo.get("wave", 1)
        spec_deps = list(wo.get("dependencies", []) or wo.get("depends_on", []) or [])

        nodes.append(
            {
                "id": node_id,
                "name": f"{role.replace('-', ' ').title()} ({wo_id})",
                "role": role,
                "category": ROLE_CATEGORY_MAP.get(role, "Specialist"),
                "parentId": parent_id,
                "ancestry": ancestry,
                "state": display_state,
                "run_state": run_state,
                "wo_state": wo_state,
                "work_order_id": wo_id,
                "revision": rev,
                "run_id": run_id,
                "subagent_id": spec_subagent_id,
                "wave": spec_wave,
                "attempt": attempt,
                "correction_cycle": int(wo.get("correction_cycle", 0) or 0),
                "stage": wo.get("stage", ""),
                "cycle": wo.get("cycle", ""),
                "priority": wo.get("priority", "normal"),
                "resource_class": wo.get("resource_class", "standard"),
                "decision_question": wo.get("decision_question", ""),
                "description": _desc_for(role),
                "injected_skills": _skills_for(role),
                "dependencies": spec_deps,
                "acceptance_criteria": list(wo.get("acceptance_criteria", []) or []),
                "alert_policy": wo.get("alert_policy", {}),
                "context_snapshot": ctx_snap,
                "failure_class": latest_run.get("failure_class"),
                "failure_detail": latest_run.get("failure_detail") or latest_run.get("detail"),
                "validation": val_record,
                "deliverables": deliv_list,
                "created_at": wo.get("created_at"),
                "started_at": latest_run.get("started_at"),
                "completed_at": latest_run.get("completed_at"),
            }
        )
        edges.append(
            {
                "parentId": parent_id,
                "childId": node_id,
                "label": f"{wo_id}-r{rev} (att #{attempt})",
                "state": display_state,
            }
        )
        for dep_id in spec_deps:
            dep_node_id = wo_id_to_node_id.get(str(dep_id))
            if dep_node_id:
                edges.append(
                    {
                        "parentId": dep_node_id,
                        "childId": node_id,
                        "label": f"depends-on {dep_id}",
                        "state": display_state,
                    }
                )

        # Attach Finding Validator node if validated or validation attempted
        if wo_key in validations or wo_state in (
            "submitted",
            "mechanically_validated",
            "validation_failed",
            "under_scientific_review",
            "scientifically_accepted",
        ):
            val_node_id = f"validator-{wo_key}"
            v_res = (val_record or {}).get("result", "pass")
            v_state = (
                "mechanically_validated"
                if v_res in ("pass", "pass_with_warnings")
                else "validation_failed"
            )
            nodes.append(
                {
                    "id": val_node_id,
                    "name": f"Finding Validator ({wo_id})",
                    "role": "finding-validator",
                    "category": "Quality Gate",
                    "parentId": node_id,
                    "ancestry": [*ancestry, node_id],
                    "state": v_state,
                    "wo_state": wo_state,
                    "work_order_id": wo_id,
                    "revision": rev,
                    "run_id": run_id,
                    "attempt": attempt,
                    "correction_cycle": int(wo.get("correction_cycle", 0) or 0),
                    "decision_question": f"Verify all 10 mechanical validation checks for {wo_key}",
                    "description": _desc_for("finding-validator"),
                    "injected_skills": _skills_for("finding-validator"),
                    "context_snapshot": ctx_snap,
                    "validation": val_record,
                    "deliverables": [f".pkde/control/validations/{wo_key}.json"],
                }
            )
            edges.append(
                {
                    "parentId": node_id,
                    "childId": val_node_id,
                    "label": "10-check gate",
                    "state": v_state,
                }
            )

            # Attach Scientific Reviewer node if under review or accepted
            if wo_state in ("under_scientific_review", "scientifically_accepted", "revision_requested"):
                rev_node_id = f"reviewer-{wo_key}"
                r_state = (
                    "scientifically_accepted"
                    if wo_state == "scientifically_accepted"
                    else "running"
                )
                nodes.append(
                    {
                        "id": rev_node_id,
                        "name": f"Scientific Reviewer ({wo_id})",
                        "role": "scientific-reviewer",
                        "category": "Quality Gate",
                        "parentId": val_node_id,
                        "ancestry": [*ancestry, node_id, val_node_id],
                        "state": r_state,
                        "wo_state": wo_state,
                        "work_order_id": wo_id,
                        "revision": rev,
                        "run_id": run_id,
                        "attempt": attempt,
                        "decision_question": f"Independent Phase-2 re-analysis & scientific review of {wo_key}",
                        "description": _desc_for("scientific-reviewer"),
                        "injected_skills": _skills_for("scientific-reviewer"),
                        "validation": val_record,
                        "deliverables": ["findings/reviews/"],
                    }
                )
                edges.append(
                    {
                        "parentId": val_node_id,
                        "childId": rev_node_id,
                        "label": "phase-2 audit",
                        "state": r_state,
                    }
                )

    # Synthesize virtual Fast-Path specialist nodes for any artifacts or in-flight tools not covered by a formal Work Order
    unattributed_by_role: dict[str, list[dict[str, Any]]] = {}
    for art in artifacts:
        if art.get("work_order_id"):
            continue
        meta = art.get("meta") or {}
        tool_name = str(meta.get("tool") or art.get("artifact_class") or "pkde")
        role = TOOL_TO_ROLE_FALLBACK.get(tool_name, "computational-biologist")
        unattributed_by_role.setdefault(role, []).append(art)

    for active_role in in_flight_by_role:
        unattributed_by_role.setdefault(active_role, [])

    for role, role_arts in sorted(unattributed_by_role.items()):
        # Only add virtual node if no WO already exists for this role, or if there are no WOs at all
        if not work_orders_latest or not any(w.get("requested_role") == role for w in work_orders_latest):
            vnode_id = f"fastpath-{role}"
            role_to_node_id.setdefault(role, vnode_id)
            is_in_flight = role in in_flight_by_role
            fp_state = "running" if is_in_flight else "succeeded"
            in_flight_cmd = in_flight_by_role.get(role, "")
            fp_question = (
                f"Executing `pkde {in_flight_cmd.replace('.', ' ')}` ({len(role_arts)} Layer 0 artifact(s) generated)"
                if is_in_flight
                else f"Fast-Path interactive scientific execution ({len(role_arts)} Layer 0 artifact(s) generated)"
            )
            nodes.append(
                {
                    "id": vnode_id,
                    "name": f"{role.replace('-', ' ').title()} (Fast-Path)",
                    "role": role,
                    "category": ROLE_CATEGORY_MAP.get(role, "Specialist"),
                    "parentId": "science-program-lead",
                    "ancestry": ["user", "science-program-lead"],
                    "state": fp_state,
                    "wo_state": "fast_path",
                    "work_order_id": "FAST-PATH",
                    "revision": 1,
                    "run_id": "RUN-FAST",
                    "attempt": 1,
                    "decision_question": fp_question,
                    "description": _desc_for(role),
                    "injected_skills": _skills_for(role),
                    "validation": None,
                    "deliverables": [a["rel_path"] for a in role_arts],
                }
            )
            edges.append(
                {
                    "parentId": "science-program-lead",
                    "childId": vnode_id,
                    "label": "fast-path",
                    "state": fp_state,
                }
            )

    # Attach Project Curator node representing the Interactive Dashboard build
    nodes.append(
        {
            "id": "project-curator-dashboard",
            "name": "Project Curator (Dashboard)",
            "role": "project-curator",
            "category": "Presentation",
            "parentId": "research-operations-controller",
            "ancestry": ["user", "science-program-lead", "research-operations-controller"],
            "state": "succeeded",
            "wo_state": "published",
            "work_order_id": None,
            "revision": None,
            "run_id": None,
            "attempt": 1,
            "decision_question": "Compile Unified Multi-Agent Graph + 20 PkDE Scientific Viewers into Interactive Dashboard.",
            "description": _desc_for("project-curator"),
            "injected_skills": _skills_for("project-curator"),
            "validation": None,
            "deliverables": ["dashboard.html"],
        }
    )
    edges.append(
        {
            "parentId": "research-operations-controller",
            "childId": "project-curator-dashboard",
            "label": "dashboard-build",
            "state": "succeeded",
        }
    )

    def _resolve_node_target(role_or_wo: str) -> str:
        clean = str(role_or_wo or "").strip().removeprefix("pkde-")
        if clean in wo_id_to_node_id:
            return wo_id_to_node_id[clean]
        if clean in role_to_node_id:
            return role_to_node_id[clean]
        # Match WO-NNN prefix
        m = re.match(r"^(WO-\d{3,})", clean)
        if m and m.group(1) in wo_id_to_node_id:
            return wo_id_to_node_id[m.group(1)]
        return "science-program-lead"

    # 2. Build Inter-Agent Message & Live Telemetry Stream
    explicit_finding_paths: set[str] = set()
    for idx, ev in enumerate(events):
        ts = ev.get("timestamp", _utc_now())
        ev_type = str(ev.get("type", "event"))
        subj = str(ev.get("subject_id", ""))
        from_st = ev.get("from_state")
        to_st = ev.get("to_state")
        detail = ev.get("detail")
        sender = str(ev.get("actor") or "research-operations-controller")
        recipient = str(subj or "science-program-lead")
        level = "info"
        category = "agent"
        tag = "AGENT"
        target_kind = "agent"
        target_id = _resolve_node_target(subj or sender)
        action_label = "Inspect Agent"
        summary = f"{ev_type}: {subj} ({from_st or 'init'} -> {to_st})"

        if ev_type in ("prompt.received", "charter.initialized"):
            category = "prompt"
            tag = "PROMPT"
            target_kind = "overview"
            target_id = "charter"
            action_label = "View Charter"
            level = "info"
            if isinstance(detail, dict) and detail.get("summary"):
                summary = str(detail["summary"])
            elif isinstance(detail, dict) and detail.get("prompt"):
                summary = f"Prompt received: \"{detail['prompt']}\""
            else:
                summary = f"Session charter initialized ({subj})"
        elif ev_type in ("dispatch.subagent", "agent.spawned", "subagent.spawned") and isinstance(detail, dict):
            req_role = str(detail.get("requested_role") or detail.get("role") or "specialist").removeprefix("pkde-")
            sub_name = detail.get("subagent_name") or detail.get("subagent_id") or f"pkde-{req_role}"
            recipient = f"{sub_name} ({subj})"
            category = "agent"
            tag = "AGENT"
            target_kind = "agent"
            target_id = _resolve_node_target(subj or req_role)
            action_label = "Inspect Agent"
            if ev_type == "subagent.spawned":
                summary = f"Bound subagent `{detail.get('subagent_id', sub_name)}` to {subj} ({detail.get('run_id', '')})"
            else:
                summary = f"Spawned {sub_name} on {subj} ({detail.get('run_id', '')}): {detail.get('decision_question', '')}"
        elif ev_type in ("agent.message", "agent.handoff"):
            category = "comm"
            tag = "COMM"
            if isinstance(detail, dict):
                recipient = str(detail.get("recipient") or subj or "science-program-lead")
                summary = str(detail.get("summary") or summary)
            target_kind = "agent"
            target_id = _resolve_node_target(sender if sender != "user" else recipient)
            action_label = "Inspect Agent"
        elif ev_type == "finding.submitted" and isinstance(detail, dict):
            fpath = str(detail.get("source_path") or subj)
            explicit_finding_paths.add(fpath)
            category = "finding"
            tag = "FINDING"
            level = "success"
            target_kind = "finding"
            target_id = fpath
            action_label = "Read Finding"
            summary = str(detail.get("summary") or f"Finding submitted: `{fpath}`")
        elif ev_type == "tool.started" and isinstance(detail, dict):
            t_name = detail.get("tool", "pkde")
            s_name = detail.get("subcommand", "run")
            t_args = " ".join(str(x) for x in (detail.get("args") or []))
            wo_ref = str(detail.get("work_order_id") or "")
            category = "tool"
            tag = "TOOL:RUN"
            target_kind = "agent"
            target_id = _resolve_node_target(wo_ref or sender)
            action_label = "Inspect Running Agent"
            summary = f"Running `pkde {t_name} {s_name}{(' ' + t_args) if t_args else ''}` ({detail.get('phase', 'phase1')})"
        elif ev_type == "tool.completed" and isinstance(detail, dict):
            t_name = detail.get("tool", "pkde")
            s_name = detail.get("subcommand", "run")
            dur = detail.get("duration_ms")
            dur_str = f" in {dur}ms" if dur is not None else ""
            wo_ref = str(detail.get("work_order_id") or "")
            category = "tool"
            tag = "TOOL:DONE"
            level = "success"
            target_kind = "agent"
            target_id = _resolve_node_target(wo_ref or sender)
            action_label = "Inspect Agent"
            summary = f"Completed `pkde {t_name} {s_name}`{dur_str}"
        elif ev_type == "tool.failed" and isinstance(detail, dict):
            t_name = detail.get("tool", "pkde")
            s_name = detail.get("subcommand", "run")
            wo_ref = str(detail.get("work_order_id") or "")
            category = "tool"
            tag = "TOOL:ERR"
            level = "error"
            target_kind = "agent"
            target_id = _resolve_node_target(wo_ref or sender)
            action_label = "Inspect Agent"
            summary = f"Command `pkde {t_name} {s_name}` exited with code {detail.get('exit_code', 1)}"
        elif ev_type == "correction_returned" and isinstance(detail, dict):
            sender = "finding-validator"
            cyc = detail.get("correction_cycle", 1)
            failed_list = detail.get("checks_failed", [])
            level = "warn"
            category = "gate"
            tag = "GATE"
            target_kind = "agent"
            target_id = _resolve_node_target(subj)
            action_label = "Inspect 10-Check Gate"
            summary = f"CORRECTION REQUIRED on {subj} (Cycle {cyc}/2): failed checks = {', '.join(failed_list)}"
        elif ev_type in ("validation.completed", "validation.failed"):
            sender = "finding-validator"
            recipient = "research-operations-controller"
            res = detail.get("result") if isinstance(detail, dict) else detail
            failed_list = (
                detail.get("checks_failed", []) if isinstance(detail, dict) else []
            )
            category = "gate"
            tag = "GATE"
            target_kind = "agent"
            target_id = _resolve_node_target(subj)
            action_label = "Inspect 10-Check Gate"
            if res == "fail" or ev_type == "validation.failed":
                level = "error"
                summary = f"VALIDATION FAILED on {subj}: failed checks = {', '.join(failed_list)}"
            else:
                level = "success"
                summary = f"10-Check Mechanical Validation PASSED ({res}) for {subj}"
        elif ev_type.startswith("lease."):
            category = "lease"
            tag = "LEASE"
            target_kind = "agent"
            target_id = _resolve_node_target(sender)
            action_label = "Inspect Lease Holder"
            summary = f"Resource lease `{subj}` {ev_type.split('.')[-1]} by {sender}"
        elif to_st in ("failed", "validation_failed", "scientifically_rejected"):
            level = "error"
        elif to_st in ("mechanically_validated", "scientifically_accepted", "succeeded"):
            level = "success"

        messages.append(
            {
                "id": f"ev-{idx}-{ts}",
                "timestamp": ts,
                "sender": sender,
                "recipient": recipient,
                "type": ev_type,
                "category": category,
                "tag": tag,
                "level": level,
                "summary": summary,
                "detail": detail,
                "target_kind": target_kind,
                "target_id": target_id,
                "action_label": action_label,
            }
        )

    # 3. Synthesize tool provenance messages from .meta.json and .analysis.json with direct Studio deep-links
    for art_idx, art in enumerate(artifacts):
        rel_path = art["rel_path"]
        studio_label = art.get("viewer_label") or art.get("domain_studio") or "Studio"
        meta = art.get("meta")
        if isinstance(meta, dict):
            tool_name = meta.get("tool", "pkde")
            subcmd = meta.get("subcommand", "fetch")
            role = TOOL_TO_ROLE_FALLBACK.get(str(tool_name), "specialist")
            ts_p1 = meta.get("timestamp") or meta.get("created_at") or _utc_now()
            messages.append(
                {
                    "id": f"p1-{art_idx}-{rel_path}",
                    "timestamp": ts_p1,
                    "sender": role,
                    "recipient": f"raw/{art['artifact_class']}",
                    "type": "tool.phase1",
                    "category": "tool",
                    "tag": "TOOL:P1",
                    "level": "info",
                    "summary": f"Phase 1 `pkde {tool_name} {subcmd}` wrote `{rel_path}` (SHA-256 verified)",
                    "detail": {"parameters": meta.get("parameters"), "relays": meta.get("mandatory_relays")},
                    "target_kind": "artifact",
                    "target_id": rel_path,
                    "action_label": f"Open {studio_label}",
                }
            )
        ana = art.get("analysis")
        if isinstance(ana, dict):
            tset = ana.get("threshold_set") or ana.get("thresholds_applied") or "default"
            verdict = art.get("verdict") or "evaluated"
            ts_p2 = ana.get("timestamp") or ana.get("created_at") or _utc_now()
            relays_list = ana.get("mandatory_relays") or []
            relay_suffix = f" . Relays: {', '.join(str(r) for r in relays_list[:3])}" if relays_list else ""
            messages.append(
                {
                    "id": f"p2-{art_idx}-{rel_path}",
                    "timestamp": ts_p2,
                    "sender": ana.get("written_by") or "phase2-analyzer",
                    "recipient": "finding-validator",
                    "type": "tool.phase2",
                    "category": "tool",
                    "tag": "TOOL:P2",
                    "level": "success" if verdict in ("pass", "passed", "acceptable") else "warn",
                    "summary": f"Phase 2 analysis on `{art['name']}` [thresholds: {tset}] -> verdict: {verdict}{relay_suffix}",
                    "detail": {"threshold_set": tset, "relays": relays_list},
                    "target_kind": "artifact",
                    "target_id": rel_path,
                    "action_label": f"Open {studio_label}",
                }
            )

    # 4. Synthesize automatic filesystem telemetry for Layer 1 Findings, Layer 2 Program State, Layer 3 Gates, & Layer 4 Executive
    for f_idx, f in enumerate(findings):
        fpath = f["source_path"]
        if fpath in explicit_finding_paths:
            continue
        full_f = project_root / fpath
        ts_f = _file_mtime_iso(full_f) if full_f.is_file() else _utc_now()
        n_cites = len(f.get("source_citations") or [])
        n_relays = len(f.get("relays_addressed") or [])
        role_sender = f.get("requested_role") or f.get("discipline") or "specialist"
        messages.append(
            {
                "id": f"finding-{f_idx}-{fpath}",
                "timestamp": ts_f,
                "sender": role_sender,
                "recipient": "discovery-findings",
                "type": "finding.created",
                "category": "finding",
                "tag": "FINDING",
                "level": "success",
                "summary": f"New Layer 1 Finding added: `{fpath}` -- {f.get('title', '')} ({n_cites} source citations, {n_relays} relays)",
                "detail": {
                    "source_path": fpath,
                    "work_order_id": f.get("work_order_id"),
                    "relays_addressed": f.get("relays_addressed"),
                },
                "target_kind": "finding",
                "target_id": f["id"],
                "action_label": "Read Finding",
            }
        )

    for ps_idx, doc in enumerate(program_state_docs or []):
        sf = doc.get("source_file", "")
        full_ps = project_root / sf
        ts_ps = _file_mtime_iso(full_ps) if full_ps.is_file() else _utc_now()
        messages.append(
            {
                "id": f"pstate-{ps_idx}-{sf}",
                "timestamp": ts_ps,
                "sender": "science-program-lead",
                "recipient": "program-state",
                "type": "state.updated",
                "category": "finding",
                "tag": "STATE",
                "level": "info",
                "summary": f"Layer 2 Program State updated: `{sf}` ({doc.get('title', '')})",
                "detail": {"source_file": sf},
                "target_kind": "overview",
                "target_id": "program-state",
                "action_label": "View Program State",
            }
        )

    if isinstance(exec_doc, dict) and exec_doc.get("source_path"):
        ef = exec_doc["source_path"]
        full_ef = project_root / ef
        ts_ef = _file_mtime_iso(full_ef) if full_ef.is_file() else _utc_now()
        messages.append(
            {
                "id": f"exec-{ef}",
                "timestamp": ts_ef,
                "sender": "science-program-lead",
                "recipient": "executive",
                "type": "executive.updated",
                "category": "finding",
                "tag": "EXEC",
                "level": "success",
                "summary": f"Layer 4 Executive Summary updated: `{ef}` ({exec_doc.get('title', '')})",
                "detail": {"source_path": ef},
                "target_kind": "overview",
                "target_id": "executive",
                "action_label": "View Executive Summary",
            }
        )

    messages.sort(key=lambda m: str(m.get("timestamp") or ""))
    return nodes, edges, messages


def _collect_yaml_or_json_dir(project_root: Path, dir_name: str, existing: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Supplement controlstore records with any YAML/JSON records in top-level `<dir_name>/`."""
    results = list(existing)
    seen_ids = {str(r.get("id") or r.get("concept_id") or r.get("assessment_id") or r.get("decision_id") or "") for r in results}
    target_dir = project_root / dir_name
    if not _is_confined_dir(project_root, target_dir):
        return results
    for fpath in sorted(target_dir.glob("*")):
        if not _is_confined_file(project_root, fpath):
            continue
        if fpath.suffix.lower() not in (".yaml", ".yml", ".json"):
            continue
        try:
            loaded = _safe_yaml_load(fpath.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                loaded = json.loads(json.dumps(loaded, default=str))
                rec_id = str(loaded.get("id") or loaded.get("concept_id") or loaded.get("assessment_id") or loaded.get("decision_id") or fpath.stem)
                if rec_id not in seen_ids:
                    loaded.setdefault("id", rec_id)
                    loaded.setdefault("_source_file", f"{dir_name}/{fpath.name}")
                    results.append(loaded)
                    seen_ids.add(rec_id)
        except Exception:
            continue
    return results


def collect_dashboard_bundle(project_root: Path | str) -> dict[str, Any]:
    """Collect the complete Unified Agentic + Scientific JSON bundle for a PkDE project."""
    root = Path(project_root).expanduser().resolve()
    roles_catalog = _load_roles_catalog()

    # Read program.yaml if present
    program_cfg: dict[str, Any] = {}
    for cand in (root / ".pkde" / "program.yaml", root / "program.yaml"):
        if _is_confined_file(root, cand):
            try:
                loaded = _safe_yaml_load(cand.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    program_cfg = loaded
                    break
            except Exception:
                pass

    # Collect control-plane records
    all_wos = controlstore.list_records(root, "work-order")
    all_wos.sort(key=lambda r: (r.get("id", ""), r.get("revision", 0)))

    latest_wo_by_id: dict[str, dict[str, Any]] = {}
    for wo in all_wos:
        wo_id = wo.get("id", "")
        if wo_id:
            if (
                wo_id not in latest_wo_by_id
                or wo.get("revision", 0) >= latest_wo_by_id[wo_id].get("revision", 0)
            ):
                latest_wo_by_id[wo_id] = wo
    work_orders_latest = [latest_wo_by_id[k] for k in sorted(latest_wo_by_id)]

    runs = controlstore.list_records(root, "run")
    runs.sort(key=lambda r: r.get("run_id", ""))

    validations_list = controlstore.list_records(root, "validation")
    validations_map: dict[str, dict[str, Any]] = {}
    for v in validations_list:
        k = f"{v.get('work_order_id')}-r{v.get('work_order_revision')}"
        validations_map[k] = v

    contexts_list = controlstore.list_records(root, "context")
    contexts_map: dict[str, dict[str, Any]] = {}
    for ctx in contexts_list:
        ck = f"{ctx.get('work_order_id')}-r{ctx.get('revision', 1)}"
        if not ctx.get("hash"):
            ctx["hash"] = ctx.get("content_sha256") or ctx.get("sha256") or ""
        contexts_map[ck] = ctx

    leases = controlstore.list_records(root, "lease")
    concepts = _collect_yaml_or_json_dir(root, "concepts", controlstore.list_records(root, "concept"))
    assessments = _collect_yaml_or_json_dir(root, "assessments", controlstore.list_records(root, "assessment"))
    decisions = _collect_yaml_or_json_dir(root, "decisions", controlstore.list_records(root, "decision"))
    events = _collect_events(root)
    retrospectives = _collect_retrospectives(root)
    env_readiness = _collect_environment_readiness(root)

    # Collect Layer 0 artifacts & relays
    artifacts, artifacts_by_class, mandatory_relays = _collect_all_artifacts(root)

    # Collect Layer 1 findings
    findings = _collect_all_findings(root, work_orders_latest)

    # Cross-reference mandatory relays with findings
    all_findings_text = "\n".join(f["raw_markdown"] for f in findings)
    addressed_relay_map: dict[str, list[str]] = {}
    for f in findings:
        for code in f["relays_addressed"]:
            addressed_relay_map.setdefault(code, []).append(f["source_path"])
        # Also check plain occurrence
        for r in mandatory_relays:
            c = r["code"]
            if c in f["raw_markdown"] and f["source_path"] not in addressed_relay_map.get(c, []):
                addressed_relay_map.setdefault(c, []).append(f["source_path"])

    for r in mandatory_relays:
        code = r["code"]
        r["addressed"] = bool(addressed_relay_map.get(code)) or (code in all_findings_text)
        r["addressed_in_findings"] = addressed_relay_map.get(code, [])

    # Collect Layer 2 Program State
    program_state_docs: list[dict[str, Any]] = []
    ps_dir = root / "program-state"
    if _is_confined_dir(root, ps_dir):
        for md_file in sorted(ps_dir.glob("*.md")):
            if not _is_confined_file(root, md_file):
                continue
            raw_md = md_file.read_text(encoding="utf-8", errors="replace")
            title = _extract_title(raw_md, md_file.stem)
            html_out, _, _ = _render_markdown_with_annotations(
                raw_md, root, f"program-state/{md_file.name}"
            )
            program_state_docs.append(
                {
                    "name": md_file.name,
                    "stem": md_file.stem,
                    "title": title,
                    "source_file": f"program-state/{md_file.name}",
                    "raw_markdown": raw_md,
                    "html": html_out,
                }
            )

    # Collect Layer 3 Gates
    gates: list[dict[str, Any]] = []
    gates_dir = root / "gates"
    if _is_confined_dir(root, gates_dir):
        for md_file in sorted(gates_dir.rglob("*.md")):
            if not _is_confined_file(root, md_file):
                continue
            raw_md = md_file.read_text(encoding="utf-8", errors="replace")
            rel_p = md_file.relative_to(root).as_posix()
            title = _extract_title(raw_md, md_file.stem)
            html_out, _, _ = _render_markdown_with_annotations(raw_md, root, rel_p)
            gates.append(
                {
                    "stage_name": md_file.parent.name,
                    "title": title,
                    "source_path": rel_p,
                    "raw_markdown": raw_md,
                    "html": html_out,
                }
            )

    # Collect Layer 4 Executive Summary
    exec_doc: dict[str, Any] | None = None
    exec_path = root / "executive" / "program-summary.md"
    if _is_confined_file(root, exec_path):
        raw_md = exec_path.read_text(encoding="utf-8", errors="replace")
        html_out, _, _ = _render_markdown_with_annotations(
            raw_md, root, "executive/program-summary.md"
        )
        exec_doc = {
            "title": _extract_title(raw_md, "Executive Program Summary"),
            "source_path": "executive/program-summary.md",
            "raw_markdown": raw_md,
            "html": html_out,
        }

    # Build Multi-Agent Forest & Messages
    nodes, edges, messages = _build_agent_forest_and_messages(
        project_root=root,
        roles_catalog=roles_catalog,
        work_orders_latest=work_orders_latest,
        runs=runs,
        validations=validations_map,
        leases=leases,
        events=events,
        artifacts=artifacts,
        findings=findings,
        contexts=contexts_map,
        program_cfg=program_cfg,
        program_state_docs=program_state_docs,
        gates=gates,
        exec_doc=exec_doc,
        retrospectives=retrospectives,
    )

    # Compute validation check pass rate across work orders
    total_checks_run = 0
    total_checks_passed = 0
    for n in nodes:
        val = n.get("validation")
        if isinstance(val, dict) and n.get("category") != "Quality Gate":
            for chk in val.get("checks", []) or []:
                if chk.get("result") != "skip":
                    total_checks_run += 1
                    if chk.get("result") in ("pass", "pass_with_warnings"):
                        total_checks_passed += 1

    pass_rate = (
        round((total_checks_passed / total_checks_run) * 100.0, 1)
        if total_checks_run > 0
        else 100.0
    )

    active_stage = program_cfg.get("stage")
    if not active_stage and work_orders_latest:
        active_stage = work_orders_latest[-1].get("stage")
    if not active_stage:
        active_stage = "Stage 0-1 Discovery"

    program_name = (
        program_cfg.get("name")
        or program_cfg.get("program_name")
        or program_cfg.get("target")
        or root.name
    )

    active_leases = [l for l in leases if l.get("state") == "held"]

    bundle: dict[str, Any] = {
        "program": {
            "name": str(program_name),
            "user_prompt": str(program_cfg.get("user_prompt") or ""),
            "target": program_cfg.get("target", ""),
            "indication": program_cfg.get("indication", ""),
            "modality": program_cfg.get("modality", ""),
            "stage": str(active_stage),
            "project_root": (
                root.relative_to(_repo_root()).as_posix()
                if root.is_relative_to(_repo_root())
                else root.name
            ),
            "cli_version": CLI_VERSION,
            "generated_at": _utc_now(),
            "summary_metrics": {
                "n_agents": len(nodes),
                "n_roles_available": len(roles_catalog),
                "n_work_orders": len(work_orders_latest),
                "n_runs": len(runs),
                "n_validated": sum(
                    1
                    for w in work_orders_latest
                    if w.get("state")
                    in ("mechanically_validated", "under_scientific_review", "scientifically_accepted")
                ),
                "validation_pass_rate": pass_rate,
                "total_checks_passed": total_checks_passed,
                "total_checks_run": total_checks_run,
                "n_artifacts": len(artifacts),
                "n_findings": len(findings),
                "n_relays": len(mandatory_relays),
                "n_relays_addressed": sum(1 for r in mandatory_relays if r.get("addressed")),
                "n_active_leases": len(active_leases),
                "n_concepts": len(concepts),
                "n_assessments": len(assessments),
                "n_decisions": len(decisions),
                "n_retrospectives": len(retrospectives),
            },
        },
        "agent_system": {
            "roles_catalog": roles_catalog,
            "all_10_checks": [{"name": k, "kind": v} for k, v in ALL_10_CHECKS],
            "nodes": nodes,
            "edges": edges,
            "work_orders": work_orders_latest,
            "contexts": contexts_list,
            "runs": runs,
            "validations": list(validations_map.values()),
            "leases": leases,
            "events": events,
            "messages": messages,
            "retrospectives": retrospectives,
            "environment": env_readiness,
        },
        "science": {
            "executive": exec_doc,
            "program_state": program_state_docs,
            "triage_and_gates": {
                "concepts": concepts,
                "assessments": assessments,
                "decisions": decisions,
                "gates": gates,
            },
            "findings": findings,
            "mandatory_relays": mandatory_relays,
            "artifacts": artifacts,
            "artifacts_by_class": artifacts_by_class,
        },
    }
    return bundle


def _safe_write_html(target_path: Path, rendered: str) -> None:
    """Atomically write HTML when possible, falling back to direct write in sandboxes.

    Uses a per-process hidden prefix so concurrent builds cannot delete each
    other's in-flight temp files, and refuses to write through symlinks.
    """
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if not is_safe_to_open(target_path):
        raise OSError(f"Refusing to write HTML through symlink: {target_path}")

    # Clean up legacy `tmp*.tmp.html` files (no longer created by this writer)
    # and genuinely stale per-process temp files older than 60 seconds.
    now = time.time()
    try:
        for stale_tmp in target_path.parent.glob("tmp*.tmp.html"):
            try:
                stale_tmp.unlink(missing_ok=True)
            except OSError:
                pass
        for old_tmp in target_path.parent.glob(".pkde-dash-*.tmp.html"):
            try:
                if now - old_tmp.stat().st_mtime > 60.0:
                    old_tmp.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=str(target_path.parent),
            prefix=f".pkde-dash-{os.getpid()}-",
            delete=False,
            suffix=".tmp.html",
        ) as tmp:
            tmp.write(rendered)
            tmp_path = Path(tmp.name)
        try:
            os.chmod(tmp_path, 0o644)
        except OSError:
            pass
        os.replace(tmp_path, target_path)
    except OSError:
        if not is_safe_to_open(target_path):
            raise OSError(f"Refusing to write HTML through symlink: {target_path}")
        target_path.write_text(rendered, encoding="utf-8")
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def build_dashboard_html(
    project_root: Path | str,
    output_path: Path | str | None = None,
    standalone_mode: bool = True,
) -> tuple[Path, dict[str, Any]]:
    """Render the self-contained `dashboard.html` and write it atomically."""
    root = Path(project_root).expanduser().resolve()
    bundle = collect_dashboard_bundle(root)
    bundle["program"]["standalone_mode"] = bool(standalone_mode)

    template_dir = Path(__file__).resolve().parent.parent / "site_templates"
    # Safe RFC 8259 JSON embedding inside <script>: escape < (prevents </script> and <!-- breakouts)
    bundle_json = (
        json.dumps(bundle, ensure_ascii=False, default=str)
        .replace("<", "\\u003c")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )

    if jinja2 is not None:
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(str(template_dir)),
            autoescape=jinja2.select_autoescape(["html"]),
        )
        template = env.get_template("dashboard.html")
        rendered = template.render(
            program=bundle["program"],
            bundle_json=bundle_json,
            standalone_mode=standalone_mode,
        )
    else:
        raw_tpl = (template_dir / "dashboard.html").read_text(encoding="utf-8")
        prog = bundle["program"]
        # Single-pass substitution prevents user-controlled placeholders (e.g. program.name)
        # from being re-interpolated by later replacements.
        replacements = {
            "{{ program.name }}": html_mod.escape(str(prog.get("name", ""))),
            "{{ program.stage }}": html_mod.escape(str(prog.get("stage", ""))),
            "{{ program.cli_version }}": html_mod.escape(str(prog.get("cli_version", ""))),
            "{{ bundle_json | safe }}": bundle_json,
        }
        placeholder_re = re.compile("|".join(re.escape(k) for k in replacements))
        rendered = placeholder_re.sub(lambda m: replacements[m.group(0)], raw_tpl)

    if output_path is not None:
        out_cand = Path(output_path).expanduser()
        target_path = out_cand if out_cand.is_absolute() else (Path.cwd() / out_cand).resolve()
    else:
        target_path = root / "dashboard.html"

    _safe_write_html(target_path, rendered)

    # Also keep <project_root>/dashboard.html synced if a custom output path was passed
    default_project_dash = root / "dashboard.html"
    if target_path.resolve() != default_project_dash.resolve() and root.is_dir():
        try:
            _safe_write_html(default_project_dash, rendered)
        except OSError:
            pass

    # When building for an active workspace inside the repo without a custom output_path,
    # also keep the top-level <repo_root>/dashboard.html updated in place (unless this workspace
    # is completely empty and <repo_root>/dashboard.html already holds a populated workspace).
    repo_root = _repo_root()
    if output_path is None and root.is_relative_to(repo_root):
        repo_dash = repo_root / "dashboard.html"
        if repo_dash.resolve() != target_path.resolve():
            summary_counts = bundle.get("program", {}).get("summary_metrics", {})
            is_empty_ws = (
                summary_counts.get("n_artifacts", 0) == 0
                and summary_counts.get("n_work_orders", 0) == 0
                and summary_counts.get("n_findings", 0) == 0
                and not bundle.get("program", {}).get("user_prompt")
            )
            should_sync_root = True
            if is_empty_ws and repo_dash.is_file():
                try:
                    existing_text = repo_dash.read_text(encoding="utf-8", errors="ignore")
                    if '"n_artifacts": 0' not in existing_text and '"n_artifacts":0' not in existing_text:
                        should_sync_root = False
                except OSError:
                    pass
            if should_sync_root:
                try:
                    _safe_write_html(repo_dash, rendered)
                except OSError:
                    pass

    return target_path, bundle


def _active_project_pointer_path() -> Path:
    return _repo_root() / ".pkde-workspace" / "active-project.json"


def record_active_project(project_root: Path | str) -> None:
    """Record the active workspace root so a running live dashboard server tracks it."""
    if os.environ.get("PKDE_DISABLE_ACTIVE_POINTER") == "1":
        return
    try:
        root = Path(project_root).expanduser().resolve()
        repo = _repo_root()
        if root == repo or not root.is_relative_to(repo) or not (root / ".pkde").is_dir():
            return
        rel_root = root.relative_to(repo).as_posix()
        ptr = _active_project_pointer_path()
        controlstore.atomic_write_text(
            ptr,
            json.dumps(
                {"project_root": rel_root, "updated_at": _utc_now()},
                indent=2,
            )
            + "\n",
        )
    except Exception:
        pass


def _default_dashboard_host() -> str:
    return os.environ.get("PKDE_DASHBOARD_HOST", "127.0.0.1").strip() or "127.0.0.1"


_DASHBOARD_HTTP_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)


def _resolve_dashboard_port(port: int | None) -> int:
    """Resolve and validate a dashboard TCP port without falsy-0 override."""
    if port is not None:
        if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
            raise UsageError(
                f"invalid dashboard port: {port!r}",
                remedy="pass an integer port between 0 and 65535",
            )
        return port
    raw = (os.environ.get("PKDE_DASHBOARD_PORT") or "").strip()
    if not raw:
        return 8765
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise UsageError(
            f"invalid PKDE_DASHBOARD_PORT={raw!r}",
            remedy="set PKDE_DASHBOARD_PORT to an integer between 1 and 65535",
        ) from exc
    if not (0 <= parsed <= 65535):
        raise UsageError(
            f"PKDE_DASHBOARD_PORT out of range: {parsed}",
            remedy="set PKDE_DASHBOARD_PORT to an integer between 1 and 65535",
        )
    return parsed


def _is_same_origin(origin_header: str, host_header: str | None) -> bool:
    """Return True if an HTTP Origin header matches an allowed serving host or loopback."""
    try:
        parsed_origin = urlparse(origin_header)
        if parsed_origin.scheme not in ("http", "https"):
            return False
        origin_host = (parsed_origin.hostname or "").lower()
        if not origin_host:
            return False
        origin_port = parsed_origin.port or (443 if parsed_origin.scheme == "https" else 80)
    except ValueError:
        return False

    loopback = {"127.0.0.1", "localhost", "::1"}
    configured_host = _default_dashboard_host().lower()
    allowed_origins = loopback | (
        {configured_host} if configured_host not in ("", "0.0.0.0", "::") else set()
    )
    allowed_req_hosts = allowed_origins | {"0.0.0.0", "::"}

    if host_header:
        try:
            parsed_host = urlparse(f"http://{host_header}")
            req_host = (parsed_host.hostname or "").lower()
            req_port = parsed_host.port or 80
        except ValueError:
            return False
        if not req_host or req_host not in allowed_req_hosts:
            return False
        if origin_port != req_port:
            return False
        return origin_host in allowed_origins and (
            origin_host == req_host
            or (origin_host in loopback and req_host in (loopback | {"0.0.0.0", "::"}))
        )
    return origin_host in loopback


def _read_process_cmdline(pid: int) -> str | None:
    """Return the full command line for *pid*, or None if unavailable."""
    if os.name == "nt":
        for cmd in (
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine",
            ],
            ["wmic", "process", "where", f"ProcessId={pid}", "get", "CommandLine"],
        ):
            try:
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=2.0,
                    check=False,
                )
            except Exception:
                continue
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        return None

    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    if proc_cmdline.is_file():
        try:
            raw = proc_cmdline.read_bytes()
        except OSError:
            return None
        return " ".join(
            part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part
        )

    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=1.5,
            check=False,
        )
    except Exception:
        return None
    return res.stdout.strip() if res.returncode == 0 else None


def _is_pkde_dashboard_pid(pid: int) -> bool:
    """Verify that *pid* refers to a running `pkde.cli ... dashboard serve` process."""
    if pid <= 1:
        return False
    cmdline_text = _read_process_cmdline(pid)
    if not cmdline_text:
        return False
    return "pkde.cli" in cmdline_text and "dashboard" in cmdline_text and "serve" in cmdline_text


def read_active_project_pointer(
    repo_root: Path,
    *,
    pointer_path: Path | None = None,
    allow_repo_root: bool = True,
) -> Path | None:
    """Read and confine `.pkde-workspace/active-project.json` inside *repo_root*."""
    ptr = pointer_path if pointer_path is not None else repo_root / ".pkde-workspace" / "active-project.json"
    if not ptr.is_file() or not is_safe_to_open(ptr):
        return None
    try:
        data = json.loads(ptr.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        raw_ptr = str(data.get("project_root", "")).strip()
        if not raw_ptr or (not allow_repo_root and raw_ptr == "."):
            return None
        cand_path = Path(raw_ptr).expanduser()
        cand = (
            cand_path.resolve()
            if cand_path.is_absolute()
            else (repo_root / cand_path).resolve()
        )
        resolved_repo = repo_root.resolve()
        if not allow_repo_root and cand == resolved_repo:
            return None
        if cand.is_relative_to(resolved_repo) and (cand / ".pkde").is_dir():
            return cand
    except Exception:
        pass
    return None


def resolve_live_project_root(initial_root: Path) -> Path:
    """Resolve the active workspace root for the live HTTP/SSE server."""
    repo = _repo_root()
    if initial_root.is_relative_to(repo):
        cand = read_active_project_pointer(
            repo,
            pointer_path=_active_project_pointer_path(),
            allow_repo_root=True,
        )
        if cand is not None:
            return cand
    return initial_root


def _hash_tree_entries(root_dir: Path, base_prefix: str, digest: Any) -> None:
    """Stream sorted file relative path, mtime_ns, and size into *digest* via os.scandir."""
    try:
        with os.scandir(root_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return
    for entry in entries:
        rel = f"{base_prefix}/{entry.name}" if base_prefix else entry.name
        try:
            if entry.is_dir(follow_symlinks=False):
                _hash_tree_entries(Path(entry.path), rel, digest)
            elif entry.is_file(follow_symlinks=False):
                st = entry.stat(follow_symlinks=False)
                digest.update(f"|{rel}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8"))
        except OSError:
            continue


def _compute_workspace_Quick_signature(project_root: Path) -> str:
    """Compute a fast mtime+size signature over `.pkde/`, `raw/`, `findings/`, and `retrospectives/`."""
    digest = hashlib.blake2b(str(project_root).encode("utf-8"), digest_size=16)
    for cfg_file in (
        project_root / ".pkde" / "program.yaml",
        project_root / "program.yaml",
        _active_project_pointer_path(),
    ):
        try:
            if cfg_file.is_file():
                st = cfg_file.stat()
                digest.update(f"|{cfg_file.name}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8"))
        except OSError:
            pass
    for sub in (
        ".pkde/control",
        "raw",
        "findings",
        "program-state",
        "executive",
        "gates",
        "retrospectives",
        "concepts",
        "assessments",
        "decisions",
    ):
        d = project_root / sub
        if d.is_dir():
            _hash_tree_entries(d, sub, digest)
    return digest.hexdigest()


def create_dashboard_http_handler(project_root: Path) -> type[BaseHTTPRequestHandler]:
    """Create a request handler serving `/`, `/api/bundle`, and `/api/stream` (SSE)."""
    initial_root = project_root.resolve()

    class DashboardRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass  # Quiet standard logging

        def _send_security_headers(self) -> None:
            self.send_header("Content-Security-Policy", _DASHBOARD_HTTP_CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")

        def _reject_cross_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if origin and not _is_same_origin(origin, self.headers.get("Host")):
                body = json.dumps({"error": "Cross-origin request forbidden"}).encode("utf-8")
                self.send_response(HTTPStatus.FORBIDDEN)
                self._send_security_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return True
            return False

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            route = parsed.path
            root = resolve_live_project_root(initial_root)

            if route in ("/", "/index.html", "/dashboard.html"):
                dash_path, _ = build_dashboard_html(root, standalone_mode=False)
                content = dash_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self._send_security_headers()
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
                return

            if route == "/api/bundle":
                if self._reject_cross_origin():
                    return
                bundle = collect_dashboard_bundle(root)
                bundle["program"]["standalone_mode"] = False
                payload = json.dumps(bundle, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self._send_security_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)
                return

            if route == "/api/stream":
                if self._reject_cross_origin():
                    return
                self.send_response(HTTPStatus.OK)
                self._send_security_headers()
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()

                last_sig = _compute_workspace_Quick_signature(root)
                init_msg = json.dumps({"type": "connected", "timestamp": _utc_now()})
                try:
                    self.wfile.write(f"data: {init_msg}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    if parsed.query == "once=1":
                        return
                    def _is_stopping() -> bool:
                        # Check both our explicit shutdown latch and BaseServer's internal
                        # shutdown flag so server.shutdown() in tests exits the SSE loop cleanly.
                        return bool(
                            getattr(self.server, "_pkde_stopping", False)
                            or getattr(self.server, "_BaseServer__shutdown_request", False)
                        )

                    tick_count = 0
                    while not _is_stopping():
                        time.sleep(0.5)
                        if _is_stopping():
                            break
                        tick_count += 1
                        root = resolve_live_project_root(initial_root)
                        cur_sig = _compute_workspace_Quick_signature(root)
                        if cur_sig != last_sig:
                            last_sig = cur_sig
                            try:
                                _, bundle = build_dashboard_html(root, standalone_mode=True)
                            except Exception:
                                bundle = collect_dashboard_bundle(root)
                            bundle["program"]["standalone_mode"] = False
                            ev_payload = json.dumps(
                                {"type": "bundle_updated", "bundle": bundle},
                                ensure_ascii=False,
                                default=str,
                            )
                            self.wfile.write(f"data: {ev_payload}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        elif tick_count % 4 == 0:
                            hb = json.dumps({"type": "heartbeat", "timestamp": _utc_now()})
                            self.wfile.write(f": {hb}\n\n".encode("utf-8"))
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            body = json.dumps({"error": "Unknown endpoint"}).encode("utf-8")
            self.send_response(HTTPStatus.NOT_FOUND)
            self._send_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    return DashboardRequestHandler


# ---------------------------------------------------------------------------
# Background Live Server & Session Bootstrap Helpers
# ---------------------------------------------------------------------------


def _is_port_listening(port: int, host: str = "127.0.0.1") -> bool:
    check_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    try:
        with socket.create_connection((check_host, int(port)), timeout=0.15):
            return True
    except OSError:
        return False


def _server_state_paths(project_root: Path) -> list[Path]:
    paths = [project_root / ".pkde" / "control" / "dashboard-server.json"]
    repo = _repo_root()
    if project_root.is_relative_to(repo):
        ws_state = repo / ".pkde-workspace" / "dashboard-server.json"
        if ws_state not in paths:
            paths.append(ws_state)
    return paths


def get_dashboard_server_status(
    project_root: Path | str | None = None,
    host: str | None = None,
    port: int | None = None,
) -> dict[str, Any]:
    """Return current status of the background live dashboard server."""
    repo = _repo_root()
    root = Path(project_root or repo / ".pkde-workspace").expanduser().resolve()
    resolved_port = _resolve_dashboard_port(port)
    resolved_host = (host or _default_dashboard_host()).strip() or "127.0.0.1"
    saved: dict[str, Any] = {}
    for sp in _server_state_paths(root):
        if sp.is_file():
            try:
                loaded = json.loads(sp.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    saved = loaded
                    break
            except Exception:
                pass
    saved_port = saved.get("port")
    if port is None and isinstance(saved_port, int) and not isinstance(saved_port, bool):
        resolved_port = saved_port
    if host is None and saved.get("host"):
        resolved_host = str(saved["host"])
    listening = _is_port_listening(resolved_port, resolved_host)
    live_root = resolve_live_project_root(root)
    rel_or_str = (
        str(live_root.relative_to(repo)) or "."
        if live_root.is_relative_to(repo)
        else str(live_root)
    )
    return {
        "running": listening,
        "pid": saved.get("pid") if listening else None,
        "host": resolved_host,
        "port": resolved_port,
        "url": f"http://{resolved_host}:{resolved_port}",
        "local_url": f"http://127.0.0.1:{resolved_port}",
        "project_root": rel_or_str,
        "started_at": saved.get("started_at"),
    }


def ensure_dashboard_server(
    project_root: Path | str,
    host: str | None = None,
    port: int | None = None,
) -> dict[str, Any]:
    """Ensure the live HTTP/SSE dashboard server is running in the background on `host:port`."""
    root = Path(project_root).expanduser().resolve()
    resolved_port = _resolve_dashboard_port(port)
    resolved_host = (host or _default_dashboard_host()).strip() or "127.0.0.1"
    record_active_project(root)

    status = get_dashboard_server_status(root, host=resolved_host, port=resolved_port)
    if status["running"]:
        return {"ok": True, "reused": True, **status}

    repo = _repo_root()
    env = os.environ.copy()
    py_paths = [str(repo), str(repo / "tools"), str(repo / "tools" / "vendor" / "hypex")]
    if env.get("PYTHONPATH"):
        py_paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(py_paths)
    env["PKDE_PROJECT"] = str(root)

    cmd = [
        sys.executable,
        "-m",
        "pkde.cli",
        "--project",
        str(root),
        "dashboard",
        "serve",
        "--host",
        resolved_host,
        "--port",
        str(resolved_port),
    ]
    popen_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        ) | getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        popen_kwargs["start_new_session"] = True
        popen_kwargs["close_fds"] = True

    proc = subprocess.Popen(
        cmd,
        cwd=str(root if root.is_dir() else repo),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **popen_kwargs,
    )

    deadline = time.monotonic() + 2.5
    listening = False
    while time.monotonic() < deadline:
        if _is_port_listening(resolved_port, resolved_host):
            listening = True
            break
        if proc.poll() is not None:
            break
        time.sleep(0.05)

    rel_or_str = (
        str(root.relative_to(repo)) or "."
        if root.is_relative_to(repo)
        else str(root)
    )
    meta = {
        "running": listening,
        "pid": proc.pid,
        "host": resolved_host,
        "port": resolved_port,
        "url": f"http://{resolved_host}:{resolved_port}",
        "local_url": f"http://127.0.0.1:{resolved_port}",
        "project_root": rel_or_str,
        "started_at": _utc_now(),
    }
    for sp in _server_state_paths(root):
        try:
            controlstore.atomic_write_text(sp, json.dumps(meta, indent=2) + "\n")
        except Exception:
            pass

    return {"ok": listening, "reused": False, **meta}


def stop_dashboard_server(
    project_root: Path | str | None = None,
    host: str | None = None,
    port: int | None = None,
) -> dict[str, Any]:
    """Stop the background dashboard server if running."""
    root = Path(project_root or _repo_root() / ".pkde-workspace").expanduser().resolve()
    status = get_dashboard_server_status(root, host=host, port=port)
    pid = status.get("pid")
    stopped = False
    if pid and _is_pkde_dashboard_pid(int(pid)):
        try:
            os.kill(int(pid), signal.SIGTERM)
            stopped = True
            for _ in range(20):
                if not _is_port_listening(int(status["port"]), str(status["host"])):
                    break
                time.sleep(0.05)
        except OSError:
            pass
    for sp in _server_state_paths(root):
        try:
            if sp.is_file():
                sp.unlink()
        except OSError:
            pass
    return {
        "ok": True,
        "stopped": stopped,
        "pid": pid,
        "port": status.get("port"),
        "url": status.get("url"),
    }


def log_agent_message(
    project_root: Path | str,
    sender: str | None = None,
    recipient: str | None = None,
    summary: str = "",
    msg_type: str = "agent.message",
    detail: dict[str, Any] | None = None,
    from_agent: str | None = None,
    to_agent: str | None = None,
    work_order_id: str | None = None,
) -> dict[str, Any]:
    """Record an explicit inter-agent communication event in `.pkde/control/events.ndjson`."""
    root = Path(project_root).expanduser().resolve()
    if not (root / ".pkde").is_dir():
        root.mkdir(parents=True, exist_ok=True)
        init_project(root)
    actual_sender = str(sender or from_agent or "science-program-lead")
    actual_recipient = str(recipient or to_agent or "research-operations-controller")
    if isinstance(detail, dict):
        payload_detail = dict(detail)
    elif detail is not None:
        payload_detail = {"value": detail}
    else:
        payload_detail = {}
    payload_detail["recipient"] = actual_recipient
    payload_detail["summary"] = summary
    if work_order_id:
        payload_detail["work_order_id"] = work_order_id
    ev = {
        "timestamp": _utc_now(),
        "type": msg_type,
        "subject_id": work_order_id or actual_recipient,
        "actor": actual_sender,
        "detail": payload_detail,
    }
    controlstore.append_event(root, ev)
    return ev


def bootstrap_prompt_session(
    project_root: Path | str,
    prompt: str,
    name: str | None = None,
    program_name: str | None = None,
    target: str | None = None,
    indication: str | None = None,
    modality: str | None = None,
    stage: str | int | None = None,
    host: str | None = None,
    port: int | None = None,
    fresh: bool = False,
    start_server: bool = True,
) -> dict[str, Any]:
    """Initialize `.pkde/program.yaml` from the user prompt, build `dashboard.html`, and start the live server."""
    resolved_host = (host or _default_dashboard_host()).strip() or "127.0.0.1"
    resolved_port = _resolve_dashboard_port(port)
    root = Path(project_root).expanduser().resolve()
    if fresh and root.is_dir():
        if root == _repo_root().resolve():
            raise UsageError(
                "Refusing fresh=True reset on repository root; pass an isolated workspace directory."
            )
        for stale_dir in (
            "raw",
            "findings",
            "gates",
            "executive",
            "program-state",
            "concepts",
            "assessments",
            "decisions",
            "retrospectives",
            ".pkde/control",
        ):
            target_dir = root / stale_dir
            if _is_confined_dir(root, target_dir):
                shutil.rmtree(target_dir, ignore_errors=True)
        for stale_file in (".pkde/program.yaml", "program.yaml", "dashboard.html"):
            target_file = root / stale_file
            if _is_confined_file(root, target_file):
                try:
                    target_file.unlink()
                except OSError:
                    pass
        init_project(root)
    elif not (root / ".pkde").is_dir():
        root.mkdir(parents=True, exist_ok=True)
        init_project(root)
    else:
        controlstore.ensure_control_dirs(root)

    prog_path = root / ".pkde" / "program.yaml"
    existing: dict[str, Any] = {}
    if prog_path.is_file():
        try:
            loaded = _safe_yaml_load(prog_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            pass

    clean_prompt = str(prompt or "").strip()
    inferred_name = (
        name
        or program_name
        or target
        or existing.get("name")
        or (clean_prompt[:56] + ("..." if len(clean_prompt) > 56 else "") if clean_prompt else root.name)
    )
    stage_str = (
        f"Stage {stage}" if isinstance(stage, int) else str(stage if stage is not None else existing.get("stage", "Stage 0-1 Discovery"))
    )
    prog_data: dict[str, Any] = {
        **existing,
        "name": str(inferred_name),
        "user_prompt": clean_prompt,
        "target": str(target if target is not None else existing.get("target", "")),
        "indication": str(indication if indication is not None else existing.get("indication", "")),
        "modality": str(modality if modality is not None else existing.get("modality", "")),
        "stage": stage_str,
        "updated_at": _utc_now(),
    }
    controlstore.atomic_write_text(prog_path, _safe_yaml_dump(prog_data))

    controlstore.append_event(
        root,
        {
            "type": "prompt.received",
            "subject_id": "science-program-lead",
            "from_state": "idle",
            "to_state": "running",
            "actor": "user",
            "detail": {
                "prompt": clean_prompt,
                "target": prog_data["target"],
                "indication": prog_data["indication"],
                "modality": prog_data["modality"],
                "stage": prog_data["stage"],
                "summary": f"User prompt received by Science Program Lead: \"{clean_prompt}\"",
            },
        },
    )

    record_active_project(root)
    dash_path, bundle = build_dashboard_html(root, standalone_mode=True)
    server_info = (
        ensure_dashboard_server(root, host=resolved_host, port=resolved_port)
        if start_server
        else get_dashboard_server_status(root, host=resolved_host, port=resolved_port)
    )

    return {
        "ok": True,
        "prompt": clean_prompt,
        "project_root": str(root),
        "dashboard_html": str(dash_path),
        "program": bundle["program"],
        "server": server_info,
        "url": server_info.get("url", f"http://{resolved_host}:{resolved_port}"),
        "local_url": server_info.get("local_url", f"http://127.0.0.1:{resolved_port}"),
    }


# ---------------------------------------------------------------------------
# Click command group
# ---------------------------------------------------------------------------


@click.group(cls=PkDEGroup)
def dashboard() -> None:
    """Build or serve the Unified Multi-Agent + PkDE Interactive Scientific Dashboard."""


@dashboard.command("build")
@click.option(
    "--standalone",
    "standalone_mode",
    is_flag=True,
    default=True,
    help="Build a single-file self-contained HTML snapshot with all Layer 0 data embedded.",
)
@click.option(
    "-o",
    "--output",
    "output_path",
    default=None,
    type=click.Path(),
    help="Output HTML file path (defaults to <project>/dashboard.html).",
)
@output_options
@pass_state
def build_cmd(
    state: AppState,
    standalone_mode: bool,
    output_path: str | None,
    as_json: bool,
    quiet: bool,
) -> None:
    """Compile the Unified Multi-Agent + Interactive Scientific Dashboard (`dashboard.html`)."""
    emit = emitter(as_json, quiet)
    project = state.project()

    written_path, bundle = build_dashboard_html(
        project.root, output_path=output_path, standalone_mode=standalone_mode
    )
    metrics = bundle["program"]["summary_metrics"]

    emit.path(written_path, role="dashboard_html")
    emit.data("output_path", str(written_path))
    emit.data("program_name", bundle["program"]["name"])
    emit.data("stage", bundle["program"]["stage"])
    emit.data("summary_metrics", metrics)
    emit.line(
        f"Dashboard built at {written_path} "
        f"(agents={metrics['n_agents']}, work_orders={metrics['n_work_orders']}, "
        f"artifacts={metrics['n_artifacts']}, findings={metrics['n_findings']}, "
        f"relays={metrics['n_relays']})"
    )
    emit.flush()


def _resolve_dashboard_root(state: AppState) -> Path:
    """Resolve dashboard project root; fail closed on explicit invalid --project/$PKDE_PROJECT."""
    try:
        return state.project().root
    except ProjectRootError:
        if state.project_override is not None or os.environ.get("PKDE_PROJECT"):
            raise
        return (_repo_root() / ".pkde-workspace").resolve()


@dashboard.command("start")
@click.option(
    "--prompt",
    "user_prompt",
    default="",
    help="Initial user prompt / scientific question to populate the dashboard charter immediately.",
)
@click.option("--name", default=None, help="Optional program display name.")
@click.option("--target", default=None, help="Optional target gene/protein symbol.")
@click.option("--indication", default=None, help="Optional disease indication.")
@click.option("--modality", default=None, help="Optional therapeutic modality.")
@click.option("--stage", default=None, help="Optional discovery stage label.")
@click.option(
    "--host",
    default=None,
    help="Host interface to bind the background live SSE server (default: 127.0.0.1 or $PKDE_DASHBOARD_HOST).",
)
@click.option(
    "--port",
    default=None,
    type=int,
    help="Port to serve the live dashboard on (default: 8765 or $PKDE_DASHBOARD_PORT).",
)
@click.option(
    "--fresh",
    is_flag=True,
    default=False,
    help="Reset control-plane events/work-orders before starting the session.",
)
@output_options
@pass_state
def start_cmd(
    state: AppState,
    user_prompt: str,
    name: str | None,
    target: str | None,
    indication: str | None,
    modality: str | None,
    stage: str | None,
    host: str | None,
    port: int | None,
    fresh: bool,
    as_json: bool,
    quiet: bool,
) -> None:
    """Bootstrap prompt metadata, build `dashboard.html`, and start the background live server (`127.0.0.1:8765`)."""
    emit = emitter(as_json, quiet)
    root = _resolve_dashboard_root(state)

    res = bootstrap_prompt_session(
        project_root=root,
        prompt=user_prompt,
        name=name,
        target=target,
        indication=indication,
        modality=modality,
        stage=stage,
        host=host,
        port=port,
        fresh=fresh,
        start_server=True,
    )
    emit.path(Path(res["dashboard_html"]), role="dashboard_html")
    emit.data("url", res["url"])
    emit.data("local_url", res["local_url"])
    emit.data("server", res["server"])
    emit.data("program", res["program"])
    emit.line(f"Live PkDE Dashboard Server running at {res['url']} (PID={res['server'].get('pid')})")
    emit.flush()


@dashboard.command("stop")
@click.option("--port", default=None, type=int, help="Optional port override.")
@output_options
@pass_state
def stop_cmd(
    state: AppState,
    port: int | None,
    as_json: bool,
    quiet: bool,
) -> None:
    """Stop the background live dashboard server."""
    emit = emitter(as_json, quiet)
    root = _resolve_dashboard_root(state)
    res = stop_dashboard_server(root, port=port)
    emit.data("stopped", res["stopped"])
    emit.data("pid", res["pid"])
    emit.data("port", res["port"])
    emit.line(f"Dashboard server stop: stopped={res['stopped']} (port={res['port']})")
    emit.flush()


@dashboard.command("status")
@click.option("--host", default=None, help="Host interface override (default: saved host or 127.0.0.1).")
@click.option("--port", default=None, type=int)
@output_options
@pass_state
def status_cmd(
    state: AppState,
    host: str | None,
    port: int | None,
    as_json: bool,
    quiet: bool,
) -> None:
    """Check whether the background live dashboard server is running."""
    emit = emitter(as_json, quiet)
    root = _resolve_dashboard_root(state)
    res = get_dashboard_server_status(root, host=host, port=port)
    for k, v in res.items():
        emit.data(k, v)
    emit.line(f"Dashboard server status: running={res['running']} url={res['url']}")
    emit.flush()


@dashboard.command("message")
@click.option("--from", "sender", required=True, help="Sender agent role or ID.")
@click.option("--to", "recipient", required=True, help="Recipient agent role or ID.")
@click.option("--type", "msg_type", default="agent.message", show_default=True, help="Telemetry event type.")
@click.option("--summary", required=True, help="One-line message summary.")
@click.option("--detail", default=None, help="Optional JSON string payload.")
@output_options
@pass_state
def message_cmd(
    state: AppState,
    sender: str,
    recipient: str,
    msg_type: str,
    summary: str,
    detail: str | None,
    as_json: bool,
    quiet: bool,
) -> None:
    """Append an inter-agent communication message to the live telemetry stream."""
    emit = emitter(as_json, quiet)
    project = state.project()
    parsed_detail: Any = None
    if detail:
        try:
            parsed_detail = json.loads(detail)
        except Exception:
            parsed_detail = {"raw": detail}
    ev = log_agent_message(
        project.root,
        sender=sender,
        recipient=recipient,
        summary=summary,
        msg_type=msg_type,
        detail=parsed_detail,
    )
    emit.data("event", ev)
    emit.line(f"Logged [{msg_type}] {sender} -> {recipient}: {summary}")
    emit.flush()


@dashboard.command("serve")
@click.option(
    "--host",
    default=None,
    help="Host interface to bind (default: 127.0.0.1 or $PKDE_DASHBOARD_HOST).",
)
@click.option(
    "--port",
    default=None,
    type=int,
    help="Port to serve the live dashboard on (default: 8765 or $PKDE_DASHBOARD_PORT).",
)
@pass_state
def serve_cmd(state: AppState, host: str | None, port: int | None) -> None:
    """Start the live PkDE Interactive Dashboard HTTP/SSE server."""
    resolved_host = (host or _default_dashboard_host()).strip() or "127.0.0.1"
    resolved_port = _resolve_dashboard_port(port)
    project = state.project()
    record_active_project(project.root)
    dash_path, _ = build_dashboard_html(project.root, standalone_mode=False)
    handler_cls = create_dashboard_http_handler(project.root)
    server = ThreadingHTTPServer((resolved_host, resolved_port), handler_cls)
    server.daemon_threads = True
    actual_port = server.server_address[1]
    click.echo(f"Serving live PkDE Unified Dashboard for {project.root}")
    click.echo(f"  Dashboard URL: http://{resolved_host}:{actual_port}/")
    click.echo(f"  Bundle API:    http://{resolved_host}:{actual_port}/api/bundle")
    click.echo(f"  SSE Stream:    http://{resolved_host}:{actual_port}/api/stream")
    click.echo(f"  Snapshot file: {dash_path}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        click.echo("\nShutting down dashboard server.")
    finally:
        setattr(server, "_pkde_stopping", True)
        server.server_close()
