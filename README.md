# agentic_trading: an LLM agent team that runs an active ETF

> 主動AI供應鏈動能輪動: a multi-agent "fund manager" for Taiwan stocks, built for the AI CUP 2026 玉山挑戰賽
> 「Agent 基金經理人」. A team of LLM agents (Director, Quant, Bull, Bear, Trader, Sentinel, News desk,
> Concierge) runs a self-declared active ETF with NT$1B of virtual capital. Each night they write a fully
> traceable trading plan (D-Plan). Code enforces every rule.

The contest ran 2026-10-26 → 11-27. The system now runs on its own: it keeps its own book and trades on paper
at each day's VWAP (see [Post-contest operation](#post-contest-operation)).

---

## How it works

```
                 ┌──────────────────────── shared infrastructure ─────────────────────────┐
                 │ Market DB (DuckDB)    Document store (SQLite FTS)    Blackboard (SQLite) │
                 │ 60m / 1d / 1w bars    reports, news, extracted       messages, reports,  │
                 │ TW 150 + US list      fields                         theses, tool log    │
                 │ flows, margin, TXO    Tool registry: core tools + agent-built tools      │
                 └───────────────▲───────────────▲───────────────▲─────────────────────────┘
 Director ── Direction Report ──►│               │               │
 Quant ◄──── indicator requests ─┤               │               │
 Bull / Bear ── per-stock cases ►│               │               │
 Trader ── target portfolio + theses ────────────┤               │
 Sentinel ── what changed since yesterday ───────┘               │
 Compliance (code) ── checks → orders → D-Plan JSON              │
 Concierge (Discord) ── answers, data requests, daily summaries ─┘
```

**Principles**

1. **Agents decide, code enforces.** Agents pick the direction, names, weights and reasoning. Code computes share
   counts, IDs and the D-Plan, and runs every rule check (holdings 20–30, single-name caps, cash band,
   posture, Active Share). No agent ever writes a share count.
2. **Every number comes from a tool call.** Agents may only cite values that a logged tool call returned, and
   cite them by call id. The D-Plan assembler takes observation values from the tool log, never from LLM text.
3. **Agents can build tools.** Every agent except the Concierge can write a new tool with `create_tool`. The tool
   is sandboxed and tested, then git-committed and shared with everyone. Quant owns data and indicators.
4. **Fail safe.** If any stage fails or runs out of budget, the system still emits a valid no-trade D-Plan.
5. **Humans supply data, never opinions.** People can upload the files that agents ask for. Their free text never
   reaches the decision agents.

**Daily cycle** (Taipei time, cron from `harness/ops.py`)

| Time | Job | What happens |
|---|---|---|
| 17:30, 23:15 | `fetch` | Prices, institutional flows, margin, TAIEX options, US markets, revenue |
| every 10 min | `news-collect` | Yahoo股市 RSS headlines into the document store |
| 23:35 (fallbacks 00:30, 02:00) | `run-a` | News desk → Sentinel → Bull/Bear on holdings and candidates → Trader → Compliance → D-Plan for T |
| 07:00 | `run-b` | Overnight US/news recheck; the Trader may revise the plan |
| 09:00–13:30 | `site` | The fund site refreshes NAV from live prices |
| Sun 18:30 | `director` | Weekly Direction Report (regime, focus segments, cash range) |

## Repository layout

| Path | What |
|---|---|
| `harness/agent.py` | Agent runtime: the tool-calling loop, budgets, schema-checked `finish`, evidence check |
| `harness/agents.yaml`, `harness/prompts/` | Agent roles, tool permissions, model tiers, prompts (prompts are code: a change means a new `code_version`) |
| `harness/workflows.py` | `day0` (initial build) and `daily` (Run A/B) workflows |
| `harness/tools_core.py`, `registry.py`, `sandbox.py` | Core tools, tool registry, sandbox for agent-written code |
| `harness/generated/` | Tools the agents wrote themselves |
| `harness/compliance.py`, `dplan_build.py`, `dplan.py` | Rule checks, order sizing, D-Plan assembly and schema validation |
| `harness/ledger.py` | Our own book: seed account + every D-Plan filled at the day's VWAP |
| `harness/memory.py` | Context packing, history compaction, long-term memory and decision journal |
| `harness/marketdb.py`, `fetch.py`, `sdk.py` | Market DB (writes only through these; look-ahead guard via `avail_at`) |
| `harness/news.py`, `signals.py`, `screen.py` | News, sentiment signals (margin, options), uptrend screen |
| `harness/fundsite.py`, `dashboard.py` | Public fund site and the Discord `!dashboard` chart |
| `harness/ops.py` | Scheduled jobs, cron install, notices, keepalive |
| `discord_bot/` | Discord bot in front of the Concierge |
| `docs/` | Contest documents (Markdown conversions in `docs/md/`) and design notes |
| `HARNESS.md` | Full architecture: agents, infrastructure, workflows, risks and controls |
| `STRATEGY.md`, `PLAN.md` | Fund theme, portfolio construction, signal roadmap, original build plan |
| `tests/` | Unit tests |

## Setup

Python ≥ 3.11.

```bash
uv venv .venv-linux
uv pip install --python .venv-linux/bin/python -r requirements.txt
cp discord_bot/.env.example discord_bot/.env     # then fill in
```

API keys and settings go in `.env` (repo root) and `discord_bot/.env`. Both are gitignored and must never be
committed.

| Variable | Used for |
|---|---|
| `QWEN_API_KEY` | LLM: Qwen through DashScope's OpenAI-compatible API (models pinned in `config.yaml` → `llm.tiers`) |
| `FUGLE_API_KEY` | Taiwan intraday and daily prices, live average price |
| `FINMIND_TOKEN` | Institutional flows, revenue, fundamentals |
| `DISCORD_TOKEN`, `ALLOWED_USER_IDS` | Discord bot |
| `ESUN_EMAIL`, `ESUN_PASSWORD` | Contest backend (disabled since the contest ended) |

Everything else is in `config.yaml`: LLM tiers, concurrency, sandbox limits, memory budgets, screen settings and
fund declaration.

## Usage

```bash
PY=.venv-linux/bin/python

$PY -m harness.cli data backfill            # first-time market data load
$PY -m harness.cli day0                     # initial build: Director, Bull/Bear over the universe, first portfolio
$PY -m harness.ops run-a                    # tonight's run → out/dplan/D-Plan_<team>_<T>.json
$PY -m harness.ops run-b                    # morning recheck
$PY -m harness.ops status                   # what ran, what's pending
$PY -m harness.ops install-cron             # install the daily schedule

$PY -m harness.cli agent quant "20-day relative strength of the CCL segment vs TAIEX"   # one agent, ad hoc
$PY -m harness.cli runs                     # recent runs;  `run <id>` for one run's agents and tool calls

$PY -m harness.ledger show                  # our book: cash, holdings, fills and their VWAP source
$PY -m harness.memory show --scope 2383     # what the agents remember about a stock

.venv-linux/bin/python discord_bot/bot.py   # Discord Concierge (!status, !dashboard, !requests, questions)
$PY -m pytest -q
```

Long manual runs should be detached so they survive the terminal:
`setsid nohup $PY -m harness.ops run-a --force > data/logs/manual.log 2>&1 & disown`.

## Context and memory

Long-running agents tend to forget and to invent things. `harness/memory.py` addresses both:

- **Background data** is shrunk structurally to a character budget. It always stays valid JSON, and the agent is
  told what was left out and which tool would fetch it.
- **Within a run**, older tool results are replaced by stubs (`[compacted] call #N`) once the conversation passes
  its budget. The call id can still be cited and re-read.
- **Across days**, the code journals every Trader decision and Director direction. Five trading days later it
  scores each against TAIEX; the LLM never writes those numbers. Agents can also store lessons, which must cite
  this run's tool calls, and notes with `remember`, and search them with `recall`.
- **Staleness**: every memory is dated and expires (decisions 45 days, outcomes 90, lessons 60, notes 10). A
  near-duplicate lesson replaces the older one. Recall never looks past the run's `as_of`. The shared rules tell
  agents that memory is past judgment and every number must be fetched again.

## Post-contest operation

Since 2026-12-02 (`portal.enabled: false`), there is no DataPack and nothing is submitted:

- **Book.** It starts from the final official account (`data/book/seed.json`). Every later D-Plan is applied and
  filled at that day's VWAP. The price source, in order of preference, is Fugle's average price, then 60-minute
  bars (Σ typical price × volume / Σ volume), then daily (H+L+C)/3, then the close. Fees are 0.1425% per trade
  plus 0.3% tax on sells.
- **Risk.** It is back to normal: cash 3–23%, enforced by the DirectionReport schema, and the end-of-contest
  offense rules are gone (`backups/strategy-2026-11-24/` keeps the prompts from before them).

Details are in [`docs/post_contest_ops.md`](docs/post_contest_ops.md).

## What is not in the repo

Market data, the blackboard, DataPacks, D-Plans, evidence, logs and research reports are all gitignored
(`data/`, `out/`, `evidence/`, `research/`). Broker research reports are copyrighted; only extracted fields are
ever sent to external APIs.

## Disclaimer

This is a research and competition project. It trades virtual capital only and is not investment advice.
