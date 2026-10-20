"""Static checks + isolated subprocess execution for agent-written code.

Best-effort isolation, not a security boundary against a determined attacker: an import allowlist and banned
names checked on the AST, a stripped environment (no API keys), rlimits, sockets disabled, cwd in data/sandbox.
"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import sys

from .config import ROOT, path, settings

MARKER = "@@SANDBOX_RESULT@@"
BANNED_NAMES = {"eval", "exec", "compile", "open", "__import__", "globals", "locals", "vars", "input",
                "breakpoint", "exit", "quit", "getattr", "setattr", "delattr"}
ALLOWED_DUNDERS = {"__name__", "__doc__", "__init__", "__len__", "__repr__", "__str__"}
FILE_IO = re.compile(r"^(read_\w+|to_(csv|json|pickle|parquet|excel|sql|feather|hdf|clipboard|stata|orc|html|xml|latex))$")


def check_code(code: str) -> list[str]:
    """Return a list of problems; empty means the code passed the static checks."""
    allowed = set(settings()["harness"]["sandbox"]["allowed_imports"])
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"SyntaxError: {e}"]
    problems = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            mods = [(node.module or "").split(".")[0]]
        else:
            mods = []
        problems += [f"import of {m!r} is not allowed (allowed: {sorted(allowed)})" for m in mods if m not in allowed]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in BANNED_NAMES:
            problems.append(f"call to {node.func.id!r} is not allowed")
        # bare references (e.g. `f = eval`); `open` is exempt because it is a normal OHLC column name
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in BANNED_NAMES - {"open"}:
            problems.append(f"use of {node.id!r} is not allowed")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr not in ALLOWED_DUNDERS:
                problems.append(f"dunder attribute {node.attr!r} is not allowed")
            if FILE_IO.match(node.attr):
                problems.append(f"file I/O method {node.attr!r} is not allowed; get data through `sdk`")
    return sorted(set(problems))


async def run_job(job: dict) -> dict:
    sb = settings()["harness"]["sandbox"]
    workdir = path("sandbox_dir")
    workdir.mkdir(parents=True, exist_ok=True)
    job = {"memory_mb": sb["memory_mb"], "timeout_s": sb["timeout_s"],
           "market_db": str(path("market_db")), "tools_dir": str(ROOT / settings()["paths"]["generated_tools"]),
           "segments_file": str(path("segments")), "universe_file": str(path("universe")), **job}
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(workdir), "PYTHONHASHSEED": "0",
           "OMP_NUM_THREADS": "2", "OPENBLAS_NUM_THREADS": "2", "MPLBACKEND": "Agg"}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(ROOT / "harness" / "sandbox_runner.py"),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        cwd=str(workdir), env=env)
    try:
        out, err = await asyncio.wait_for(proc.communicate(json.dumps(job).encode()), sb["timeout_s"] + 15)
    except asyncio.TimeoutError:
        proc.kill()
        return {"ok": False, "error": f"timeout after {sb['timeout_s']}s"}
    text = out.decode(errors="replace")
    i = text.rfind(MARKER)
    if i < 0:
        return {"ok": False, "error": f"sandbox crashed (exit {proc.returncode})",
                "stderr": err.decode(errors="replace")[-2000:]}
    return json.loads(text[i + len(MARKER):])
