#!/usr/bin/env python3
"""
Post-build fix: auto-link structured identifier codes.

Scans built HTML files for structured identifiers (e.g. WO-001, DEC-005,
LIA-002, OQ-007) and wraps bare text references in <a> tags pointing to
the page where that code is defined.

Copy this file into your project's site-tools/ directory (or alongside
postbuild.py) and register it in the FIXES list of your orchestrator:

    from fix_autolink_codes import fix_autolink_codes

    FIXES = [
        ...
        ("fix_autolink_codes", fix_autolink_codes),
    ]

Or run standalone:

    python3 fix_autolink_codes.py _site/

**Idempotent:** uses a detection guard -- codes already wrapped in <a> tags
are skipped.  Safe to re-run after every build.
"""

from __future__ import annotations

import html
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration -- customize these for your program's identifier schemes
# ---------------------------------------------------------------------------

# Regex patterns for structured identifiers.  Each entry maps a human-readable
# category name to a compiled regex that matches one code.  The regex MUST
# contain exactly one capture group that yields the full code string
# (e.g. "WO-001").
#
# Add or remove entries to match your program:
#   "EXP":  re.compile(r"\b(EXP-\d{3})\b"),
#   "HYP":  re.compile(r"\b(HYP-\d{3})\b"),
#   "GATE": re.compile(r"\b(GATE-\d{3})\b"),

CODE_PATTERNS: dict[str, re.Pattern[str]] = {
    "WO": re.compile(r"\b(WO-\d{3})\b"),
    "DEC": re.compile(r"\b(DEC-\d{3})\b"),
    "LIA": re.compile(r"\b(LIA-\d{3})\b"),
    "OQ": re.compile(r"\b(OQ-\d{3})\b"),
}

# Revision suffix pattern used by `pkde site build` (e.g. workorder_WO-001_r2).
_REV_SUFFIX_RE = re.compile(r"_r(\d+)$", re.IGNORECASE)


def _strip_boundaries(pattern: str) -> str:
    """Remove outer word-boundary anchors without corrupting adjacent characters."""
    return pattern.removeprefix(r"\b").removesuffix(r"\b")


_PATTERN_CACHE: dict[tuple[bool, tuple[tuple[str, str], ...]], re.Pattern[str]] = {}


def _all_codes_pattern(*, stem_mode: bool = False) -> re.Pattern[str] | None:
    """Build (and cache) a combined regex from CODE_PATTERNS, or None if empty.

    In *stem_mode* (filename discovery), boundaries allow underscores (e.g.
    ``workorder_WO-001_r2``) and match case-insensitively.
    """
    if not CODE_PATTERNS:
        return None
    cache_key = (stem_mode, tuple((k, p.pattern) for k, p in CODE_PATTERNS.items()))
    cached = _PATTERN_CACHE.get(cache_key)
    if cached is not None:
        return cached
    alternatives = "|".join(
        f"(?:{_strip_boundaries(p.pattern)})" for p in CODE_PATTERNS.values()
    )
    compiled = (
        re.compile(rf"(?<![A-Za-z0-9])({alternatives})(?![A-Za-z0-9])", re.IGNORECASE)
        if stem_mode
        else re.compile(rf"\b({alternatives})\b")
    )
    _PATTERN_CACHE[cache_key] = compiled
    return compiled


def _is_safe_site_file(path: Path, resolved_root: Path) -> bool:
    """Return True iff *path* is a non-symlink file confined inside *resolved_root*."""
    if path.is_symlink():
        return False
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    return resolved.is_file() and resolved.is_relative_to(resolved_root)


def _revision_key(stem: str) -> int:
    """Extract numeric revision from ``_rN`` suffix (0 when unversioned)."""
    m = _REV_SUFFIX_RE.search(stem)
    return int(m.group(1)) if m else 0


# ---------------------------------------------------------------------------
# Page-mapping: discover code -> URL from built site filenames
# ---------------------------------------------------------------------------


def _safe_html_files(site_dir: Path) -> list[Path]:
    resolved_root = site_dir.resolve()
    return [
        p for p in sorted(site_dir.rglob("*.html")) if _is_safe_site_file(p, resolved_root)
    ]


def discover_code_urls(
    site_dir: Path,
    *,
    _html_files: list[Path] | None = None,
) -> dict[str, str]:
    """Scan built HTML filenames to build a code -> relative-URL mapping.

    Filename conventions recognised (case-insensitive stem match):
        workorder_WO-001.html      -> WO-001
        workorder_WO-001_r2.html   -> WO-001  (revision suffix ignored)
        decision_DEC-005.html      -> DEC-005
        liability_LIA-002.html     -> LIA-002
        question_OQ-007.html       -> OQ-007

    The mapping values are root-relative URLs (e.g. "/workorder_WO-001.html")
    suitable for use in href attributes.  For sites served from a subdirectory,
    callers can prepend a base path.

    Override or extend this function if your build uses a different naming
    convention.
    """
    all_re = _all_codes_pattern(stem_mode=True)
    if all_re is None:
        return {}

    html_files = _html_files if _html_files is not None else _safe_html_files(site_dir)
    best: dict[str, tuple[int, str]] = {}

    for html_file in html_files:
        stem = html_file.stem  # e.g. "workorder_WO-001_r2"
        match = all_re.search(stem)
        if not match:
            continue
        code = match.group(1).upper()
        rel_path = html_file.relative_to(site_dir)
        url = "/" + rel_path.as_posix()
        rev = _revision_key(stem)
        prev = best.get(code)
        if prev is None or (rev, url) >= prev:
            best[code] = (rev, url)

    return {code: url for code, (_, url) in best.items()}


# ---------------------------------------------------------------------------
# HTML replacement logic
# ---------------------------------------------------------------------------

# Regex that matches content inside tags/comments where we must NOT replace:
#   - <!-- ... -->       (HTML comments)
#   - <script>...</script>, <style>...</style>, <title>...</title>, <textarea>...</textarea>
#   - <a ...>...</a>     (already linked)
#   - <code>...</code>   (code blocks)
#   - <pre>...</pre>     (preformatted blocks)
#   - HTML tag attributes (anything between < and >)
_PROTECTED_RE = re.compile(
    r"<!--.*?-->"
    r"|<script\b[^>]*>.*?</script\s*>"
    r"|<style\b[^>]*>.*?</style\s*>"
    r"|<title\b[^>]*>.*?</title\s*>"
    r"|<textarea\b[^>]*>.*?</textarea\s*>"
    r"|<a\b[^>]*>.*?</a\s*>"
    r"|<code\b[^>]*>.*?</code\s*>"
    r"|<pre\b[^>]*>.*?</pre\s*>"
    r"|<[^>]+>",
    re.DOTALL | re.IGNORECASE,
)


def _replace_codes_in_html(
    html_text: str,
    code_urls: dict[str, str],
    self_codes: set[str],
) -> str:
    """Replace bare code references with links, respecting protected regions.

    Parameters
    ----------
    html_text:
        The full HTML content of a page.
    code_urls:
        Mapping of code -> URL for all linkable codes.
    self_codes:
        Codes that appear on *this* page (to avoid self-links).

    Returns the modified HTML, or the original string if nothing changed.
    """
    all_re = _all_codes_pattern()
    if all_re is None:
        return html_text

    def _replace_in_text(text: str) -> str:
        """Replace codes in a plain-text segment (outside protected regions)."""

        def _sub(m: re.Match[str]) -> str:
            code = m.group(1).upper()
            if code in self_codes:
                return m.group(0)  # no self-link
            url = code_urls.get(code)
            if url is None:
                return m.group(0)  # no target page known
            safe_url = html.escape(url, quote=True)
            return f'<a href="{safe_url}">{m.group(0)}</a>'

        return all_re.sub(_sub, text)

    # Split the HTML into protected and unprotected segments.
    result_parts: list[str] = []
    last_end = 0

    for m in _PROTECTED_RE.finditer(html_text):
        # Text before this protected region -- eligible for replacement.
        if m.start() > last_end:
            result_parts.append(_replace_in_text(html_text[last_end : m.start()]))
        # The protected region itself -- keep verbatim.
        result_parts.append(m.group(0))
        last_end = m.end()

    # Trailing text after the last protected region.
    if last_end < len(html_text):
        result_parts.append(_replace_in_text(html_text[last_end:]))

    return "".join(result_parts)


def _detect_self_codes(html_file: Path, code_urls: dict[str, str]) -> set[str]:
    """Determine which codes are 'self' for a given page.

    A code is a self-reference if this file is the target page for that code.
    """
    all_re = _all_codes_pattern(stem_mode=True)
    if all_re is None:
        return set()

    self_codes: set[str] = set()
    match = all_re.search(html_file.stem)
    if match:
        self_codes.add(match.group(1).upper())

    return self_codes


# ---------------------------------------------------------------------------
# Main fix function -- follows the postbuild-template.py contract
# ---------------------------------------------------------------------------


def fix_autolink_codes(site_dir: Path) -> str:
    """Link resolution -- auto-link structured identifier codes.

    Scans built HTML filenames to discover which codes have dedicated pages,
    then replaces bare code references in text content with clickable links.

    Detection guard: skips codes already inside <a>, <code>, or <pre> tags
    and does not modify HTML attributes.  Idempotent -- re-running produces
    no additional changes.
    """
    all_re = _all_codes_pattern()
    if all_re is None:
        return "skipped -- no code patterns configured"

    # Step 1: enumerate verified safe HTML files once and discover code -> URL mapping.
    html_files = _safe_html_files(site_dir)
    code_urls = discover_code_urls(site_dir, _html_files=html_files)
    if not code_urls:
        return "skipped -- no linkable code pages found in site"

    # Step 2: process each verified HTML file.
    changed = 0

    for html_file in html_files:
        text = html_file.read_text(encoding="utf-8")

        # --- detection guard ---
        # Quick check: does this file contain any bare codes at all?
        if not all_re.search(text):
            continue

        self_codes = _detect_self_codes(html_file, code_urls)

        new_text = _replace_codes_in_html(text, code_urls, self_codes)
        if new_text != text:
            html_file.write_text(new_text, encoding="utf-8")
            changed += 1

    if changed == 0:
        return f"skipped -- {len(code_urls)} code(s) registered but no bare references to link"
    return f"applied -- linked codes in {changed} file(s) ({len(code_urls)} code(s) registered)"


# ---------------------------------------------------------------------------
# Standalone entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python3 fix_autolink_codes.py <site-dir>")
        sys.exit(2)

    site_path = Path(sys.argv[1])
    if not site_path.is_dir():
        print(f"error: {site_path} is not a directory")
        sys.exit(1)

    status = fix_autolink_codes(site_path)
    print(f"fix_autolink_codes: {status}")

    if status.startswith("error"):
        sys.exit(1)
