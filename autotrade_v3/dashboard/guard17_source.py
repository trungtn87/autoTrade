"""Read-only official GUARD17 artifact loader for the V3 LAB Backtest Dashboard.

Reads strictly from `research/v3_lab_11_plus31/outputs/plus43_guard17/`
(or `AUTOTRADE_PLUS43_GUARD17_DIR` when overridden) and verifies SHA-256
checksums from RUN_MANIFEST.json before rendering. Zero BingX runtime dependency.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GUARD17_OUTPUT = REPO_ROOT / "research" / "v3_lab_11_plus31" / "outputs" / "plus43_guard17"

REQUIRED_FILES: tuple[str, ...] = (
    "RUN_MANIFEST.json",
    "GUARD17_REGISTRY.csv",
    "PORTFOLIO_SUMMARY_GUARD17.csv",
    "PER_COMBO_GUARD17.csv",
    "BUY_SELL_GUARD17.csv",
    "YEARLY_GUARD17.csv",
    "DAILY_EQUITY_GUARD17.csv",
)


def guard17_output_dir() -> Path:
    override = os.environ.get("AUTOTRADE_PLUS43_GUARD17_DIR", "").strip()
    return Path(override) if override else DEFAULT_GUARD17_OUTPUT


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_guard17_artifacts(base_dir: Path | None = None) -> tuple[bool, str, dict[str, Any]]:
    """Fail-closed verification of GUARD17 official artifacts and SHA256 hashes."""
    out = base_dir or guard17_output_dir()
    if not out.is_dir():
        return False, f"Missing GUARD17 directory: {out}", {}
    for fname in REQUIRED_FILES:
        if not (out / fname).is_file():
            return False, f"Missing GUARD17 artifact: {fname}", {}
    try:
        manifest = json.loads((out / "RUN_MANIFEST.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"Invalid RUN_MANIFEST.json: {exc}", {}

    expected_hashes = manifest.get("artifact_sha256") or {}
    for fname, exp_sha in expected_hashes.items():
        fp = out / fname
        if not fp.is_file():
            return False, f"Missing checksummed artifact: {fname}", manifest
        act_sha = _sha256_file(fp)
        if act_sha != exp_sha:
            return False, f"SHA-256 mismatch on {fname}: {act_sha} != {exp_sha}", manifest

    return True, "VERIFIED", manifest


def load_guard17_bundle(base_dir: Path | None = None) -> dict[str, Any]:
    """Load verified GUARD17 registry, portfolio summary, per-combo, yearly, buy/sell, and curves."""
    out = base_dir or guard17_output_dir()
    ok, msg, manifest = verify_guard17_artifacts(out)
    if not ok:
        return {"verified": False, "error": msg, "manifest": manifest}

    return {
        "verified": True,
        "error": "",
        "output_dir": str(out),
        "manifest": manifest,
        "registry": pd.read_csv(out / "GUARD17_REGISTRY.csv"),
        "portfolio": pd.read_csv(out / "PORTFOLIO_SUMMARY_GUARD17.csv"),
        "per_combo": pd.read_csv(out / "PER_COMBO_GUARD17.csv"),
        "buy_sell": pd.read_csv(out / "BUY_SELL_GUARD17.csv"),
        "yearly": pd.read_csv(out / "YEARLY_GUARD17.csv"),
        "daily_equity": pd.read_csv(out / "DAILY_EQUITY_GUARD17.csv"),
    }


def load_combo_portfolio_trades(
    *,
    profile: str = "BASE",
    strategy_key: str | None = None,
    base_dir: Path | None = None,
) -> pd.DataFrame:
    """Load portfolio trade logs for a profile, optionally filtered to one canonical strategy_key."""
    out = base_dir or guard17_output_dir()
    prof_u = profile.strip().upper()
    if prof_u not in ("BASE", "STRESS"):
        prof_u = "BASE"
    p = out / f"TRADE_LOGS_PORTFOLIO_GUARD17_{prof_u}.csv"
    if not p.is_file():
        return pd.DataFrame()
    df = pd.read_csv(p)
    if strategy_key:
        df = df.loc[df["strategy_key"].astype(str).str.upper() == strategy_key.strip().upper()].copy()
    return df
