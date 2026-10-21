"""Supply-chain knowledge with provenance, so agents don't rely on what the LLM remembers.

1. Filings → profiles: the business section of each company's latest annual report (MOPS, in the doc store as
   kind='filing') is turned into a structured profile by one LLM call. Every relation must quote the filing, and
   code keeps only quotes found verbatim (whitespace-insensitive) and only names that appear in the text.
2. Prices → relations: residual-return correlation peers and next-day sensitivity to US AI names, from the market DB.

Both land on the blackboard (kind supply_chain/<code>, kind relations/latest) and back the `supply_chain` and
`theme_members` tools and the Bull/Bear context.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, ValidationError

from .config import iso, universe
from .data import docs
from .llm import to_traditional

log = logging.getLogger(__name__)

THEMES = ["AI伺服器/資料中心", "AI加速器/GPU供應鏈", "ASIC/IC設計服務", "IC設計", "晶圓代工", "先進封裝/CoWoS", "封測",
          "HBM/記憶體", "半導體設備", "半導體材料/化學品", "PCB/載板", "CCL/銅箔基板", "高速傳輸/連接器/線材",
          "光通訊/CPO/矽光子", "網通/交換器", "散熱/液冷", "電源/電力設備", "被動元件", "測試介面/探針卡", "機殼/滑軌/機構件",
          "消費性電子/手機", "車用電子", "工業/自動化", "低軌衛星", "金融", "電信", "民生消費", "傳產/原物料", "其他"]
US_NAMES = ["NVDA", "AMD", "AVGO", "MU", "TSM", "SMCI", "DELL", "ANET", "VRT", "ORCL", "MSFT", "GOOGL", "AMZN", "META",
            "AAPL", "ARM", "^SOX", "^NDX"]


class Product(BaseModel):
    name: str
    revenue_share_pct: float | None = Field(None, description="營業比重（%），年報有寫才填")
    applications: list[str] = Field(default_factory=list, description="主要用途 / 終端應用")


class Relation(BaseModel):
    party: str = Field(description="對方名稱，照年報原文（若年報以甲客戶、A 公司代稱就照寫）")
    role: Literal["supplier", "customer", "competitor", "partner"]
    what: str = Field(description="往來的產品、原料或領域")
    share_pct: float | None = Field(None, description="占進貨或銷貨比例（%），年報有寫才填")
    quote: str = Field(description="支持這條關係的年報原文，逐字摘錄 10–120 字")


class SupplyChainProfile(BaseModel):
    summary: str = Field(description="≤150 字：公司做什麼、在產業鏈哪一段、主要終端應用")
    position: Literal["上游", "中游", "下游", "多段"]
    products: list[Product] = Field(default_factory=list)
    themes: list[str] = Field(description="從指定題材清單挑選，最多 5 個")
    upstream_inputs: list[str] = Field(default_factory=list, description="主要原料 / 零組件")
    downstream_markets: list[str] = Field(default_factory=list, description="下游產業 / 終端市場")
    relations: list[Relation] = Field(default_factory=list)
    brands_mentioned: list[str] = Field(default_factory=list,
                                        description="年報原文出現的國際品牌或雲端業者（如 NVIDIA、Apple、AWS）")
    customer_concentration: str | None = Field(None, description="客戶集中度說明（年報有寫才填）")
    ai_exposure: Literal["high", "medium", "low", "none"]
    ai_exposure_quote: str | None = Field(None, description="支持 AI 曝險判斷的原文摘錄；none 時可為 null")


PROMPT = """你是產業分析助理。以下是 {code} {name} 最新股東會年報「營運概況」章節的原文。
只根據原文，填寫 submit_profile。規則：
- 不得使用原文以外的知識；原文沒寫的欄位留空（null 或空陣列），不要猜。
- relations 的 quote 必須逐字摘自原文（繁體中文、可省略換行），10–120 字；表格資料就照表格列的文字與數字摘錄。
  找不到原文支持就不要列。brands_mentioned 只列原文真的出現的名稱（照原文寫法）。
- 客戶或供應商若原文以代稱（甲客戶、A 公司）表示，就照寫代稱。
- competitor 只列原文點名的競爭者。
- themes 只能從這個清單挑選（最多 5 個）：{themes}
- ai_exposure：原文明確提到 AI / 伺服器 / 資料中心 / 高速運算為主要成長來源 → high；有提到但非主力 → medium；
  只是零星提及 → low；完全沒有 → none。

年報原文：
<<<
{text}
>>>"""


BRAND_ALIASES = {"nvidia": ["輝達"], "apple": ["蘋果"], "amd": ["超微"], "broadcom": ["博通"], "intel": ["英特爾"],
                 "microsoft": ["微軟"], "google": ["谷歌", "google"], "amazon": ["亞馬遜", "aws"], "aws": ["亞馬遜"],
                 "meta": ["臉書"], "qualcomm": ["高通"], "tesla": ["特斯拉"], "samsung": ["三星"], "tsmc": ["台積"]}


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def supported(quote: str, flat: str) -> bool:
    """The quote appears in the filing: verbatim, or (tables get re-flowed) with a contiguous match covering ≥ 80%
    of it. LLM output may be in Simplified Chinese, so compare the Traditional form too."""
    from difflib import SequenceMatcher
    for q in {_norm(quote), _norm(to_traditional(quote))}:
        if len(q) < 6:
            continue
        if q in flat:
            return True
        m = SequenceMatcher(None, flat, q, autojunk=False).find_longest_match(0, len(flat), 0, len(q))
        if m.size >= max(8, 0.8 * len(q)):
            return True
    return False


def brand_in(brand: str, lower_flat: str) -> bool:
    b = _norm(brand).lower()
    return b in lower_flat or any(a in lower_flat for a in BRAND_ALIASES.get(b, []))


def _short_names() -> dict[str, str]:
    """Universe short names for linking ('貿聯-KY' → '貿聯')."""
    return {u["code"]: re.sub(r"[-－]?KY\*?$|\*$", "", u["name"]) for u in universe()}


def link_party(party: str, names: dict[str, str], self_code: str) -> list[str]:
    """Universe codes whose short name appears in the party name (the quote may list several companies)."""
    return [c for c, n in names.items() if c != self_code and len(n) >= 2 and n in party]


def verify(profile: SupplyChainProfile, text: str, self_code: str) -> dict:
    """Keep only what the filing supports; link named parties to universe codes."""
    flat = _norm(text)
    names = _short_names()
    kept, dropped = [], []
    for r in profile.relations:
        if supported(r.quote, flat):
            d = r.model_dump()
            d["linked_codes"] = link_party(r.party, names, self_code)
            kept.append(d)
        else:
            dropped.append(r.party)
    lower = flat.lower()
    brands = [b for b in profile.brands_mentioned if brand_in(b, lower)]
    themes = [t for t in profile.themes if t in THEMES][:5]
    ai_quote = profile.ai_exposure_quote if profile.ai_exposure_quote and supported(profile.ai_exposure_quote, flat) else None
    out = profile.model_dump()
    out.update({"relations": kept, "brands_mentioned": brands, "themes": themes, "ai_exposure_quote": ai_quote,
                "verification": {"relations_kept": len(kept), "relations_dropped": dropped,
                                 "brands_dropped": [b for b in profile.brands_mentioned if b not in brands],
                                 "ai_quote_verified": ai_quote is not None or profile.ai_exposure == "none"}})
    # filings name universe companies outside relations too (competitor lists, industry maps)
    out["universe_mentions"] = sorted(c for c, n in names.items() if c != self_code and len(n) >= 2 and n in flat)
    return out


async def extract_one(h, doc: dict, tier: str = "mid") -> tuple[dict | None, dict]:
    code = json.loads(doc["tickers"])[0]
    name = {u["code"]: u["name"] for u in universe()}.get(code, "")
    full = docs.read(doc["id"])
    text = full["content"]
    tool = {"type": "function", "function": {"name": "submit_profile", "description": "Submit the profile",
                                             "parameters": SupplyChainProfile.model_json_schema()}}
    from .registry import inline_refs
    tool["function"]["parameters"] = inline_refs(tool["function"]["parameters"])
    messages = [{"role": "user", "content": PROMPT.format(code=code, name=name, themes="、".join(THEMES), text=text)}]
    usage = {"input_tokens": 0, "output_tokens": 0}
    for attempt in range(2):
        comp = await h.llm.complete(tier, messages, [tool], tool_choice={"type": "function",
                                                                        "function": {"name": "submit_profile"}})
        usage["input_tokens"] += comp.usage.input_tokens
        usage["output_tokens"] += comp.usage.output_tokens
        if not comp.tool_calls:
            messages += [comp.message, {"role": "user", "content": "請呼叫 submit_profile。"}]
            continue
        try:
            prof = SupplyChainProfile.model_validate_json(comp.tool_calls[0]["arguments"])
        except ValidationError as e:
            messages += [comp.message, {"role": "tool", "tool_call_id": comp.tool_calls[0]["id"],
                                        "content": f"格式錯誤：{str(e)[:800]}。請修正後重新呼叫 submit_profile。"}]
            continue
        out = verify(prof, text, code)
        themes = out["themes"]
        out = to_traditional(out)
        out["themes"] = themes         # labels from THEMES, kept exact (s2twp would rewrite e.g. 連接器 → 聯結器)
        out.update({"code": code, "source_doc_id": doc["id"], "source_title": full["title"], "source_url": full["url"],
                    "source_published_at": full["published_at"], "extracted_at": iso(),
                    "model": h.llm.model_of(tier)})
        return out, usage
    return None, usage


async def build_profiles(h, codes: list[str] | None = None, concurrency: int = 8, force: bool = False) -> dict:
    filings = [d for d in docs.search(None, None, "filing", None, 1000)]
    by_code = {}
    for d in filings:                      # newest filing per company
        c = json.loads(d["tickers"])[0]
        if c not in by_code or d["published_at"] > by_code[c]["published_at"]:
            by_code[c] = d
    todo = [c for c in (codes or sorted(by_code)) if c in by_code
            and (force or h.bb.get_artifact("supply_chain", c) is None)]
    run_id = h.start_run("supply_chain", iso(), {"codes": todo})
    sem = asyncio.Semaphore(concurrency)
    stats = {"ok": 0, "failed": [], "input_tokens": 0, "output_tokens": 0, "relations_kept": 0, "relations_dropped": 0}

    async def one(c):
        async with sem:
            try:
                prof, u = await extract_one(h, by_code[c])
            except Exception as e:
                log.warning("supply chain %s failed: %s", c, e)
                stats["failed"].append(c)
                return
            stats["input_tokens"] += u["input_tokens"]
            stats["output_tokens"] += u["output_tokens"]
            if prof is None:
                stats["failed"].append(c)
                return
            h.bb.put_artifact(run_id, "code", "supply_chain", c, prof)
            stats["ok"] += 1
            stats["relations_kept"] += prof["verification"]["relations_kept"]
            stats["relations_dropped"] += len(prof["verification"]["relations_dropped"])
            log.info("supply chain %s: %d relations (%d dropped), themes %s", c, prof["verification"]["relations_kept"],
                     len(prof["verification"]["relations_dropped"]), prof["themes"])

    await asyncio.gather(*(one(c) for c in todo))
    stats["missing_filing"] = sorted({u["code"] for u in universe()} - set(by_code))
    h.bb.end_run(run_id, "ok" if not stats["failed"] else "partial")
    return stats


# --- price relations ---------------------------------------------------------------------------------------
def price_relations(sdk, lookback_days: int = 380, top: int = 5) -> dict:
    """Per stock: peers by correlation of market-residual daily returns, and stock-specific next-day sensitivity to
    US names (the stock's TAIEX-residual return on day d vs the US return of the last US session before d)."""
    start = (sdk.as_of - pd.Timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    codes = [u["code"] for u in universe()]
    tw = sdk.closes(codes + ["TAIEX"], start=start).sort_index()
    ret = tw.pct_change().iloc[1:]
    mkt = ret.pop("TAIEX")
    resid = {}
    for c in ret.columns:
        y = ret[c]
        ok = y.notna() & mkt.notna()
        if ok.sum() < 120:
            continue
        beta = np.cov(y[ok], mkt[ok])[0, 1] / np.var(mkt[ok])
        resid[c] = y - beta * mkt
    R = pd.DataFrame(resid)
    corr = R.corr(min_periods=120)
    us = sdk.closes(US_NAMES, start=start).sort_index().pct_change()
    # align: for each TW date, the last US session strictly before it
    us_aligned = us.reindex(us.index.union(ret.index)).ffill().shift(1).reindex(ret.index)
    base = {u: mkt.corr(us_aligned[u]) for u in us_aligned.columns}
    out = {}
    for c in ret.columns:
        peers = corr[c].drop(c).dropna().sort_values(ascending=False).head(top) if c in corr else pd.Series(dtype=float)
        # stock-specific sensitivity: the market-residual return vs the prior US session (raw corr shown too)
        lead = []
        for u in us_aligned.columns:
            if us_aligned[u].notna().sum() <= 120 or c not in R:
                continue
            rc, raw = R[c].corr(us_aligned[u]), ret[c].corr(us_aligned[u])
            if pd.notna(rc):
                lead.append((u, rc, raw))
        lead = sorted(lead, key=lambda x: -x[1])[:3]
        out[c] = {"peers": [{"code": p, "resid_corr": round(float(v), 3)} for p, v in peers.items()],
                  "us_drivers": [{"us": u, "resid_next_day_corr": round(float(rc), 3), "raw_next_day_corr": round(float(raw), 3)}
                                 for u, rc, raw in lead]}
    return {"as_of": str(sdk.as_of), "lookback_days": lookback_days, "taiex_next_day_corr":
            {u: round(float(v), 3) for u, v in base.items() if pd.notna(v)}, "stocks": out}


def digest(bb, code: str) -> dict | None:
    """Compact view for agent context: profile essentials + price relations + who names this company."""
    prof = bb.get_artifact("supply_chain", code)
    rel = bb.get_artifact("relations", "latest")
    if not prof and not rel:
        return None
    out = {}
    if prof:
        p = prof["content"]
        out.update({"summary": p["summary"], "position": p["position"], "themes": p["themes"],
                    "ai_exposure": p["ai_exposure"],
                    "ai_exposure_quote_verified": p["verification"]["ai_quote_verified"],
                    "products": p["products"][:6],
                    "relations": [{k: r[k] for k in ("party", "role", "what", "share_pct", "linked_codes")}
                                  for r in p["relations"][:12]],
                    "brands_mentioned": p["brands_mentioned"], "source": p["source_title"]})
    named_by = []
    for a in bb.list_artifacts("supply_chain"):
        if a["key"] == code:
            continue
        other = bb.get_artifact("supply_chain", a["key"])["content"]
        for r in other["relations"]:
            if code in r.get("linked_codes", []):
                named_by.append({"code": a["key"], "role_of_this_stock": {"supplier": "供應商", "customer": "客戶",
                                                                         "competitor": "競爭者", "partner": "夥伴"}
                                 [r["role"]], "what": r["what"]})
    if named_by:
        out["named_by_other_filings"] = named_by[:12]
    if rel and code in rel["content"]["stocks"]:
        out["price_relations"] = rel["content"]["stocks"][code]
    return out
