#!/usr/bin/env python3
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

"""Reference Bring-Your-Own-Algorithm (BYOA) Script: Proprietary CNS BBB Scorer.

Demonstrates how a user or organization can plug a private computational model
or proprietary scoring function into the Pharmakon Discovery Engine (PkDE)
without exposing their proprietary source code to external endpoints.

Contract:
  - Accepts `--input <path>` (.json or .csv) and `--output <path>` (optional,
    defaults to stdout).
  - Computes a composite `cns_bbb_score` (0.0 to 1.0, higher is better) from:
      1. Unbound brain partition (`kp_uu_brain`, weight 0.40)
      2. P-gp / BCRP efflux ratio (`mdck_er`, weight 0.25)
      3. CNS physicochemical desirability (`mw`, `tpsa`, `logp`, `hbd`, `pka`, weight 0.20)
      4. Potency adjustment (`ic50_nm`, weight 0.15)
  - Emits structured JSON records consumed by `pkde custom run` (Phase 1) and
    evaluated offline by `pkde custom analyze` (Phase 2).
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from pathlib import Path
from typing import Any

ALGORITHM_ID = "proprietary-cns-bbb-mpo@1.2.0"


def _clamp(val: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, val))


def _monotonic_decreasing(val: float, good: float, bad: float) -> float:
    """Piecewise linear desirability: 1.0 at <= good, 0.0 at >= bad."""
    if val <= good:
        return 1.0
    if val >= bad:
        return 0.0
    return (bad - val) / (bad - good)


def _monotonic_increasing(val: float, bad: float, good: float) -> float:
    """Piecewise linear desirability: 0.0 at <= bad, 1.0 at >= good."""
    if val <= bad:
        return 0.0
    if val >= good:
        return 1.0
    return (val - bad) / (good - bad)


def _band_desirability(
    val: float, low_bad: float, low_good: float, high_good: float, high_bad: float
) -> float:
    """Trapezoidal desirability for properties with an optimal window (e.g., TPSA)."""
    if val <= low_bad or val >= high_bad:
        return 0.0
    if low_good <= val <= high_good:
        return 1.0
    if val < low_good:
        return (val - low_bad) / (low_good - low_bad)
    return (high_bad - val) / (high_bad - high_good)


def _parse_finite_float(
    row: dict[str, Any],
    field: str,
    default: float,
    cid: str,
    *,
    positive: bool = False,
    non_negative: bool = False,
) -> float:
    """Parse a finite numeric field, failing closed on NaN/Inf/invalid bounds."""
    raw = row.get(field, default)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        val = default
    elif isinstance(raw, bool):
        raise ValueError(f"Record {cid!r}: '{field}' must be numeric, got boolean {raw!r}")
    else:
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Record {cid!r}: '{field}' is not a valid number: {raw!r}") from exc
    if not math.isfinite(val):
        raise ValueError(f"Record {cid!r}: '{field}' must be finite, got {raw!r}")
    if positive and val <= 0.0:
        raise ValueError(f"Record {cid!r}: '{field}' must be > 0, got {val}")
    if non_negative and val < 0.0:
        raise ValueError(f"Record {cid!r}: '{field}' must be >= 0, got {val}")
    return val


def score_compound(row: dict[str, Any]) -> dict[str, Any]:
    """Compute proprietary CNS penetrance & potency composite score for one record."""
    if not isinstance(row, dict):
        raise ValueError(f"Expected compound record object, got {type(row).__name__}")
    raw_cid = row.get("compound_id")
    if raw_cid in (None, ""):
        raw_cid = row.get("id")
    cid = str(raw_cid) if raw_cid not in (None, "") else "unknown"

    kp_uu = _parse_finite_float(row, "kp_uu_brain", 0.0, cid, non_negative=True)
    mdck_er = _parse_finite_float(row, "mdck_er", 10.0, cid, non_negative=True)
    ic50_nm = _parse_finite_float(row, "ic50_nm", 1000.0, cid, positive=True)
    mw = _parse_finite_float(row, "mw", 500.0, cid, positive=True)
    tpsa = _parse_finite_float(row, "tpsa", 120.0, cid, non_negative=True)
    logp = _parse_finite_float(row, "logp", 5.0, cid)
    hbd = _parse_finite_float(row, "hbd", 4.0, cid, non_negative=True)
    pka = _parse_finite_float(row, "pka", 10.0, cid)

    # 1. Unbound brain partition desirability (target Kp,uu >= 0.75)
    kp_uu_desirability = _monotonic_increasing(kp_uu, bad=0.05, good=0.80)

    # 2. Efflux desirability (target MDCK-MDR1 ER <= 1.0; severe penalty >= 4.0)
    efflux_desirability = _monotonic_decreasing(mdck_er, good=1.0, bad=4.0)

    # 3. CNS physicochemical desirability across 5 descriptors
    d_mw = _monotonic_decreasing(mw, good=340.0, bad=480.0)
    d_tpsa = _band_desirability(
        tpsa, low_bad=20.0, low_good=40.0, high_good=75.0, high_bad=105.0
    )
    d_logp = _monotonic_decreasing(logp, good=2.0, bad=4.5)
    d_hbd = _monotonic_decreasing(hbd, good=1.0, bad=3.5)
    d_pka = _monotonic_decreasing(pka, good=7.0, bad=9.5)
    physchem_desirability = (d_mw + d_tpsa + d_logp + d_hbd + d_pka) / 5.0

    # 4. Potency adjustment factor (pic50 bonus for sub-10 nM leads)
    pic50 = 9.0 - math.log10(max(ic50_nm, 0.01))
    potency_desirability = _monotonic_increasing(pic50, bad=6.5, good=8.8)

    # Composite weighted score
    cns_bbb_score = _clamp(
        0.40 * kp_uu_desirability
        + 0.25 * efflux_desirability
        + 0.20 * physchem_desirability
        + 0.15 * potency_desirability
    )

    return {
        "compound_id": cid,
        "series": row.get("series"),
        "smiles": row.get("smiles"),
        "cns_bbb_score": round(cns_bbb_score, 4),
        "kp_uu_component": round(kp_uu_desirability, 4),
        "efflux_component": round(efflux_desirability, 4),
        "physchem_component": round(physchem_desirability, 4),
        "potency_component": round(potency_desirability, 4),
        "efflux_liability": mdck_er >= 2.5,
        "raw_inputs": {
            "ic50_nm": ic50_nm,
            "kp_uu_brain": kp_uu,
            "mdck_er": mdck_er,
            "mw": mw,
            "tpsa": tpsa,
            "logp": logp,
            "hbd": hbd,
            "pka": pka,
        },
    }


def load_input_records(path: Path) -> list[dict[str, Any]]:
    if path.suffix.lower() in (".csv", ".tsv"):
        delim = "\t" if path.suffix.lower() == ".tsv" else ","
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh, delimiter=delim))
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("records", "compounds", "items"):
            if isinstance(data.get(key), list):
                return data[key]
    raise ValueError(f"Unsupported JSON structure in {path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run proprietary CNS BBB multiparameter scoring algorithm."
    )
    parser.add_argument(
        "--input",
        required=True,
        type=Path,
        help="Path to input .json or .csv compound file.",
    )
    parser.add_argument(
        "--output",
        required=False,
        type=Path,
        default=None,
        help="Optional output JSON path (writes to stdout if omitted).",
    )
    args = parser.parse_args(argv)

    try:
        raw_rows = load_input_records(args.input)
        scored_records = [score_compound(row) for row in raw_rows]
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1

    payload = {
        "algorithm_id": ALGORITHM_ID,
        "metric_primary": "cns_bbb_score",
        "records": scored_records,
    }
    output_text = json.dumps(payload, indent=2, allow_nan=False) + "\n"
    if args.output is not None:
        args.output.write_text(output_text, encoding="utf-8")
    else:
        sys.stdout.write(output_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
