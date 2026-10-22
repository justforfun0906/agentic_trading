"""Settings, paths, environment and time helpers shared by the whole harness."""
from __future__ import annotations

import csv
import os
import subprocess
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
TPE = timezone(timedelta(hours=8))

# Root .env first; discord_bot/.env as a fallback so the Qwen key lives in one place. Neither overrides the shell.
load_dotenv(ROOT / ".env")
load_dotenv(ROOT / "discord_bot" / ".env")


@lru_cache
def settings() -> dict:
    """config.yaml, or the file named by HARNESS_CONFIG (rehearsals point the blackboard and D-Plan dir elsewhere)."""
    return yaml.safe_load(Path(os.environ.get("HARNESS_CONFIG") or ROOT / "config.yaml").read_text())


@lru_cache
def agent_specs() -> dict:
    return yaml.safe_load((ROOT / "harness" / "agents.yaml").read_text())


def path(key: str) -> Path:
    p = ROOT / settings()["paths"][key]
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def env(name: str, required: bool = True) -> str:
    v = os.environ.get(name, "").strip()
    if required and not v:
        raise RuntimeError(f"{name} is not set (put it in .env)")
    return v


def now_tpe() -> datetime:
    return datetime.now(TPE).replace(microsecond=0)


def iso(dt: datetime | None = None) -> str:
    return (dt or now_tpe()).astimezone(TPE).isoformat()


@lru_cache
def universe() -> list[dict]:
    """150 stocks: code, name, market (twse/tpex), segment."""
    seg = yaml.safe_load(path("segments").read_text())
    seg_of = {str(c): s for s, codes in seg.items() for c in codes}
    with path("universe").open() as f:
        return [{**r, "segment": seg_of.get(r["code"], "unknown")} for r in csv.DictReader(f)]


def code_version() -> str:
    """git:<sha> plus '+dirty' when the working tree has uncommitted changes."""
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                             text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True,
                               text=True).stdout.strip()
        return f"git:{sha}" + ("+dirty" if dirty else "")
    except subprocess.CalledProcessError:
        return "git:none"
