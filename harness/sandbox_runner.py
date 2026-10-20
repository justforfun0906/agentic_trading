"""Executed in a child process by sandbox.py: `python -I sandbox_runner.py < job.json`.

Applies resource limits, disables networking, runs the job, prints one JSON line prefixed with MARKER.
"""
import contextlib
import importlib.util
import io
import json
import math
import resource
import socket
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
MARKER = "@@SANDBOX_RESULT@@"
MAX_ROWS = 500


def _blocked(*a, **k):
    raise PermissionError("network access is disabled in the sandbox")


def serialize(x):
    import numpy as np
    import pandas as pd

    if isinstance(x, pd.Series):
        x = x.to_frame()
    if isinstance(x, pd.DataFrame):
        df = x.reset_index() if not isinstance(x.index, pd.RangeIndex) else x
        out = df.tail(MAX_ROWS) if len(df) > MAX_ROWS else df
        return {"type": "dataframe", "n_rows": len(df), "truncated_to_last": MAX_ROWS if len(df) > MAX_ROWS else None,
                "columns": [str(c) for c in out.columns],
                "rows": json.loads(out.to_json(orient="values", date_format="iso", double_precision=6))}
    if isinstance(x, dict):
        return {str(k): serialize(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [serialize(v) for v in x]
    if isinstance(x, np.generic):
        x = x.item()
    if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
        return None
    if isinstance(x, (pd.Timestamp,)):
        return x.isoformat()
    if isinstance(x, (str, int, float, bool)) or x is None:
        return x
    return str(x)


def load_module(p: str):
    spec = importlib.util.spec_from_file_location("tool_under_run", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    job = json.loads(sys.stdin.read())
    mem = job["memory_mb"] * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
    resource.setrlimit(resource.RLIMIT_CPU, (job["timeout_s"], job["timeout_s"] + 5))

    import numpy as np  # noqa: F401  (pre-import before the network is cut, so imports stay cheap)
    import pandas as pd

    from harness.sdk import SDK

    socket.socket = _blocked
    socket.create_connection = _blocked
    socket.getaddrinfo = _blocked

    sdk = SDK(job["market_db"], job.get("as_of"), job["tools_dir"], job["segments_file"], job["universe_file"])
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            if job["mode"] == "run":
                result = load_module(job["module_path"]).run(sdk, **job.get("params", {}))
            elif job["mode"] == "test":
                mod = load_module(job["module_path"])
                mod.test(sdk)
                result = mod.run(sdk, **job.get("params", {})) if job.get("params") is not None else "tests passed"
            elif job["mode"] == "exec":
                ns = {"sdk": sdk, "pd": pd, "np": np}
                exec(compile(job["code"], "<run_python>", "exec"), ns)
                result = ns.get("result", "(no `result` variable set)")
            else:
                raise ValueError(f"unknown mode {job['mode']}")
        out = {"ok": True, "result": serialize(result)}
    except BaseException as e:  # report everything, including assertion failures in tests
        tb = traceback.format_exc(limit=6)
        out = {"ok": False, "error": f"{type(e).__name__}: {e}", "traceback": tb[-3000:]}
    out["stdout"] = buf.getvalue()[-3000:]
    sys.__stdout__.write(MARKER + json.dumps(out, ensure_ascii=False, default=str) + "\n")


if __name__ == "__main__":
    main()
