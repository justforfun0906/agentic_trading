# CLAUDE.md — agentic_trading

Entry for **AI CUP 2026 玉山挑戰賽「Agent 基金經理人」**. An AI agent runs a self-declared active ETF on Taiwan
stocks with NT$1B of virtual capital. Prelims run 2026-10-26 → 11-27 (24 trading days); the final pitch is 12-19.

- `HARNESS.md`: **current architecture**: multi-agent harness (Director, Quant, Bull/Bear, Trader, Sentinel,
  Compliance, Concierge), shared DB, workflows, build order. Supersedes PLAN §2–3 and STRATEGY §3.
- `PLAN.md`: build plan, architecture, phases, daily schedule, signal roadmap, infrastructure. **Read first.**
- `STRATEGY.md`: multi-agent design, ETF theme draft, portfolio construction, risk controls, research-report
  signal (A6), segment taxonomy.
- `docs/official/`: organiser originals (rules, D-Plan guide v4.3, schema, DataPack spec, examples, stock lists).
- `docs/md/`: Markdown conversions of the PDFs and the docx. Read these instead of the PDFs to save tokens.

## Hard rules (violations → warning; 3 warnings = disqualified)
- Submit the D-Plan JSON between **T-1 19:30 and T 08:55** (Taipei). Submit on at least 22 of 24 days to be ranked.
  You can submit up to 25 times a day; the last one counts. You must press 送出 in the backend.
- Holdings 20–30 stocks, only from the 150-stock list. Cash 0–25% of `nav_tradable`.
  2330 ≤ 25%, every other stock ≤ 10% (a breach caused by adding → immediate warning; a passive breach must be
  fixed within 5 days).
- Long-only, round lots (1,000 shares), no margin, no day trading. Fills at the **T-day VWAP**. Fees 0.1425% on
  each trade + 0.3% tax on sells.
- Active Share vs each active ETF's top-15 holdings must stay ≥ 15%.
- Decisions must be made by the agent; no human intervention. The ETF strategy PDF must also be produced by the
  agent (due 10-21 → 10-26). Trades must stay consistent with the declared theme.
- Ranking: final NAV on 11-27 (tie → lower MDD). Top 6 per group → code review (12-02) → pitch.

## D-Plan essentials (schema 4.3, `additionalProperties: false`)
- Chain: sources S# → observations O# → market_view → inferences I# → decisions D# / no_trade_decisions → orders
  → agent_metadata. Every reference must resolve.
- IDs start at 1, are consecutive, and have no leading zeros. Every holding from yesterday appears exactly once in
  decisions or no_trade_decisions.
- Orders: `target = floor(w × nav_tradable / prev_close / 1000) × 1000`; order = target − held. Never oversell.
- `posture`: increase → net buy; reduce → net sell; hold → |buy − sell| ≤ 2% NAV.
  The cash after orders (at the previous close) must fall within `target_cash_pct_range`.
- `funding_for` only when the cash gap is real.
- Filename `D-Plan_<team_id>_<trade_date>.json`.

## Design decisions made
- No TradingAgents/FinRL. Our own multi-agent harness (see `HARNESS.md`, code in `harness/`): agents call tools
  freely, ask each other (`ask_agent`) and talk through a blackboard. Every agent except the Concierge can build
  tools (`create_tool`: sandboxed, tested, git-committed, then shared with all); Quant owns data and indicators.
  - Agents decide. Code owns share counts, IDs, the D-Plan, rules and validation.
  - Every number an agent cites must come from a logged tool call.
  - If anything fails, emit a valid no-trade D-Plan.
- Theme (draft): **主動AI供應鏈動能輪動**. Trend + momentum + AI supply chain + industry rotation, using a
  core / satellite / ballast (financials & telecom) / cash structure. The AI sleeves are always ≥ 60%.
- LLM: Qwen via a hosted API (`model_provider: "alibaba"`), pinned version, temperature 0. Convert output to
  Traditional Chinese with OpenCC `s2twp`.
- Infra: this server, with cron jobs from `harness/ops.py` (Run A when the DataPack arrives, fallback 21:15; Run B 05:45).
  A Discord bot (`discord_bot/`, run with `.venv-linux`) fronts the Concierge: questions, DataPack in, data
  requests, D-Plan out. Manual upload + 送出. Uploads are data only and restricted (not sent to the LLM) by default.
- Institutional research reports are available → signal A6 (revision-based). Reports are copyrighted: never commit
  them (`research/` is gitignored), and send only extracted fields to external APIs until the terms are confirmed.

## Open items
- team_id; Qwen endpoint (DashScope / OpenRouter / Vertex); research report format, access and licensing terms.
- Verify the event calendar dates (FOMC, US midterms 11-03, TW revenue ~11-10, Q3 deadline 11-14, NVDA earnings).

## Conventions
- Python ≥ 3.11. On this Linux server use `.venv-linux` (`.venv` is a macOS copy and won't run here):
  `uv venv .venv-linux && uv pip install --python .venv-linux/bin/python -r requirements.txt`.
  `pydantic` for every agent I/O schema.
- Market DB writes only through `harness/marketdb.py` + `harness/fetch.py` (never raw inserts: column order and the
  `avail_at` look-ahead guard matter). Raw prices are stored; `sdk.bars` back-adjusts for splits by default.
- All timestamps ISO-8601 `+08:00`. Prompt templates live in the repo: changing a prompt means a new
  `code_version`.
- Never commit secrets (`.env`), DataPacks, evidence, research reports or outputs.
