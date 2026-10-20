"""Structured outputs agents submit via `finish`. `evidence` = tool call ids (#N) that back the claims."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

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


class DirectionReport(BaseModel):
    regime: Literal["risk_on", "neutral", "risk_off"]
    stance: Literal["aggressive", "neutral", "defensive"]
    macro_summary: str
    rotation_summary: str = Field(description="Which AI-supply-chain segments lead/lag and why")
    core: SleevePlan
    satellite: SleevePlan
    defensive: DefensivePlan
    cash_range: Range
    change_triggers: list[str] = Field(description="Observable conditions that would change this direction")
    evidence: Evidence

    @model_validator(mode="after")
    def _ranges(self):
        for name, r in (("core", self.core.weight_range), ("satellite", self.satellite.weight_range),
                        ("defensive", self.defensive.weight_range), ("cash_range", self.cash_range)):
            _check_range(r, name)
        if self.core.weight_range[0] + self.satellite.weight_range[0] < 0.6:
            raise ValueError("core + satellite minimums must be ≥ 0.60 (theme consistency floor)")
        return self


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


# --- generic (Quant, Concierge, ad-hoc requests) ---------------------------------------------------------
class Answer(BaseModel):
    answer: str = Field(description="The answer in prose")
    data: Any = Field(None, description="Structured data, if any")
    tools_used: list[str] = Field(default_factory=list)
    evidence: Evidence = Field(default_factory=list)


SCHEMAS: dict[str, type[BaseModel]] = {
    "DirectionReport": DirectionReport, "StockView": StockView, "Portfolio": Portfolio,
    "TradeDecision": TradeDecision, "SentinelReport": SentinelReport, "Answer": Answer,
}
