"""Tool registry: core tools (written by us) + generated tools (written by agents, run in the sandbox)."""
from __future__ import annotations

import fnmatch
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from pydantic import BaseModel, ValidationError

from .config import ROOT, settings
from .sandbox import run_job
from .sdk import read_spec

if TYPE_CHECKING:
    from .agent import AgentSpec, Harness


@dataclass
class ToolContext:
    harness: "Harness"
    agent: "AgentSpec"
    run_id: int
    agent_run_id: int
    depth: int
    as_of: str


@dataclass
class ToolOutput:
    """What a handler returns. `sources` feeds the D-Plan evidence trail."""
    result: Any
    sources: list[dict] = field(default_factory=list)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., Awaitable[Any]]
    origin: str = "core"                      # core | generated
    model: type[BaseModel] | None = None      # core tools validate args with pydantic
    meta: dict = field(default_factory=dict)

    def openai_spec(self) -> dict:
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                  "parameters": self.parameters}}


def inline_refs(schema: dict) -> dict:
    """Pydantic emits $defs/$ref; inline them so every provider's function-calling parser accepts the schema."""
    defs = schema.pop("$defs", {})

    def walk(x):
        if isinstance(x, dict):
            if "$ref" in x:
                return walk(dict(defs[x["$ref"].split("/")[-1]]))
            return {k: walk(v) for k, v in x.items() if k != "title"}
        if isinstance(x, list):
            return [walk(v) for v in x]
        return x

    return walk(schema)


CORE: dict[str, Tool] = {}


def core_tool(name: str, description: str, args: type[BaseModel]):
    """Register `async def handler(ctx, a: ArgsModel) -> ToolOutput | Any` as a core tool."""
    def deco(fn):
        CORE[name] = Tool(name, description, inline_refs(args.model_json_schema()), fn, "core", args)
        return fn
    return deco


class Registry:
    def __init__(self):
        from . import tools_core  # noqa: F401  (registers the core tools)

        self.gen_dir = ROOT / settings()["paths"]["generated_tools"]
        self.gen_dir.mkdir(parents=True, exist_ok=True)
        self.tools: dict[str, Tool] = {}
        self.reload()

    def reload(self):
        self.tools = dict(CORE)
        for f in sorted(self.gen_dir.glob("*.py")):
            if f.name.startswith("_"):
                continue
            try:
                spec = read_spec(f)
            except Exception:
                continue
            self.tools[spec["name"]] = self._generated(spec, f)

    def _generated(self, spec: dict, file: Path) -> Tool:
        async def handler(ctx: ToolContext, **params):
            out = await run_job({"mode": "run", "module_path": str(file), "params": params, "as_of": ctx.as_of})
            if not out.get("ok"):
                raise RuntimeError(out.get("error", "tool failed") + "\n" + out.get("traceback", ""))
            return ToolOutput(out["result"], [{"kind": "market_db", "tool": spec["name"], "params": params}])

        desc = f"[agent-built by {spec.get('author', '?')}, v{spec.get('version', 1)}] {spec['description']}"
        return Tool(spec["name"], desc, spec["parameters"], handler, "generated", None, spec)

    def for_agent(self, agent: "AgentSpec") -> list[Tool]:
        def ok(name):
            if any(fnmatch.fnmatch(name, p) for p in agent.deny):
                return False
            if self.tools[name].origin == "generated":
                return True               # agent-built analytics are open to everyone
            return any(fnmatch.fnmatch(name, p) for p in agent.tools)
        return [t for n, t in self.tools.items() if ok(n)]

    async def call(self, ctx: ToolContext, name: str, raw_args: str | dict) -> tuple[bool, str, int]:
        """Execute a tool, log it on the blackboard, return (ok, text for the LLM, call_id)."""
        bb = ctx.harness.bb
        t0 = time.monotonic()
        sources: list[dict] = []
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        except json.JSONDecodeError as e:
            args, ok, result = {"_raw": raw_args}, False, f"invalid JSON arguments: {e}"
        else:
            tool = next((t for t in self.for_agent(ctx.agent) if t.name == name), None)
            if tool is None:
                ok, result = False, f"tool {name!r} does not exist or is not allowed for {ctx.agent.name}"
            else:
                try:
                    if tool.model is not None:
                        out = await tool.handler(ctx, tool.model(**args))
                    else:
                        out = await tool.handler(ctx, **args)
                    if isinstance(out, ToolOutput):
                        out, sources = out.result, out.sources
                    ok, result = True, out
                except ValidationError as e:
                    ok, result = False, f"invalid arguments: {e.errors(include_url=False)}"
                except Exception as e:
                    ok, result = False, f"{type(e).__name__}: {e}"
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
        call_id = bb.log_tool_call(ctx.run_id, ctx.agent_run_id, ctx.agent.name, name, args, ok, text, sources,
                                   int((time.monotonic() - t0) * 1000))
        limit = settings()["harness"]["tool_result_max_chars"]
        shown = text if len(text) <= limit else (
            text[:limit] + f"\n…(truncated, {len(text)} chars total; use get_tool_result(call_id={call_id}, offset={limit}))")
        return ok, f"[call #{call_id}] " + ("" if ok else "ERROR: ") + shown, call_id
