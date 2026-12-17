#!/usr/bin/env bash
if [ -n "${BASH_SOURCE[0]:-}" ]; then
  _PKDE_ENV_SCRIPT="${BASH_SOURCE[0]}"
elif [ -n "${ZSH_VERSION:-}" ]; then
  eval '_PKDE_ENV_SCRIPT="${(%):-%x}"'
else
  _PKDE_ENV_SCRIPT="$0"
fi
PKDE_ROOT="$(cd "$(dirname "$_PKDE_ENV_SCRIPT")/.." && pwd)"
unset _PKDE_ENV_SCRIPT
export PKDE_ROOT
export PKDE_TOOLS_HOME="$PKDE_ROOT/tools"
export PKDE_ENV_SOURCE="$PKDE_TOOLS_HOME/ENV_VERSION"
export PYTHONPATH="$PKDE_ROOT:$PKDE_ROOT/tools:$PKDE_ROOT/tools/vendor/hypex${PKDE_EXTRA_PYTHONPATH:+:$PKDE_EXTRA_PYTHONPATH}"
if [ -n "${PKDE_PYTHON:-}" ]; then
  if [ ! -f "${PKDE_PYTHON}" ] || [ ! -x "${PKDE_PYTHON}" ]; then
    echo "PKDE_PYTHON points to an invalid or non-executable path: ${PKDE_PYTHON}" >&2
    return 1 2>/dev/null || exit 1
  fi
  export PKDE_PYTHON
elif [ -x "$PKDE_ROOT/.venv/bin/python" ]; then
  export PKDE_PYTHON="$PKDE_ROOT/.venv/bin/python"
else
  _PKDE_PY3="$(command -v python3 2>/dev/null || true)"
  if [ -z "$_PKDE_PY3" ] || [ ! -f "$_PKDE_PY3" ] || [ ! -x "$_PKDE_PY3" ]; then
    echo "PKDE_PYTHON could not be resolved: python3 not found on PATH" >&2
    unset _PKDE_PY3
    return 1 2>/dev/null || exit 1
  fi
  export PKDE_PYTHON="$_PKDE_PY3"
  unset _PKDE_PY3
fi
if [ -d "$PKDE_ROOT/.venv/bin" ]; then
  export PATH="$PKDE_ROOT/bin:$PKDE_ROOT/.venv/bin:$PATH"
else
  export PATH="$PKDE_ROOT/bin:$PATH"
fi
export PKDE_NO_DIRTY_WARNING=1
if [ -z "${PKDE_PROJECT:-}" ]; then
  _ACTIVE_PTR="$PKDE_ROOT/.pkde-workspace/active-project.json"
  _RESOLVED_PROJ=""
  if [ "${PKDE_DISABLE_ACTIVE_POINTER:-0}" != "1" ] && [ -f "$_ACTIVE_PTR" ]; then
    _RESOLVED_PROJ=$("$PKDE_PYTHON" -c '
import json, pathlib, sys
repo = pathlib.Path(sys.argv[1]).resolve()
ptr = pathlib.Path(sys.argv[2])
try:
    d = json.loads(ptr.read_text(encoding="utf-8"))
except Exception:
    sys.exit(0)
if not isinstance(d, dict):
    sys.exit(0)
raw = str(d.get("project_root", "")).strip()
if not raw or raw == ".":
    sys.exit(0)
p = pathlib.Path(raw).expanduser()
cand = p.resolve() if p.is_absolute() else (repo / p).resolve()
if cand != repo and cand.is_relative_to(repo) and (cand / ".pkde").is_dir():
    print(str(cand))
' "$PKDE_ROOT" "$_ACTIVE_PTR" 2>/dev/null || true)
  fi
  if [ -n "$_RESOLVED_PROJ" ]; then
    export PKDE_PROJECT="$_RESOLVED_PROJ"
  else
    export PKDE_PROJECT="$PKDE_ROOT/.pkde-workspace/default-program"
    if [ ! -d "$PKDE_PROJECT/.pkde" ]; then
      mkdir -p "$PKDE_ROOT/.pkde-workspace"
      "$PKDE_PYTHON" -m pkde.cli init "$PKDE_PROJECT" >/dev/null 2>&1 || true
    fi
  fi
  unset _ACTIVE_PTR _RESOLVED_PROJ
fi
