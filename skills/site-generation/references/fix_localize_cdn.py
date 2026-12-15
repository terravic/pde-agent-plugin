#!/usr/bin/env python3
"""
Post-build fix: localize CDN resources for offline use.

Downloads external CSS and JS assets referenced by <link> and <script> tags
in the built site, stores them in a ``vendor/`` directory, and rewrites HTML
references to use local paths.  Handles transitive references such as
Web Fonts CSS that pulls ``.woff2`` files from ``fonts.gstatic.com``.

Run after ``pkde site build`` and before verification::

    pkde site build
    python3 fix_localize_cdn.py _site/
    # verify and serve

Idempotent: skips resources that have already been downloaded.  Re-running
after a rebuild is safe and will only download newly-added CDN references.

Follows the post-build fix pattern from ``references/postbuild-template.py``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Configuration -- CDN domains to localize
# ---------------------------------------------------------------------------

CDN_DOMAINS: set[str] = {
    "cdn.jsdelivr.net",
    "cdnjs.cloudflare.com",
    "unpkg.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
}

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MiB safety cap per asset
_CHUNK_SIZE = 65536
_CSS_FONT_ENDPOINT_RE = re.compile(r"/css2?$", re.IGNORECASE)

# Web Fonts CSS expects a browser User-Agent to serve woff2.
_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_cdn_url(url: str) -> bool:
    """Return True if *url* uses HTTPS and targets an allowlisted CDN domain."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and host in {d.lower() for d in CDN_DOMAINS}


def _is_safe_site_file(path: Path, resolved_root: Path) -> bool:
    """Return True iff *path* is a non-symlink file confined inside *resolved_root*."""
    if path.is_symlink():
        return False
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    return resolved.is_file() and resolved.is_relative_to(resolved_root)


class _ValidatedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects that leave HTTPS or the CDN_DOMAINS allowlist."""

    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_cdn_url(newurl):
            raise urllib.error.URLError(
                f"Blocked redirect outside CDN_DOMAINS: {newurl}"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_URL_OPENER = urllib.request.build_opener(_ValidatedRedirectHandler())


def _url_to_vendor_path(url: str) -> str:
    """Map a CDN URL to a deterministic relative path under ``vendor/``.

    Strategy: ``vendor/<domain>/<url-path-without-leading-slash>``.
    Query strings are hashed and appended to avoid collisions while
    keeping the directory structure readable.

    Examples
    --------
    >>> _url_to_vendor_path("https://cdn.jsdelivr.net/npm/3dmol@2.4.2/build/3Dmol-min.js")
    'vendor/cdn.jsdelivr.net/npm/3dmol@2.4.2/build/3Dmol-min.js'
    >>> _url_to_vendor_path("https://fonts.googleapis.com/css2?family=Roboto")
    'vendor/fonts.googleapis.com/css2_q_<hash>'
    """
    parsed = urlparse(url)
    domain = parsed.hostname or "unknown"
    # Sanitize domain to prevent traversal via crafted hostnames.
    domain = re.sub(r"[^a-zA-Z0-9._-]", "_", domain)
    path = parsed.path.lstrip("/")
    # Remove ".." segments to prevent directory traversal.
    segments = [s for s in path.split("/") if s and s != ".."]
    path = "/".join(segments) or "index"

    if parsed.query:
        qhash = hashlib.sha256(parsed.query.encode()).hexdigest()[:12]
        # Append a query-hash suffix so different query variants stay unique.
        path = f"{path}_q_{qhash}"

    return f"vendor/{domain}/{path}"


def _stream_limited(resp, dst_fh, max_bytes: int) -> None:
    """Copy bytes from *resp* into *dst_fh*, raising OSError if *max_bytes* is exceeded."""
    total = 0
    while chunk := resp.read(_CHUNK_SIZE):
        total += len(chunk)
        if total > max_bytes:
            raise OSError(f"Response exceeded {max_bytes} bytes limit")
        dst_fh.write(chunk)


def _download(url: str, dest: Path) -> bool:
    """Download *url* to *dest* atomically with redirect & size guards."""
    if not _is_cdn_url(url):
        print(f"  WARNING: blocked non-allowlisted URL {url}")
        return False
    if dest.is_symlink():
        print(f"  WARNING: refusing to write through symlink {dest}")
        return False
    if dest.is_file() and dest.stat().st_size > 0:
        return True  # already downloaded -- idempotent skip

    dest.parent.mkdir(parents=True, exist_ok=True)

    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    tmp_path: Path | None = None
    try:
        with _URL_OPENER.open(req, timeout=30) as resp:
            final_url = resp.geturl()
            if not _is_cdn_url(final_url):
                raise urllib.error.URLError(
                    f"Blocked final URL outside CDN_DOMAINS: {final_url}"
                )
            with tempfile.NamedTemporaryFile(
                dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp", delete=False
            ) as tmp:
                tmp_path = Path(tmp.name)
                _stream_limited(resp, tmp, MAX_DOWNLOAD_BYTES)
        os.replace(tmp_path, dest)
        tmp_path = None
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        print(f"  WARNING: failed to download {url}: {exc}")
        return False
    return True


def _relative_path(from_file: Path, to_file: Path) -> str:
    """Compute a POSIX relative URL path from *from_file* to *to_file*."""
    return os.path.relpath(to_file, from_file.parent).replace("\\", "/")


def _resolve_vendor_dest(
    url: str, site_dir: Path, resolved_root: Path
) -> tuple[str, Path] | None:
    """Map *url* to ``(rel_vendor, dest)`` if non-symlink and confined within *resolved_root*."""
    rel_vendor = _url_to_vendor_path(url)
    dest = site_dir / rel_vendor
    if dest.is_symlink():
        return None
    if not dest.resolve().is_relative_to(resolved_root):
        return None
    return rel_vendor, dest


# ---------------------------------------------------------------------------
# CSS transitive reference handling
# ---------------------------------------------------------------------------

_CSS_URL_RE = re.compile(
    r"""url\(\s*(['"]?)(https?://[^)'"]+)\1\s*\)""",
    re.IGNORECASE,
)


def _is_css_asset(url: str, dest: Path, *, is_script: bool) -> bool:
    """Return True only when a downloaded <link> asset is a CSS stylesheet."""
    if is_script:
        return False
    if dest.suffix.lower() == ".css":
        return True
    url_path = urlparse(url).path
    return url_path.lower().endswith(".css") or bool(
        _CSS_FONT_ENDPOINT_RE.search(url_path)
    )


def _localize_css_urls(
    css_text: str,
    css_vendor_path: Path,
    site_dir: Path,
    manifest: dict[str, str],
    *,
    resolved_root: Path | None = None,
) -> str:
    """Download resources referenced by ``url()`` in CSS and rewrite paths.

    Handles transitive references such as ``.woff2`` files loaded by
    Web Fonts CSS.
    """
    root = resolved_root if resolved_root is not None else site_dir.resolve()

    def _replace_url(m: re.Match) -> str:
        quote = m.group(1)
        url = m.group(2)
        if not _is_cdn_url(url):
            return m.group(0)

        resolved_pair = _resolve_vendor_dest(url, site_dir, root)
        if resolved_pair is None:
            return m.group(0)  # skip -- symlink or path escapes site_dir
        rel_vendor, dest = resolved_pair
        if _download(url, dest):
            manifest[url] = rel_vendor
            local_rel = _relative_path(css_vendor_path, dest)
            return f"url({quote}{local_rel}{quote})"
        # Download failed -- leave the original URL so the page still works
        # online even if offline is broken for this resource.
        return m.group(0)

    return _CSS_URL_RE.sub(_replace_url, css_text)


# ---------------------------------------------------------------------------
# HTML scanning and rewriting
# ---------------------------------------------------------------------------

# Matches <link ... href="https://..."> and <script ... src="https://...">.
_LINK_RE = re.compile(
    r"""(<link\b[^>]*\bhref\s*=\s*["'])(https?://[^"']+)(["'][^>]*>)""",
    re.IGNORECASE,
)
_SCRIPT_RE = re.compile(
    r"""(<script\b[^>]*\bsrc\s*=\s*["'])(https?://[^"']+)(["'][^>]*>)""",
    re.IGNORECASE,
)


def _localize_html(
    html_file: Path,
    site_dir: Path,
    manifest: dict[str, str],
    *,
    resolved_root: Path | None = None,
    processed_css: set[Path] | None = None,
    cdn_seen: list[bool] | None = None,
) -> int:
    """Localize CDN references in a single HTML file.

    Returns the number of references rewritten.
    """
    root = resolved_root if resolved_root is not None else site_dir.resolve()
    text = html_file.read_text(encoding="utf-8")
    rewritten = 0

    for pattern, is_script in ((_LINK_RE, False), (_SCRIPT_RE, True)):
        def _rewrite_tag(m: re.Match, _is_script: bool = is_script) -> str:
            nonlocal rewritten
            prefix, url, suffix = m.group(1), m.group(2), m.group(3)
            if not _is_cdn_url(url):
                return m.group(0)
            if cdn_seen is not None:
                cdn_seen[0] = True

            resolved_pair = _resolve_vendor_dest(url, site_dir, root)
            if resolved_pair is None:
                return m.group(0)  # skip -- symlink or path escapes site_dir
            rel_vendor, dest = resolved_pair
            if not _download(url, dest):
                return m.group(0)  # keep original on failure

            manifest[url] = rel_vendor

            # Rewrite transitive url() references inside actual CSS stylesheets once per run.
            if _is_css_asset(url, dest, is_script=_is_script):
                if processed_css is None or dest not in processed_css:
                    try:
                        css_text = dest.read_text(encoding="utf-8")
                        new_css = _localize_css_urls(
                            css_text, dest, site_dir, manifest, resolved_root=root
                        )
                        if new_css != css_text:
                            dest.write_text(new_css, encoding="utf-8")
                        if processed_css is not None:
                            processed_css.add(dest)
                    except (UnicodeDecodeError, OSError) as exc:
                        print(f"  WARNING: could not process CSS in {dest}: {exc}")

            local_rel = _relative_path(html_file, dest)
            rewritten += 1
            return f"{prefix}{local_rel}{suffix}"

        text = pattern.sub(_rewrite_tag, text)

    if rewritten > 0:
        html_file.write_text(text, encoding="utf-8")

    return rewritten


# ---------------------------------------------------------------------------
# Public entry point (follows postbuild-template pattern)
# ---------------------------------------------------------------------------


def fix_localize_cdn(site_dir: Path) -> str:
    """Localize CDN resources in the built site.

    Scans all HTML files for external ``<link>`` and ``<script>`` references
    to known CDN domains, downloads them to ``vendor/``, and rewrites HTML
    tags to use local paths.

    Detection guard: skips if no CDN references are found in any HTML file.
    """
    resolved_root = site_dir.resolve()
    manifest_path = site_dir / "vendor" / "manifest.json"

    # Load existing manifest for idempotency (must be a confined JSON object).
    manifest: dict[str, str] = {}
    if manifest_path.exists() and _is_safe_site_file(manifest_path, resolved_root):
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = {str(k): str(v) for k, v in loaded.items()}
        except (json.JSONDecodeError, OSError):
            manifest = {}

    html_files = [
        p for p in sorted(site_dir.rglob("*.html")) if _is_safe_site_file(p, resolved_root)
    ]
    if not html_files:
        return "skipped -- no HTML files found"

    cdn_seen = [False]
    processed_css: set[Path] = set()
    total_rewritten = 0
    files_changed = 0
    for html_file in html_files:
        count = _localize_html(
            html_file,
            site_dir,
            manifest,
            resolved_root=resolved_root,
            processed_css=processed_css,
            cdn_seen=cdn_seen,
        )
        if count > 0:
            total_rewritten += count
            files_changed += 1

    if not cdn_seen[0]:
        return "skipped -- no CDN references found"

    # Write manifest (refuse to follow symlinks or escape site_dir).
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    if manifest_path.is_symlink() or not manifest_path.resolve().is_relative_to(resolved_root):
        return "error: vendor/manifest.json path escapes site directory"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    if total_rewritten == 0:
        return "skipped -- CDN references found but all downloads failed"
    return (
        f"applied -- localized {total_rewritten} reference(s) "
        f"in {files_changed} file(s), manifest at vendor/manifest.json"
    )


# ---------------------------------------------------------------------------
# Standalone runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python3 fix_localize_cdn.py <site-dir>")
        sys.exit(2)

    site_path = Path(sys.argv[1])
    if not site_path.is_dir():
        print(f"Error: {site_path} is not a directory")
        sys.exit(2)

    print(f"fix_localize_cdn: processing {site_path}")
    result = fix_localize_cdn(site_path)
    print(f"  {result}")

    if result.startswith("error"):
        sys.exit(1)
