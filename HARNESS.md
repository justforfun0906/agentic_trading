# Agent Harness Design

This replaces the fixed pipeline in `PLAN.md` §2–3 and the role design in `STRATEGY.md` §3.
These parts still apply: the hard rules and D-Plan rules (CLAUDE.md), the theme and philosophy, the sleeve
structure and risk controls (STRATEGY §4–6, now *guidance* for the agents plus *hard limits* in Compliance), the
signal sources (PLAN §5) and the infrastructure (PLAN §5b, with Discord instead of Telegram).

## 1. Principles

1. **Agents decide, code enforces.** Agents choose direction, names, weights and reasoning. Code computes share
   counts, IDs, the D-Plan, and every rule check. No agent ever writes a share count or a D-Plan ID.
2. **Every number comes from a tool call.** Agents may only cite numbers that a logged tool call returned. The
   D-Plan assembler takes observation values from the tool log, never from LLM text.
3. **Everything is versioned.** Prompts, config, core tools *and tools the agents write* live in git.
   `code_version` = the commit at the end of the run. Rules: parameters and prompts count as code.
4. **Fail safe.** If any stage fails or runs out of time, emit a valid no-trade D-Plan.
5. **Humans supply data, never opinions.** The user may upload reports or files the agents asked for. Free-text
   user messages are never forwarded to decision agents (rules: no human intervention). All uploads are logged.

## 2. Overview

```
                   ┌──────────────────────── shared infrastructure ─────────────────────────┐
                   │ Market DB (DuckDB)    Document store (SQLite FTS)    Blackboard (SQLite) │
                   │ 60m / 1d / 1w bars     reports, news, extracted       messages, reports, │
                   │ TW 150 + US list       fields                         theses, run logs   │
                   │ flows, revenue, PER   Tool registry: core tools + Quant-generated tools  │
                   └───────────────▲───────────────▲───────────────▲─────────────────────────┘
                                   │ tools         │ tools         │ messages
   Director ── Direction Report ──►│               │               │
   Quant ◄──── indicator requests from any agent ──┤               │
   Bull / Bear ── per-stock reports ──────────────►│               │
   Trader ── portfolio + theses ───────────────────┤               │
   Sentinel ── change classification (daily) ──────┘               │
   Compliance (code) ── checks / orders / D-Plan ──► out/D-Plan_*.json
   Concierge (Discord) ── read-only summaries, Bloomberg-agent prompts ──► Discord
```

## 3. Agents

| Agent | Model tier | Main tools | Output (stored on the blackboard) | Writes code? |
|---|---|---|---|---|
| **Director** 主管 | strongest (qwen-max class) | macro/US data, segment rotation tables, docs search, ask Quant | **Direction Report**: regime; core direction + weight range; satellite segments + weight range; defensive sleeve yes/no + range; cash range; "what would change this view" | yes (`create_tool` / `run_python`) |
| **Quant** | mid | DB read, indicator library, sandboxed code runner, test runner, tool registration | Indicator values / tables for requesters; new registered tools | **yes** (main owner of data/indicator tools) |
| **Bull** 看多 | mid (qwen-plus class) | DB, indicators, docs search, ask Quant | Per stock: one-paragraph summary + report arguing to buy/hold, citing tool results | yes (`create_tool` / `run_python`) |
| **Bear** 看空 | mid | same | Per stock: summary + report arguing not to buy/to sell | yes (`create_tool` / `run_python`) |
| **Trader** 交易員 | strongest | everything read-only, ask Quant, read Bull/Bear | Target portfolio (ticker, sleeve, weight) + a **thesis** per holding | yes (`create_tool` / `run_python`) |
| **Sentinel** | light (qwen-turbo class) + rules | new data deltas, theses, rule checks | Per holding/candidate: `none / minor / major` + reason + which thesis item triggered | yes (`create_tool` / `run_python`) |
| **Compliance** | **code, not an LLM** | DataPack, prices, rules | Pass/fail with reasons → back to Trader; orders; D-Plan; validator | — |
| **Concierge** | mid | blackboard read-only, Discord | Answers user questions; forwards agents' data requests (English prompts for Bloomberg's AI agent) | no |

Every agent runs the same loop: system prompt + task → it may call tools any number of times (up to a budget) →
it returns a structured output (pydantic schema). Agents talk to each other through blackboard tools:
- `ask_quant(spec)`: synchronous. It starts a Quant sub-run and returns the result.
- `post_message(to, body)` / `read_messages()`.
- `request_human_data(what, why)`: goes to the Concierge, which notifies the user on Discord.

## 4. Shared infrastructure

### 4.1 Market DB (`data/market.duckdb`, gitignored)
- `bars(symbol, tf, ts, open, high, low, close, volume, source, fetched_at)` with `tf ∈ {60m, 1d, 1w}`. Weekly bars
  are resampled from daily. At least one year of history.
- Coverage:
  - the 150 TW stocks, TAIEX and the OTC index;
  - US: SPX, NDX, SOX, VIX, US10Y, DXY, USD/TWD, TSM, NVDA, AMD, AVGO, MU, SMCI, DELL, MSFT, GOOGL, AMZN, META,
    AAPL (extendable).
- `stock_daily(dataset, symbol, date, field, value, avail_at, source)`, long format, official rows never
  overwritten by vendors (built 10-21, `python -m harness.fetch p0-backfill`; `daily` keeps it current):
  - `inst`: 三大法人買賣超 per stock in shares (TWSE T86 / TPEx, ~45 trading days back);
  - `valuation`: PER / PBR / dividend yield (TWSE BWIBBU / TPEx latest; FinMind 1-year history);
  - `revenue`: monthly revenue, date = month start (MOPS via the TWSE/TPEx open APIs for the latest month with
    YoY/MoM, available at 出表日期; FinMind ~2 years, available at its create_time);
  - `tx_day` / `tx_night`: TAIEX futures near month (TAIFEX daily report; the night session is dated by the
    morning it ends and is available 05:05).
- `etf_holdings(etf, date, code, name, weight, shares)`: full holdings of the organiser's 30 active ETFs from
  MoneyDJ (vendor; daily, no history, `avail_at` = fetch time). Feeds Active Share (Compliance + `active_share`
  tool) and "what other active managers own".
- Still to add: margin (融資融券), financial statements, news.
- Sources (`harness/fetch.py`, `python -m harness.cli data backfill|daily|status`):
  - TWSE/TPEx official daily closes are **authoritative** (the order formula uses them) and are never overwritten.
  - TW daily history: FinMind. US/indices daily: yfinance.
  - TW 60m: **Fugle** when `FUGLE_API_KEY` is set, otherwise yfinance (≈730 days; lacks 7734/7750/7751).
  - Splits/stock dividends: yfinance → `splits` table.
- Look-ahead guard: each bar has `avail_at`; reads return only bars with `avail_at ≤ as_of`. Bars still forming at
  fetch time are never stored.
- Prices are stored raw. `sdk.bars` / `get_bars` back-adjust split and stock-dividend history by default.

### 4.2 Document store (`data/docs.sqlite`, gitignored)
- Research reports (`research/inbox/` → convert → hash → store) and news (RSS + web.archive.org link).
- Reports also get the one-time field extraction from STRATEGY §5a (rating, target price, EPS revisions).
- Tools: `search_docs(query, tickers, since)`, `read_doc(id)`, `report_revisions(ticker)`.
- Licensing: only extracted fields and short snippets go to the LLM API until the terms are confirmed.

### 4.3 Blackboard (`data/harness.sqlite`, gitignored)
- `messages`, `artifacts` (Direction Report, Bull/Bear reports, theses, portfolios; versioned per run),
  `tool_calls` (inputs, outputs, source metadata, hash), `runs`.
- `tool_calls` is the evidence trail. D-Plan `sources` and `observations` are built from it.

### 4.4 Tool registry
- A tool is a Python function plus a JSON schema, a description and tests. Each agent has its own allowlist.
- Core tools are written by us (`harness/tools_core.py`): DB queries, docs search, blackboard, `ask_agent`,
  `create_tool`, `run_python`.
- Agent-built tools (§5) live in `harness/generated/` and are open to every agent.

## 5. Agent-built tools (all agents except the Concierge; Quant is the main owner)

Flow for `ask_quant("20-day relative strength of each segment vs TAIEX")`:
1. Search the registry. If a tool exists, run it and return.
2. If not, write a function `f(frames, params) -> DataFrame`, then write tests. Where possible, the tests compare
   against a reference implementation (pandas-ta / TA-Lib) or hand-checked values.
3. Run it in a **sandbox**: subprocess, timeout, memory cap, numpy/pandas/ta imports only, no network, no file
   writes. The imports are checked statically before execution.
4. If the tests pass, register the tool, `git commit` it as `quant: add <tool>`, and return the result. If they
   fail, retry at most twice, then report the failure to the requester.

Guardrails:
- Generated tools are read-only analytics. They can never touch orders, the D-Plan or compliance.
- The Concierge lists new tools each day for the user to inspect.
- Everything is in git, which the 12-02 code review requires.

## 6. Workflows

### 6.1 Initial build (Day 0)
Run 10-24/25 on data through the 10-23 close. Submit after 10-25 19:30 for trade date 10-26.

1. **Director** reads the theme/philosophy, macro data and the segment rotation tables (it can ask Quant), then
   writes the **Direction Report**. The same agent also writes the ETF strategy document (PDF due 10-21 → 10-26).
2. **Uptrend screen (code, `harness/screen.py`)** builds the analysis list and each stock's indicator snapshot,
   logged as a tool call so agents can cite it.
3. **Bull and Bear** each write a report for every stock on the analysis list (~43 on 10-21), in parallel with the
   mid model, with the snapshot, segment peers and direction summary in their context (`stock_brief`).
4. **Trader** reads the Direction Report and the reports, queries the DB or Quant as needed, and outputs:
   - the portfolio: ticker, sleeve, target weight;
   - a **thesis per holding**:
     - why it is held;
     - *machine-checkable monitors*, e.g. `close < MA50 for 2 days`, `revenue YoY < 10%`, `foreign net sell 5d > X`;
     - *text monitors*, e.g. "CoWoS capacity cut", "customer loss";
     - invalidation conditions.
5. **Compliance (code, `harness/compliance.py`)** checks the targets: contest rules plus the limits declared in the
   strategy document. A violation goes back to the Trader once; then `repair()` clips/drops/scales (logged), and
   anything still wrong (e.g. holdings count) fails the run.
6. **D-Plan (code + Trader, `make_dplan` in `workflows.py`)**:
   - book: our own book (`harness/ledger.py`: the contest's final account + every D-Plan since, filled at that
     day's VWAP) + T-1 raw closes from the DB;
   - decisions: targets vs holdings → BUY/ADD/TRIM/SELL_ALL, skipping rebalances < 0.3% NAV;
   - sources + observations: the **fact book** (`harness/facts.py`), generated from the DB with keys like
     `mkt:^SOX`, `stk:2330`, `seg:pcb_ccl_substrates`;
   - market_view + inferences: the Trader writes them (schema `DPlanNarrative`) citing fact keys only; every decided
     or unchanged ticker must be covered (one retry, else the no-trade plan);
   - ids, orders (official formula), posture, cash range, metadata: code (`dplan_build.py`);
   - `dplan.validate` must return no issues before `out/dplan/D-Plan_<team>_<date>.json` is written; otherwise the
     plan goes to `out/dplan/rejected/` and the no-trade plan is tried. Tests: `tests/test_dplan.py` (TEAM_042 passes,
     TEAM_043's three defects caught).

### 6.2 Daily maintenance
Built: `harness/ops.py` (cron jobs, `python -m harness.ops install-cron`; logs in `data/logs/`).
The window for trade date T opens at 19:30 on the **calendar** day before T (Monday's opens Sunday), so Run A runs
Sun–Thu evenings and Run B Mon–Fri mornings. Schedule (Asia/Taipei): fetch 17:30 and 23:15 (the 23:15 one picks up the
day's margin balances, published ~21:30). Nothing automatic runs Run A before 23:30 (`ops.RUN_A_START`, decided
2026-11-06 so the 融資餘額 signal is current): Run A 23:35, fallbacks 00:30 / 02:00. Since the contest ended
(2026-12-02) there is no DataPack, no submission and no reminder: the book is `harness/ledger.py` and config
`portal.enabled: false` turns the backend jobs off. Run B 07:00
(US close, the full TX night session, the morning news digest; Sentinel + Trader re-check with a higher bar; the
Trader keeping Run A's plan → nothing is written, a failed Run B never replaces it; Run A's file is kept in `out/dplan/versions/`); Director Sun 18:30; bot keepalive every
10 min. One file lock serialises every job. Messages for people are `notice` artifacts the bot posts, tagging the
uploaders when someone has to act. `python -m harness.ops rehearse --as-of …` runs Run A + Run B against a copy of
the blackboard into `out/rehearsal/`.

**News and night session (2026-11-09).** `harness/news.py` stores every Yahoo股市 RSS headline (7 feeds, each only
holds its latest 50 items) every 10 min in the blackboard table `news`. Each daily run starts with the `newsdesk`
agent: it pages through every headline since the last digest (`search_news`), reads the articles that matter
(`read_news`) and writes a `NewsDigest` (PM before Run A, AM in Run B). Code keeps only items whose article ids exist
before the as-of, figures that appear in the article text, and tickers on the 150 list; the digest is logged as a tool
call (citable), stored as artifact `news_digest`, posted to Discord, passed to every agent as context `news`, and its
items become D-Plan observations `news:N` with media sources. The TX night session in progress comes from TAIFEX MIS
(`fetch.tx_night_live`: quote + 1-minute bars → dataset `tx_night_live`, refreshed right before Run A and Run B) and
reaches agents as context `night_session` and the D-Plan as `mkt:TX_NIGHT_LIVE`.

**Every day reasons in full (2026-11-09).** Run A no longer stops when the Sentinel sees nothing major: Bull/Bear
review every holding plus the focus segments' names on the analysis list, the Trader always decides (with the news,
night session, Sentinel report and every Bull/Bear summary), and a no-trade D-Plan carries the Trader's own
market view and inferences (`make_dplan(narrate=…)`).
- **Run A (~20:00, T-1):**
  1. Fetch prices, flows, news and reports, and load the DataPack. Quant updates the DB and indicators.
  2. **Sentinel** classifies changes for each holding and the watchlist:
     - **Rule triggers bypass the LLM and are always major:**
       - passive cap breach;
       - a thesis machine-monitor firing;
       - Active Share < 20%;
       - DataPack `voided` or new incidents;
       - drawdown brake;
       - holdings count near 20/30;
       - a candidate outside the portfolio entering the top ranks.
     - The LLM judges the text monitors against new news/reports.
  3. **Major** → Bull/Bear update reports for the affected tickers only → the Trader decides (doing nothing is
     allowed) → Compliance → D-Plan.
  4. **No major change** → a no-trade D-Plan with updated observations. It is still submitted, because the daily
     submission is mandatory.
- **Run B (~05:30, T):** the US close and the night session arrive. Sentinel re-checks the macro and overnight
  triggers. If something is major, the Trader runs again and the D-Plan is resubmitted (the last submission counts).
- **Director:** re-runs weekly (Friday evening) or when Sentinel flags a regime change. A new Direction Report
  prompts a Trader review.
- **Memory (2026-12-02, `harness/memory.py`):** every Trader change and Director direction is journaled by code;
  5 sessions later code scores it against TAIEX (outcome). Agents add lessons (with evidence) and notes with
  `remember`, read more with `recall`. Each run starts with a 記憶 section (relevant tickers first, dated, no
  look-ahead). Background context is packed to a budget structurally; long tool loops compact old results to stubs
  that keep the call id. See docs/post_contest_ops.md.

## 7. Discord Concierge
Built: `discord_bot/bot.py` (front end) + `harness/concierge.py` + `harness/datapack.py` + `harness/data/ingest.py`.
Runs with `.venv-linux` from the repo root; state in `data/discord_state.json`.
- Questions (`@bot`, DM, `!ask`): one Concierge agent run per question (kind `concierge`), read-only tools
  (`list_runs`, `list_artifacts`/`read_artifact`, `list_human_requests`, tool listings). It refuses requests to
  change holdings or pass on opinions.
- Commands: `!status`, `!summary [run]`, `!requests`, `!dplan [date]`, `!here` (notification
  channel), `!reset`, `!help`.
- Pushes, polled every 60 s to the `!here` channel:
  - new `request_human_data` requests (marked `notified`);
  - a Concierge summary of every finished day0/daily run;
  - new `out/dplan/D-Plan_*.json` files, attached, for manual upload + 送出.
- Inbound (only from `ALLOWED_USER_IDS`; uploads are refused while it is empty):
  - a DataPack JSON is no longer used (contest over): the bot says so and ignores it;
  - `!provide <id> [public]` + files/text answers a data request: stored in the doc store, the request is marked
    `fulfilled`, and the requesting agent gets a message with the doc ids;
  - `!upload [public] [tickers]` + files adds reports/data to the doc store.
  - Uploads are **restricted by default**: agents see metadata and extracted fields but not the text, which never
    goes to the LLM API, until `public` is given (CLAUDE.md: reports are copyrighted).
- User text is answered by the Concierge only and **never forwarded** to decision agents.

## 8. Risks of this design and controls

| Risk | Control |
|---|---|
| Free-form LLM decisions → churn and cost drag | Sentinel gating (most days are no-trade); Compliance enforces the no-trade band ±1.5 pp and the daily turnover cap ~15% NAV; the Trader must say which thesis item changed |
| Hallucinated numbers | Numbers only from tool results; the assembler pulls values from the tool log; the validator checks references |
| Bugs in generated tools | Test gate, reference cross-check, sandbox; tools are read-only |
| Run doesn't finish before 08:55 | Per-agent timeouts and tool-call budgets; Run A always leaves a submitted fallback |
| Human-intervention rule | Concierge isolation; uploads are data only and logged |
| Theme drift | Compliance checks that the AI sleeves are ≥ 60% and the names are in the universe |
| Day-0 cost | Uptrend screen limits Bull/Bear to the analysis list (~61 stocks); `stock_brief` context + 6-call budget (measured 24–79k input tokens per report, vs 187–275k before); run ahead of time on 10-24 |

## 9. Build order (first submission 10-25 19:30)

| Date | Deliverable |
|---|---|
| 10-20/21 | Agent runtime (Qwen function-calling loop, budgets, logging), blackboard, tool registry. DB + fetchers (TWSE/TPEx daily, 1y daily backfill, yfinance 60m test, US list). Director → **ETF strategy doc** (window opens 10-21) |
| 10-22 | Quant with the fixed indicator pack + `ask_quant` (self-development behind a flag). Bull/Bear. Trader + thesis schema |
| 10-23 | Compliance, order calc, D-Plan assembler, validator (passes TEAM_042, catches TEAM_043), no-trade fallback |
| 10-24 | Full Day-0 dry run on 10-23 data. (Concierge on Discord: done 10-21) |
| 10-25 | Final Day-0 run → submit after 19:30 |
| 10-26 | **Sentinel v1 (rule triggers + no-trade path) must work for the 10-27 submission** |
| Week 1 | Quant self-development on; Run B; Director weekly; Sentinel text monitors |

## 10. Open decisions
- ~~Deterministic factor ranking~~ → keep, as a Quant tool + shadow portfolio.
- ~~Bull/Bear coverage on Day 0~~ → the **analysis list** from the uptrend screen (`harness/screen.py`, config
  `screen:`, 0 tokens). Uptrend = MA5 > MA20 > MA50 (changed 10-21 from close > MA50, MA20 > MA50, MA50 rising), 20d turnover ≥ 3億. List =
  uptrend AI + uptrend defensive + core exemptions (2330, 2454, 2317, 2382, 3711; 2308 removed 10-21) + holdings; off_theme never.
  New buys must come from the list (checked in `workflows.py`, to move into Compliance). 10-20: 61 stocks.
- ~~Fugle~~ → TW 60m from Fugle (2 years, regular session); yfinance fallback.
- ~~Runtime~~ → our own harness (`harness/`); every agent except the Concierge can build tools.
