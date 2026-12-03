"""Structured outputs agents submit via `finish`. `evidence` = tool call ids (#N) that back the claims."""
from __future__ import annotations

from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from .config import path, settings

Evidence = list[int]
Range = tuple[float, float]


def _check_range(r: Range, name: str):
    if not (0 <= r[0] <= r[1] <= 1):
        raise ValueError(f"{name} must be [low, high] with 0 ≤ low ≤ high ≤ 1, got {r}")


# --- Director --------------------------------------------------------------------------------------------
class SleevePlan(BaseModel):
    direction: str = Field(description="What this sleeve should own and why, in a few sentences")
    segments: list[str] = Field(description="Segment keys from the taxonomy to emphasise")
    focus_names: list[str] = Field(default_factory=list, description="Optional example tickers")
    weight_range: Range


class DefensivePlan(BaseModel):
    needed: bool
    weight_range: Range
    assets: list[str] = Field(default_factory=list, description="Segments or tickers, e.g. ballast_financials")
    reason: str


class DataGap(BaseModel):
    what: str = Field(description="ENGLISH prompt for Bloomberg's built-in AI agent, pasted verbatim: Bloomberg "
                                  "tickers (e.g. '2330 TT Equity'), exact fields or facts, periods, table layout")
    why: str = Field(description="Which judgement it would change")
    tickers: list[str] = Field(default_factory=list)


DATA_GAPS = Field(default_factory=list, description=(
    "Missing data that would change your conclusion and that no tool provides (e.g. a broker's EPS estimate, an "
    "earnings-call summary). Industry price quotes (TrendForce etc.) are not obtainable: never list them. Each entry becomes a prompt the team pastes into Bloomberg's AI agent; the answer "
    "shows up in later runs. Empty when nothing important is missing. At most 2, the most important."))


class FocusBet(BaseModel):
    mode: Literal["offense", "defense"] = Field(description="offense: one AI group; defense: the group moving against tech")
    segments: list[str] = Field(min_length=1, max_length=2, description="The 1–2 segments carrying the bet")
    weight_range: Range
    thesis: str = Field(description="Why this group now, with evidence")
    exit_triggers: list[str] = Field(min_length=1, description="Observable conditions that end this bet")

    @model_validator(mode="after")
    def _segments(self):
        cfg = settings()["screen"]
        known = yaml.safe_load(path("segments").read_text())
        ok = (cfg["defensive_segments"] if self.mode == "defense" else
              [s for s in known if s not in cfg["ai_segments_exclude"]])
        if bad := [s for s in self.segments if s not in ok]:
            raise ValueError(f"{self.mode} focus must use segments from {ok}; got {bad}")
        _check_range(self.weight_range, "focus.weight_range")
        if self.weight_range[0] < 0.60:
            raise ValueError("focus.weight_range minimum must be ≥ 0.60: the bet is the portfolio")
        return self


class DirectionReport(BaseModel):
    regime: Literal["risk_on", "neutral", "risk_off"]
    stance: Literal["aggressive", "neutral", "defensive"]
    focus: FocusBet
    macro_summary: str
    rotation_summary: str = Field(description="Which AI-supply-chain segments lead/lag and why")
    core: SleevePlan
    satellite: SleevePlan
    defensive: DefensivePlan
    cash_range: Range
    change_triggers: list[str] = Field(description="Observable conditions that would change this direction")
    evidence: Evidence
    data_gaps: list[DataGap] = DATA_GAPS

    @model_validator(mode="after")
    def _ranges(self):
        for name, r in (("core", self.core.weight_range), ("satellite", self.satellite.weight_range),
                        ("defensive", self.defensive.weight_range), ("cash_range", self.cash_range)):
            _check_range(r, name)
        from .compliance import CASH_BAND
        if not (CASH_BAND[0] <= self.cash_range[0] and self.cash_range[1] <= CASH_BAND[1]):
            raise ValueError(f"cash_range must lie within {list(CASH_BAND)} (the fund's normal cash band), "
                             f"got {self.cash_range}")
        return self


# --- ETF strategy document (organiser format v1: name ≤20 字, theme ≤50 字, philosophy 100–300 字) ------------
def doc_len(text: str) -> int:
    """Characters as the organiser counts 字: everything except whitespace."""
    return len("".join(text.split()))


class SelectionFactor(BaseModel):
    category: Literal["動能/技術面", "基本面", "估值", "籌碼", "事件/資訊", "產業輪動", "風險控管"]
    factors: str = Field(description="具體因子，例如「20/60 日報酬、均線趨勢、成交值」")
    how_used: str = Field(description="此因子在選股或權重決策中怎麼用（一兩句，必須是系統真的會做的事）")


class StrategyDoc(BaseModel):
    name: str = Field(description="ETF 名稱：以「主動」開頭，20 字內，只能用中文或英文字母")
    theme: str = Field(description="ETF 投資主題：一句話，50 字內（含標點）")
    philosophy: str = Field(description="ETF 投資理念：100–300 字（含標點），說明為何選此主題、投資邏輯與目標")
    selection_factors: list[SelectionFactor] = Field(min_length=3, max_length=7,
                                                     description="附錄：主要選股因子（主辦單位會比對交易與因子的關聯）")
    portfolio_rules: list[str] = Field(min_length=3, max_length=8,
                                       description="附錄：投資組合建構與風控紀律（具體數字，與實際規則一致）")
    evidence: Evidence = Field(default_factory=list)

    @model_validator(mode="after")
    def _format(self):
        from .llm import to_traditional   # the organiser sees the converted text, so check that
        import re
        name, theme, phil = (to_traditional(x).strip() for x in (self.name, self.theme, self.philosophy))
        errs = []
        if not name.startswith("主動"):
            errs.append("name must start with 主動")
        if doc_len(name) > 20:
            errs.append(f"name is {doc_len(name)} 字 (max 20)")
        if not re.fullmatch(r"[\u4e00-\u9fffA-Za-z ]+", name):
            errs.append("name may contain only Chinese characters and English letters (no digits or symbols)")
        if doc_len(theme) > 50:
            errs.append(f"theme is {doc_len(theme)} 字 (max 50, counting punctuation)")
        if not 100 <= doc_len(phil) <= 300:
            errs.append(f"philosophy is {doc_len(phil)} 字 (must be 100–300, counting punctuation)")
        if errs:
            raise ValueError("; ".join(errs))
        return self


# --- D-Plan narrative (the Trader explains decisions; code builds the rest of the D-Plan) -------------------
class NarrativeMarketView(BaseModel):
    basis_keys: list[str] = Field(min_length=1, max_length=10, description="Market-level fact keys (mkt:*, seg:*)")
    logic: str = Field(min_length=20, max_length=1000, description="From the facts to regime and stance")
    regime: Literal["risk_on", "neutral", "risk_off"]
    stance: Literal["aggressive", "neutral", "defensive"]
    counter_evidence: str | None = Field(None, max_length=500, description="Signals against this view, or null")


class NarrativeInference(BaseModel):
    tickers: list[str] = Field(min_length=1, description="Tickers this inference explains (one or a few related)")
    premise_keys: list[str] = Field(min_length=1, max_length=10, description="Fact keys from the fact book")
    logic: str = Field(min_length=20, max_length=1000, description="Facts + our declared strategy rules → conclusion")
    conclusion: str = Field(max_length=300)
    counter_evidence: str | None = Field(None, max_length=500)


class DPlanNarrative(BaseModel):
    market_view: NarrativeMarketView
    inferences: list[NarrativeInference] = Field(min_length=1, max_length=60)


# --- Bull / Bear -----------------------------------------------------------------------------------------
class Argument(BaseModel):
    point: str
    evidence: Evidence


class StockView(BaseModel):
    ticker: str
    side: Literal["bull", "bear"]
    conviction: int = Field(ge=1, le=5, description="How strongly the evidence supports your side")
    summary: str = Field(description="≤120 字 summary addressed to the Trader")
    arguments: list[Argument] = Field(min_length=1)
    strongest_counterpoint: str = Field(description="The best argument against your own side")
    what_would_change_my_mind: str
    data_gaps: list[DataGap] = DATA_GAPS


# --- Trader ----------------------------------------------------------------------------------------------
class Monitor(BaseModel):
    description: str
    kind: Literal["rule", "text"] = Field(description="rule = checkable with a tool; text = needs reading news/reports")
    tool: str | None = Field(None, description="For rule monitors: tool that evaluates it")
    params: dict[str, Any] = Field(default_factory=dict)
    trigger_when: str | None = Field(None, description="For rule monitors: condition on the tool output")
    severity: Literal["watch", "review", "exit"] = "review"


class Thesis(BaseModel):
    why_hold: str
    accepted_bull_points: list[str] = Field(default_factory=list)
    bear_points_considered: list[str] = Field(default_factory=list)
    monitors: list[Monitor] = Field(min_length=1)
    invalidation: list[str] = Field(min_length=1, description="Conditions that end the thesis")
    evidence: Evidence


class Holding(BaseModel):
    ticker: str
    sleeve: Literal["core", "satellite", "defensive"]
    target_weight: float = Field(gt=0, le=0.25)
    thesis: Thesis


class Portfolio(BaseModel):
    holdings: list[Holding] = Field(min_length=20, max_length=30)
    cash_target: float = Field(ge=0, le=0.25)
    rationale: str
    notable_rejections: list[dict] = Field(default_factory=list, description="[{ticker, reason}]")
    data_gaps: list[DataGap] = DATA_GAPS

    @model_validator(mode="after")
    def _sum(self):
        total = sum(h.target_weight for h in self.holdings) + self.cash_target
        if abs(total - 1) > 0.02:
            raise ValueError(f"holdings weights + cash_target must be ≈ 1.0, got {total:.4f}")
        if len({h.ticker for h in self.holdings}) != len(self.holdings):
            raise ValueError("duplicate tickers in holdings")
        return self


class TradeDecision(BaseModel):
    """Daily maintenance output: only the changes (an empty list = no trade)."""
    changes: list[dict] = Field(default_factory=list,
                                description="[{ticker, action: BUY|ADD|TRIM|SELL_ALL, target_weight, reason, evidence}]")
    thesis_updates: list[dict] = Field(default_factory=list, description="[{ticker, thesis}] new/updated theses")
    rationale: str
    evidence: Evidence = Field(default_factory=list)
    data_gaps: list[DataGap] = DATA_GAPS


# --- Sentinel --------------------------------------------------------------------------------------------
class ChangeItem(BaseModel):
    scope: str = Field(description="Ticker, or 'market'")
    level: Literal["none", "minor", "major"]
    reason: str
    triggered_monitors: list[str] = Field(default_factory=list)
    evidence: Evidence = Field(default_factory=list)


class SentinelReport(BaseModel):
    items: list[ChangeItem]
    summary: str
    data_gaps: list[DataGap] = DATA_GAPS


# --- Newsdesk --------------------------------------------------------------------------------------------
class NewsItem(BaseModel):
    news_ids: list[int] = Field(min_length=1, max_length=5,
                                description="ids of the articles (from search_news) this item is based on")
    headline: str = Field(description="≤40 字, your own words")
    summary: str = Field(description="≤150 字: what happened, with the key numbers as the articles state them")
    why_it_matters: str = Field(description="How it bears on our holdings, the focus segments or the market")
    scope: Literal["market", "segment", "stock"]
    tickers: list[str] = Field(default_factory=list, description="Universe codes affected (from the 150 list)")
    segments: list[str] = Field(default_factory=list, description="Segment keys affected")
    direction: Literal["positive", "negative", "mixed", "unclear"] = Field(
        description="For the affected names / the market")
    importance: int = Field(ge=1, le=5, description="5 = can move the market or a holding tomorrow")
    figures: dict[str, float] = Field(default_factory=dict, description=(
        "Up to 4 numbers quoted in the articles, as written there, e.g. {'外資賣超_億元': 900.56}. Code checks each "
        "against the article text and drops numbers that do not appear."))
    evidence: Evidence = Field(default_factory=list, description="search_news / read_news call ids")


class NewsDigest(BaseModel):
    market_takeaway: str = Field(description="≤200 字: what the news flow since the last digest means for tomorrow")
    items: list[NewsItem] = Field(max_length=20, description="Most important first")
    watch_next: list[str] = Field(default_factory=list, description="Pending events or rumours to keep watching")
    data_gaps: list[DataGap] = DATA_GAPS


# --- generic (Quant, Concierge, ad-hoc requests) ---------------------------------------------------------
class Answer(BaseModel):
    answer: str = Field(description="The answer in prose")
    data: Any = Field(None, description="Structured data, if any")
    tools_used: list[str] = Field(default_factory=list)
    evidence: Evidence = Field(default_factory=list)


SCHEMAS: dict[str, type[BaseModel]] = {
    "DirectionReport": DirectionReport, "StrategyDoc": StrategyDoc, "StockView": StockView, "Portfolio": Portfolio,
    "TradeDecision": TradeDecision, "SentinelReport": SentinelReport, "Answer": Answer,
    "DPlanNarrative": DPlanNarrative, "NewsDigest": NewsDigest,
}
