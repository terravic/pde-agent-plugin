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

"""Shared hermetic test fixtures isolating ambient PKDE_* and proxy variables."""

from __future__ import annotations

from pathlib import Path

import pytest

_AMBIENT_VARS_TO_CLEAR = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "PKDE_PROJECT",
    "PKDE_PYTHON",
    "PKDE_TOOLS_HOME",
    "PKDE_PACE_DIR",
    "PKDE_DASHBOARD_HOST",
    "PKDE_DASHBOARD_PORT",
    "PKDE_WORK_ORDER_ID",
    "PKDE_RUN_ID",
    "PKDE_AGENT_ROLE",
    "PKDE_AGENT_SLUG",
    "PKDE_EXEC_TIMEOUT",
    "PKDE_LEASE_TTL_MINUTES",
    "PKDE_AUTO_SERVE_DASHBOARD",
    "PKDE_NO_AUTO_DASHBOARD",
    "PKDE_EXTRA_PYTHONPATH",
    "PKDE_OFFLINE",
    "PKDE_PACE_REQUIRE_SHARED",
    "PKDE_EXTENSIONS_DIR",
    "PKDE_DOCTOR_HTTP_TIMEOUT",
    "PKDE_AF3_PROJECT",
    "PKDE_AF3_REGION",
    "PKDE_AF3_ENDPOINT_NAME",
    "PKDE_AF3_LOCK",
    "PKDE_AG_PROJECT",
    "PKDE_AG_REGION",
    "PKDE_AG_ENDPOINT_ID",
    "PKDE_AG_ENDPOINT_DNS",
    "HYPEX_SCHEMA_DIR",
    "AGENT_REGISTRY_CLI",
    "AGENT_REGISTRY_SYNC_CONCURRENCY",
    "AGENT_REGISTRY_CLONE_DEPTH",
)


@pytest.fixture(autouse=True)
def _isolate_ambient_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Prevent ambient proxy/PKDE_* environment variables from leaking into tests."""
    for var in _AMBIENT_VARS_TO_CLEAR:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PKDE_DISABLE_ACTIVE_POINTER", "1")
    monkeypatch.setenv("PKDE_PACE_DIR", str(tmp_path / ".pkde-pace"))
