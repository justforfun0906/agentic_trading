"""Agent runtime: the tool-calling loop every agent runs, and the Harness that wires agents, tools and the
blackboard together.

Loop: system prompt + task → the model calls tools (in parallel when it asks for several) → … → it calls
`finish` with output matching its schema. Invalid output is sent back with the validation errors. Near the
step/tool/time budget the model is forced to call `finish`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field

from pydantic import ValidationError

from . import memory
from .blackboard import Blackboard
from .config import ROOT, agent_specs, code_version, iso, settings
from .llm import LLM, Usage, to_traditional
from .registry import Registry, ToolContext, inline_refs
from .schemas import SCHEMAS

log = logging.getLogger(__name__)
PROMPTS = ROOT / "harness" / "prompts"


@dataclass
class AgentSpec:
    name: str
    title: str
    tier: str
    output: str
    role: str = ""
    tools: list[str] = field(default_factory=lambda: ["*"])
    deny: list[str] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)
    can_ask: list[str] = field(default_factory=lambda: ["*"])
    can_create_tools: bool = True
    max_steps: int = 25
    max_tool_calls: int = 60
    timeout_s: int = 900


@dataclass
class AgentResult:
    agent_run_id: int
    status: str            # ok | invalid_output | failed
    result: dict | None
    usage: Usage


def _evidence_ids(obj) -> set[int]:
    found: set[int] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "evidence" and isinstance(v, list):
                found |= {int(x) for x in v if isinstance(x, int) or (isinstance(x, str) and x.isdigit())}
            else:
                found |= _evidence_ids(v)
    elif isinstance(obj, list):
        for v in obj:
            found |= _evidence_ids(v)
    return found


class Harness:
    def __init__(self, bb: Blackboard | None = None, llm: LLM | None = None):
        self.bb = bb or Blackboard()
        self.llm = llm or LLM()
        self.registry = Registry()
        self.specs = {n: AgentSpec(name=n, **s) for n, s in agent_specs()["agents"].items()}
        self.shared_prompt = (PROMPTS / "_shared.md").read_text()

    # --- runs -------------------------------------------------------------------------------------------
    def start_run(self, kind: str, as_of: str | None = None, meta: dict | None = None) -> int:
        return self.bb.start_run(kind, as_of or iso(), code_version(), meta)

    # --- prompts ----------------------------------------------------------------------------------------
    def system_prompt(self, spec: AgentSpec, as_of: str, schema_name: str) -> str:
        fund = dict(settings()["fund"])
        declared = self.bb.get_artifact("strategy_doc", "current")   # the submitted document is the declaration
        if declared:
            fund.update({k: declared["content"][k] for k in ("name", "theme", "philosophy")})
        colleagues = "\n".join(f"- `{s.name}`（{s.title}）：{s.role}" for s in self.specs.values() if s.name != spec.name)
        role_file = PROMPTS / f"{spec.name}.md"
        return self.shared_prompt.format(
            agent=spec.name, title=spec.title, as_of=as_of, colleagues=colleagues,
            fund_name=fund["name"], theme=fund["theme"], philosophy=fund["philosophy"],
            guidance=json.dumps(fund["guidance"], ensure_ascii=False),
            can_create_tools="可以" if spec.can_create_tools else "不可以（需要新工具時請 ask_agent 給 quant）",
            schema=schema_name,
        ) + "\n\n" + (role_file.read_text() if role_file.exists() else "")

    # --- the loop ---------------------------------------------------------------------------------------
    async def run_agent(self, name: str, task: str, run_id: int, parent_id: int | None = None, depth: int = 0,
                        context: dict | None = None, schema: str | None = None) -> AgentResult:
        spec = self.specs[name]
        schema_name = schema or ("Answer" if parent_id else spec.output)
        model_cls = SCHEMAS[schema_name]
        run = self.bb.get_run(run_id)
        as_of = run["as_of"]
        ar_id = self.bb.start_agent_run(run_id, name, task, parent_id, depth, self.llm.model_of(spec.tier))
        ctx = ToolContext(self, spec, run_id, ar_id, depth, as_of)

        tools = self.registry.for_agent(spec)
        names = {t.name for t in tools}
        finish = {"type": "function", "function": {
            "name": "finish", "description": f"Submit your final result ({schema_name}). Ends your turn.",
            "parameters": inline_refs(model_cls.model_json_schema())}}
        tool_specs = [t.openai_spec() for t in tools] + [finish]

        user = f"## 任務\n{task}\n"
        if context:
            # shrunk structurally to the budget (always valid JSON) and the agent is told what was left out
            blob, omitted = memory.pack_context(context)
            if omitted:
                log.warning("%s context over budget: shortened %s", name, omitted[:8])
            user += f"\n## 背景資料\n```json\n{blob}\n```\n"
            if omitted:
                user += ("（背景資料超過長度上限，以下部分已縮短，需要時用工具查詢：" + "；".join(omitted[:20])
                         + ("…" if len(omitted) > 20 else "") + "）\n")
        user += memory.brief(self.bb, name, as_of, task, context)
        inbox = self.bb.inbox(name, run_id=run_id)
        if inbox:
            user += "\n## 同事留言\n" + "\n".join(f"- [{m['sender']}] {m['subject']}: {m['body']}" for m in inbox)
        messages = [{"role": "system", "content": self.system_prompt(spec, as_of, schema_name)},
                    {"role": "user", "content": user}]

        usage, n_tools, status, result = Usage(), 0, "failed", None
        calls: dict[str, tuple[int, str]] = {}     # tool_call_id → (blackboard call id, tool), for compaction
        deadline = time.monotonic() + spec.timeout_s
        try:
            ask = [t for t in tool_specs if t["function"]["name"] == "request_human_data"]
            last_call = False
            for step in range(spec.max_steps):
                force = (step >= spec.max_steps - 2 or n_tools >= spec.max_tool_calls
                         or deadline - time.monotonic() < 90)
                hard = step >= spec.max_steps - 1 or deadline - time.monotonic() < 60
                if force and not hard and ask and not last_call:
                    # out of budget: one turn that may still ask the team for missing data, then finish
                    last_call = True
                    messages.append({"role": "user", "content": "工具預算已用完。若有影響結論的資料缺口，現在用 "
                                     "`request_human_data` 提出（可與 `finish` 同時呼叫）；否則直接呼叫 `finish`。"})
                    tools, choice = [finish, *ask], None
                else:
                    tools = [finish] if force else tool_specs
                    choice = {"type": "function", "function": {"name": "finish"}} if force else None
                if memory.compact_history(messages, calls):
                    log.info("%s#%s: compacted old tool results", name, ar_id)
                comp = await self.llm.complete(spec.tier, messages, tools, choice)
                usage.add(comp.usage)
                messages.append(comp.message)
                if not comp.tool_calls:
                    messages.append({"role": "user", "content": "請繼續呼叫工具取得需要的資料，或呼叫 `finish` 提交符合格式的最終結果。"})
                    continue

                others = [c for c in comp.tool_calls if c["name"] != "finish"]
                outs = await asyncio.gather(*(self.registry.call(ctx, c["name"], c["arguments"]) for c in others))
                n_tools += sum(c["name"] != "request_human_data" for c in others)   # asking is never rationed
                for c, (_, text, cid) in zip(others, outs):
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": text})
                    if cid:
                        calls[c["id"]] = (cid, c["name"])

                done = False
                for c in (c for c in comp.tool_calls if c["name"] == "finish"):
                    if done:
                        messages.append({"role": "tool", "tool_call_id": c["id"], "content": "ignored (already finished)"})
                        continue
                    ok, feedback, parsed = self._check_finish(c["arguments"], model_cls, run_id)
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": feedback})
                    if ok:
                        result, status, done = to_traditional(parsed), "ok", True
                    else:
                        status = "invalid_output"
                if done:
                    break
        except Exception as e:
            log.exception("agent %s failed", name)
            result = {"error": f"{type(e).__name__}: {e}"}
            status = "failed"
        self.bb.end_agent_run(ar_id, status, result, usage, n_tools)
        if status == "ok" and isinstance(result, dict) and result.get("data_gaps") and "request_human_data" in names:
            for g in result["data_gaps"][:2]:   # declared gaps become requests to the team (code files them)
                tickers = g.get("tickers") or ([result["ticker"]] if result.get("ticker") else [])
                rid, how = self.bb.request_data(run_id, name, g["what"], g["why"], tickers)
                log.info("%s#%s data gap → request %s (%s)", name, ar_id, rid, how)
        if status == "ok":
            log.info("%s#%s ok (%d llm calls, %d tools, %d/%d tok)", name, ar_id, usage.calls, n_tools,
                     usage.input_tokens, usage.output_tokens)
        else:
            log.warning("%s#%s ended with %s", name, ar_id, status)
        return AgentResult(ar_id, status, result, usage)

    def _check_finish(self, raw: str, model_cls, run_id: int) -> tuple[bool, str, dict | None]:
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
            obj = model_cls.model_validate(data)
        except json.JSONDecodeError as e:
            return False, f"REJECTED: arguments are not valid JSON ({e}). Call finish again.", None
        except ValidationError as e:
            errs = [{"loc": ".".join(map(str, er["loc"])), "msg": er["msg"]} for er in e.errors(include_url=False)][:15]
            return False, f"REJECTED: output does not match {model_cls.__name__}: {json.dumps(errs, ensure_ascii=False)}. Fix and call finish again.", None
        dumped = obj.model_dump(mode="json")
        ids = _evidence_ids(dumped)
        if ids:
            known = {r["id"] for r in self.bb._all(
                f"SELECT id FROM tool_calls WHERE run_id=? AND ok=1 AND id IN ({','.join('?' * len(ids))})",
                (run_id, *ids))}
            missing = sorted(ids - known)
            if missing:
                return False, (f"REJECTED: evidence ids {missing} are not successful tool calls in this run. "
                               "Cite only [call #N] ids you actually received. Call finish again."), None
        return True, "accepted", dumped
