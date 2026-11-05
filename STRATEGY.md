# Strategy & Agent Design — 主動AI供應鏈動能輪動 (draft)

Companion to `PLAN.md`. Covers four things: (1) whether a multi-agent system is worth building, (2) prior work,
(3) the agent design, (4) the ETF theme and how to keep a trend/momentum AI portfolio from blowing up.

---

## 1. Is a multi-agent system worth it?

**Yes, but for specific reasons, and only if it is anchored.**

What multi-agent *does* buy us:
- **Better D-Plans.** Separate analysts produce separate, well-sourced observations and inferences. That is exactly
  the S → O → I chain the organiser audits.
- **Error catching.** A critic or risk role that attacks proposed trades catches bad ideas such as chasing a gap-up or
  doubling a sector bet.
- **The pitch.** Round-2 judges score "AI Agent design and feasibility" and "risk control". A clear role architecture
  is far easier to present than one big prompt.

What the evidence says it does *not* reliably buy:
- **Returns.** Published LLM-trading results mostly come from short, cherry-picked backtests. Broader, longer
  evaluations (e.g. FINSABER 2025, StockBench 2025) find that most LLM strategies' edge shrinks or disappears
  versus buy-and-hold or simple factor baselines, and that LLM agents tend to be too timid in bull markets and too
  aggressive in bear markets.
- **Consistency.** More free-text agents means more randomness. A PM that builds the portfolio from scratch every day
  will churn, and turnover costs ~0.59% per round trip (0.1425% × 2 + 0.3% tax).

**Design conclusion:** let a deterministic quant model produce a *baseline portfolio*. LLM agents may only *edit* that
baseline, within bounded deltas, and must cite reasons. Hard rules sit in code and no agent can override them.
Run the pure baseline in shadow every day so we can measure whether the agents add value. That comparison is also
honest, strong pitch material.

## 2. Prior work worth borrowing from

| Work | What it is | What we take |
|---|---|---|
| **TradingAgents** (Tauric Research, 2024) | Analysts (fundamental/sentiment/news/technical) → bull vs bear researchers → trader → risk team → manager; single ticker | Role split; bull/bear debate; risk-team veto |
| **FinCon** (NeurIPS 2024) | Manager–analyst hierarchy, multi-asset portfolio, "verbal reinforcement" from past episodes | Manager-edits-analysts pattern; daily reflection memory |
| **FinMem** (2023) | Single agent with layered memory (short/mid/long) and a risk-character profile | Memory of recent decisions/outcomes fed back each day |
| **AlphaAgents** (BlackRock, 2025) | Fundamental, sentiment and valuation agents debate *stock selection* to build an equity portfolio | Closest to our task: agents pick and debate the *candidate list*, not timing |
| **MarketSenseAI** (2024–25) | LLM stock selection over the S&P 100 with news, fundamentals and macro; monthly rebalance | Per-stock signal summaries fed into a selector |
| **virattt/ai-hedge-fund** (GitHub) | Investor-persona agents → risk manager (position limits) → portfolio manager | Simple, readable orchestration; risk manager sets hard caps before the PM |

None of these can be dropped in. They are single-ticker, US-data, or research code. **We build our own, small,
contest-shaped system and borrow patterns.** If we reuse open-source code, keep its license and note it in the repo.
We will submit our code if we place top 12.

## 3. Agent system design

> **Superseded by `HARNESS.md`.** The sections below on theme, portfolio construction and risk still apply as agent guidance and Compliance limits.


```
                       ┌──────────── deterministic data & signal layer ────────────┐
  DataPack + APIs ───► │ prices/flows/revenue/overnight/news → features + observations │
                       └──────────────────────────────┬────────────────────────────┘
                                                      ▼
   ┌─────────────── Analyst layer (parallel; each returns strict JSON citing obs IDs) ───────────────┐
   │ A1 Macro/Overnight   A2 Sector-Rotation   A3 Supply-Chain   A4 Fundamentals   A5 News/Sentiment │
   │ (regime vote)        (segment ranking)    (catalyst→segment) (revenue/EPS)    (per-stock score) │
   └──────────────────────────────────────────────┬──────────────────────────────────────────────────┘
                                                  ▼
          Q  Quant baseline (code): eligible set → scores → baseline target weights
                                                  ▼
          PM Portfolio Manager (LLM): reads baseline + analyst reports + memory
             → proposes edits (bounded) + market_view
                                                  ▼
          C  Challenge round (LLM, only on the proposed trades, ≤10 names):
             Bear critic argues against each BUY/ADD; Bull critic against each TRIM/SELL
                                                  ▼
          PM final decision (one revision pass)
                                                  ▼
          R  Risk Officer = hard rules (code) + LLM note. May only REDUCE risk.
                                                  ▼
          Compliance/Assembler/Validator (code) → D-Plan
                                                  ▼
          Reflection (next evening): compare yesterday's calls to outcomes → memory notes
```

### Roles

| Role | Type | Input | Output | Notes |
|---|---|---|---|---|
| A1 Macro/Overnight | code + LLM summary | TAIEX, futures night session, SOX/NDX, TSM ADR, USD/TWD, foreign flows, breadth | `regime_vote` (risk_on/neutral/risk_off) + reasons | Numeric regime score from code; LLM explains it and flags event risk |
| A2 Sector Rotation | code + LLM | segment momentum, segment flows, segment breadth | ranked segments + over/underweight suggestions | Core of the "industry rotation" leg |
| A3 Supply Chain | LLM + knowledge map | `supply_chain.yaml`, news, US big-tech/NVDA events | catalysts → affected segments (+/−), with direction and horizon | Core of the "AI supply-chain understanding" leg |
| A4 Fundamentals | code + LLM | monthly revenue YoY/MoM, Q3 EPS, margins, valuation | per-stock fundamental flags (accelerating / decelerating / surprise) | Matters most around Nov 10 (revenue) and Nov 14 (Q3) |
| A5 News/Sentiment | LLM (batched) | headlines per stock, last 24–48h | score −2…+2 per stock + one-line reason | Only for holdings + top candidates, to control tokens |
| A6 Research Digest | LLM extraction (once per report, cached) + code scoring | broker/bank/投信 stock and macro reports | per-stock revision score; macro/supply-chain views routed to A1/A3 | Section 5a |
| Q Quant baseline | code | features | baseline weights | Section 5 |
| PM | LLM (best model) | everything above + memory | edits + market_view + inference texts | Bounded edits only |
| Bear/Bull critics | LLM (cheaper model OK) | proposed trades + evidence | objections | One round. Debate on deltas, not on all 150 stocks |
| Risk Officer | code + LLM note | final proposal | clamps + note | Hard rules in section 6 |

**PM edit bounds** (enforced in code):
- Per name: ±3 percentage points versus the baseline.
- At most 4 names swapped in or out per day.
- May not add a name that fails the trend filter.
- May shift regime one notch from A1's code-based vote, never two.

**Why this shape:**
- Anchoring to the baseline caps LLM randomness and turnover.
- Debating only the deltas keeps token use down. Roughly 8–12 LLM calls per run, which is fine for Qwen via API.
- Each analyst's JSON maps one-to-one onto D-Plan observations and inferences.

**Orchestration:** plain Python, `asyncio` for the parallel analysts, `pydantic` models for every agent output.
LangGraph is optional and not needed. Fewer dependencies make it easier to audit and to re-run in a spot check.

**Memory/reflection:** a `journal/` of daily decisions plus next-day outcomes. Each evening a reflection call writes
≤10 lines of "lessons", and the PM sees the last 5 days. Memory is data, not code. Prompt templates are code:
changing one means bumping `code_version`.

**Build order:** MVP = Q + PM + Risk (day 1). Then A1 and A2 (week 1), A4 + A6 (before Nov 10), A3 and A5 (week 2),
critics (week 2–3). Every addition goes behind a flag and is compared against the shadow baseline.

## 4. Choosing the ETF theme

Criteria, in order:
1. **Fits the 150-stock universe.** It is dominated by semis, AI hardware and financials, so a tech theme has the
   most candidates.
2. **Has a structural tailwind over Oct–Nov 2026.** For the AI supply chain this is hyperscaler capex and AI-server
   ramps.
3. **Can be driven by data we can fetch daily**, so the agent has real signals every day rather than narrative only.
4. **Broad enough to rotate inside without "drifting from the theme".** The organiser can warn or disqualify teams
   whose trades persistently diverge from the declared theme. A narrow theme like "pure IC design" would trap us.
   *Whatever we want to be able to do — rotate segments, hold financials in risk-off, raise cash — must be written
   into the philosophy up front.*
5. **Distinct from the 30 active ETFs.** Active Share must stay ≥ 15% versus each one's top-15. Many of them are
   also tech-heavy, so we must not end up as a near-copy of their core.
6. **Tells a good story** for the Dec 19 pitch.

**Assessment of your idea (trend following + momentum + AI supply-chain + industry rotation): a good fit.** Taiwan
tech is strongly trend-driven, industry momentum is one of the most robust documented effects (Moskowitz &
Grinblatt 1999), and the universe supports it. The ranking is by final NAV, and 6 of roughly hundreds of teams per
group qualify, so a "safe" theme such as high dividend / low vol almost certainly does not reach the top. We need
equity-like risk; the job is to avoid *unrewarded* risk and disqualification.

Alternatives considered: pure semiconductors (too concentrated, high overlap with existing active ETFs);
high-dividend/low-vol (safe, but cannot win on NAV); generic multi-factor (weak story, weak tailwind).

### Draft declaration (input for the agent — the final doc must be produced by our agent)

- **ETF 名稱 (≤20字，須以「主動」開頭)**: 主動AI供應鏈動能輪動
- **ETF 投資主題 (≤50字)**: 以趨勢與動能訊號，在台灣AI供應鏈各次產業間動態輪動，並以紀律化風控控制回檔
- **ETF 投資理念 (100–300字)**:
  台灣是全球AI硬體供應鏈的核心，從晶圓代工、先進封裝、IC設計，到伺服器、散熱電源、PCB材料與高速傳輸，皆受惠於雲端與AI資本支出的長期成長。然而各環節景氣與資金輪動快速，單押單一族群風險偏高。本ETF由AI Agent每日整合價量趨勢、法人籌碼、月營收、機構研究報告與國際產業訊息，辨識動能最強的次產業與個股並動態調整權重；同時以趨勢濾網、波動度加權、次產業集中度上限，並於市場轉弱時提高現金與金融電信等防禦部位，追求優於大盤之報酬並控制回檔幅度。

(Check the character counts in code before submitting. The philosophy is 226 characters.)

## 5. Portfolio construction: core / satellite / ballast

> **Superseded 2026-11-01:** concentrated bets replaced the sleeve targets and the 30% segment cap below. See the
> `focus` rules in `harness/compliance.py` and `harness/prompts/director.md`.

| Sleeve | Target | Contents | Turnover |
|---|---|---|---|
| **Core** | ~35–45% | 2330 (15–22%) + 3–5 liquid AI leaders with intact trend (e.g. 2454, 2317, 2308, 2382, 3711) | Low; rebalance only on band breach |
| **Satellite (rotation)** | ~35–50% | 12–18 names from the top-ranked AI segments, cross-sectional momentum, inverse-vol weighted | Medium; rank buffer |
| **Ballast** | ~3–20% | Financials / telecom (2881, 2882, 2891, 2886, 2412, 3045, 4904…) | Scales with regime |
| **Cash** | 3–20% | — | Scales with regime; never plan above 20% or below 2% |

The AI sleeves (core + satellite) are kept **≥ 60%** at all times. This is the theme-consistency floor.

### Signals → baseline (Q)
1. **Eligible set:** universe ∩ (AI segments ∪ ballast list); 20-day average traded value ≥ NT$300M.
2. **Trend filter (to buy):** close > MA50 and MA20 > MA50. Ballast names are exempt.
3. **Stock momentum score:** z-blend of 0.3·R20 + 0.5·R60(skip last 5d) + 0.2·R120(skip 5d), divided by 60-day
   volatility (risk-adjusted). The skip avoids the 1-week reversal effect.
4. **Segment score:** median member momentum + 10-day institutional net buy / segment market cap + % of members above
   MA50. Overweight the top 3–4 segments; underweight the bottom ones.
5. **Final stock score** = 0.55 stock momentum + 0.25 segment score + 0.20 fundamentals, where
   fundamentals = 0.5 A4 flag + 0.5 A6 revision score (section 5a). PM/A5 edits are added later within bounds.
   Start A6 at half that weight and raise it only if the shadow comparison supports it.
6. **Weights:** inverse 60-day vol within each sleeve → apply caps → normalise to (1 − target cash).
7. **Rank buffer (hysteresis):** buy only if rank ≤ 15 in the eligible set; sell only if rank > 35 **or** the trend
   breaks (exit rule below). This is the single biggest turnover reducer.

## 5a. Institutional research reports (A6)

We have access to stock and macro reports from brokers, banks and fund houses. They fit the D-Plan as
`authority: "fininst"` sources.

**What carries signal, and what doesn't**
- **Changes beat levels.** Rating upgrades/downgrades, target-price revisions and EPS-estimate revisions have a
  documented post-revision drift (prices keep moving in the revision's direction for weeks). The absolute level of
  ratings does not: sell-side is structurally optimistic, and "implied upside to target" is a weak signal.
- **Breadth of agreement.** Several firms revising the same way within ~2 weeks is stronger than one loud call.
- **Macro and industry reports** are most useful as *context*: AI capex outlook, CoWoS/HBM capacity, server
  shipments, Fed/FX views. They feed A1 (regime narrative) and A3 (which segments a catalyst hits), not raw scores.
- They also give the strongest written justification in the D-Plan and the pitch ("three brokers raised 2027 EPS
  for the CCL segment this week").

**Pipeline**
1. **Ingest:** drop PDFs into `research/inbox/` → convert with pymupdf4llm → hash (sha256) → move to
   `research/store/` (evidence).
2. **Extract once, cache forever:** one LLM call per report, written to a SQLite table using a strict schema:
   `firm, report_date, type(stock|industry|macro), tickers[], rating, prev_rating, target_price, prev_target_price,
   eps_fy1, prev_eps_fy1, eps_fy2, prev_eps_fy2, segments[], thesis(≤2 sentences), catalysts[], risks[]`.
   Numbers are copied, never computed by the LLM. Code then checks them against the report text, e.g. that the
   target price string appears in the PDF.
3. **Score (code), per stock, over the last 30 days with an exponential decay (half-life ~10 trading days):**
   - rating change: +1 upgrade / −1 downgrade
   - target-price revision %, clipped to ±30%
   - EPS FY1/FY2 revision %, clipped to ±30% (weighted highest: earnings revisions are the most robust part)
   - cross-sectional z-score; stocks with no recent coverage get 0, not a penalty
4. **Route:**
   - The stock revision score goes into the quant score (5 above).
   - Macro/industry views become A1/A3 observations.
   - The top 3 report facts for each traded stock become D-Plan observations.

**D-Plan sourcing**
- `url` must be a valid URI. Use the report's original link if it has one. Otherwise use a stable internal
  reference to the stored copy, plus `name` = firm + title + date.
- `content_as_of` = the report's publication time.
- Observations quote only the facts: rating, target price, EPS change. Keep the stored PDF and hash for spot checks.

**Cautions**
- **Licensing/confidentiality:** reports are usually copyrighted and often restricted to clients. Before we
  (a) send the full text to a third-party LLM API, or (b) quote it in a D-Plan that the organisers read, check the
  terms of your access. Safer default: send only the extracted fields plus short snippets, and have the D-Plan
  state numbers rather than copy text.
- **Staleness:** never treat a report older than ~30 days as new information; the decay handles this.
- **Herding/conflicts:** cap A6's contribution (it is only part of the 0.20 fundamentals weight). A6 cannot by
  itself bring in a stock that fails the trend filter.

## 6. Risk control: the "safer" part

Risks specific to a trend/momentum AI portfolio, and the control for each:

| Risk | Control (code-enforced unless noted) |
|---|---|
| **Momentum crash** (sharp market rebound or reversal crushes winners) | Regime filter shrinks satellite and grows ballast/cash; risk-adjusted momentum (penalises the most volatile winners); no single name > 8% |
| **Hidden concentration** (all "AI" names fall together) | Per-segment cap 30% (2330 counted on its own); hold ≥ 4 AI segments; portfolio beta target |
| **Single-stock blowup** | Name cap 8% (2330 22%) — buffers below the 10%/25% hard rules; exit if close < MA50 for 2 days or −15% from 20-day high |
| **Drawdown spiral** | Portfolio NAV drawdown brake: −7% from peak → stance defensive for ≥ 3 days (cash 12–20%, satellite halved); −12% → maximum defensive |
| **Event gaps** | Event calendar (A3): US big-tech earnings late Oct, FOMC, US midterms Nov 3, TW revenue ~Nov 10, TW Q3 deadline Nov 14, NVDA earnings ~Nov 19 (verify dates). No new satellite buys in a name the day before its own earnings; cap the day's net add to 5% NAV before a binary macro event |
| **Turnover drag** | Rank buffer; no-trade band ±1.5 pp; daily one-way turnover cap ~15% NAV (exempt on risk-off days) |
| **LLM error/randomness** | Baseline anchoring; bounded edits; temperature 0; the Risk Officer can only reduce risk |
| **Compliance warnings (3 = DQ)** | Validator; holdings target 23–27 (buffer from 20/30); cash plan 3–20% (buffer from 0/25%); passive breach → trim on the next day, not on day 5; no-trade fallback D-Plan |
| **Active Share < 15%** | Daily check against each active ETF's top-15; if < 20%, swap out the most-overlapping satellite names |

### Regime → exposure map (A1 code score, PM may shift one notch)

| Regime | Cash | Ballast | Satellite | Portfolio beta target |
|---|---|---|---|---|
| risk_on | 3–6% | 3–8% | 45–50% | 1.05–1.20 |
| neutral | 6–12% | 8–15% | 35–45% | 0.95–1.05 |
| risk_off | 12–20% | 15–25% | 20–30% | 0.75–0.90 |

Regime score inputs:
- TAIEX vs MA60
- SOX vs MA50
- Universe breadth (% above MA50)
- 5-day foreign net flow
- Futures night-session gap
- Realised 20-day vol vs its 1-year median

### Day-1 (Oct 26) special case
We start at 100% cash. Building the whole book at one day's average price concentrates entry risk, but every day out of
the market is a day of tracking error against a rising market. Recommendation: day 1 invests to ~85–90%; day 2 tops
up to the regime target. Declare `increase` both days.

## 7. Appendix — draft segment taxonomy (verify each mapping before use)

| Segment | Members (from the 150 list) |
|---|---|
| Foundry & wafers | 2330, 2303, 5347, 6770, 6488, 5483, 6182 |
| IC design / ASIC / IP | 2454, 3443, 3661, 5274, 2379, 3034, 6415, 4966, 3529, 3227 |
| Packaging & test | 3711, 2449, 6239, 6147, 3264, 3374, 6510, 6515, 6223, 7769 |
| Semi equipment, materials & facilities | 3131, 6187, 7734, 7751, 3680, 2404, 6139, 5536, 4749, 1785, 4772, 6789, 2360 |
| Memory & storage | 2408, 2344, 2337, 8299, 3260, 5289, 2451 |
| AI servers / ODM / brands | 2317, 2382, 6669, 3231, 2356, 4938, 2324, 2376, 2377, 2357, 8210, 2059, 6584 |
| Thermal, power & electrical | 3017, 3324, 2308, 2301, 3653, 1519, 1504, 1605 |
| PCB / CCL / substrates & materials | 2383, 6274, 3037, 8046, 3189, 2368, 3044, 2313, 4958, 8358, 1815 |
| Networking, optical & connectors | 2345, 3363, 4979, 3081, 3163, 3491, 3665, 3533, 6290, 3105, 4991 |
| Other tech (passives, distribution, optics, display, batteries) | 2327, 3036, 3702, 2347, 2395, 3008, 3481, 2409, 8069, 3718, 6121, 3211, 6548, 7750, 1590, 3293, 7828, 8932 |
| Ballast: financials | 2881, 2882, 2891, 2885, 2887, 2886, 2884, 2880, 2890, 2892, 5880, 2883, 2801, 5876, 5871, 2834, 2812, 6023 |
| Ballast: telecom & staples | 2412, 3045, 4904, 1216, 2912, 5903, 2207 |
| Not used (off-theme) | 1301, 1303, 1326, 6505, 2002, 1101, 1402, 1802, 8415, 2603, 2609, 2615, 2610, 2618, 6446, 6919, 4123 |
