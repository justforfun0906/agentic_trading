"""Portfolio dashboard: a code-computed snapshot of the book (holdings, sleeves, NAV vs TAIEX, rule checks) and a PNG
rendering of it for Discord (`!dashboard`). Read-only: nothing here writes to the DB or decides anything.

The book is the one Run A would use: the DataPack when there is one for the date, otherwise the projection from the
last DataPack plus the D-Plans since (fills assumed at the close). Before the first fill it is the starting book, and
the chart shows the pending D-Plan's target weights instead.
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pandas as pd

from .config import ROOT, iso, path, settings, universe
from .dplan_build import book_from, is_trading_day, load_datapack, next_trade_date

START_NAV = 1_000_000_000.0
SLEEVES = {"core": "AI 核心", "satellite": "AI 衛星", "defensive": "防禦", "?": "未分類"}
# Reference palette, light mode, categorical slots 1-3 (validated all-pairs); cash is neutral, not a series hue.
COLOR = {"core": "#2a78d6", "satellite": "#eb6834", "defensive": "#1baf7a", "?": "#8a8984", "cash": "#d4d3cd"}
INK, INK2, MUTED, GRID, SURFACE = "#0b0b0b", "#52514e", "#8a8984", "#e6e5e0", "#fcfcfb"
GOOD, BAD = "#008300", "#e34948"


def _sdk(as_of: str):
    from .sdk import SDK
    return SDK(str(path("market_db")), as_of, str(ROOT / settings()["paths"]["generated_tools"]),
               str(path("segments")), str(path("universe")))


def _dplans() -> list[dict]:
    start = str(settings().get("ops", {}).get("prelim_start", ""))
    out = []
    for f in sorted((ROOT / settings()["paths"]["dplan_dir"]).glob(f"D-Plan_{settings()['team_id']}_*.json")):
        if f.stem.rsplit("_", 1)[1] >= start:
            out.append({"file": f.name, **json.loads(f.read_text())})
    return out


def _book_after_close(sdk, day: str):
    """The book at the close of `day` = the book the next trading day's plan starts from."""
    td = next_trade_date(f"{day}T12:00:00+08:00")
    return book_from(load_datapack(td), sdk, td, [])


def snapshot(as_of: str | None = None) -> dict:
    as_of = as_of or iso()
    sdk = _sdk(as_of)
    try:
        return _snapshot(sdk, as_of)
    finally:   # don't hold the DuckDB file lock in the long-running bot: the fetch needs to write
        if sdk._con is not None:
            sdk._con.close()


def _snapshot(sdk, as_of: str) -> dict:
    names = {u["code"]: u["name"] for u in universe()}
    last_bar = sdk.bars("TAIEX", "1d", last_n=1)
    last_day = str(last_bar.index[-1].date()) if not last_bar.empty else as_of[:10]
    book, notes = _book_after_close(sdk, last_day)
    nav = book.nav
    held = {t: q * book.prev_close.get(t, 0.0) / nav for t, q in book.holdings.items() if q > 0}

    from .blackboard import Blackboard
    port = Blackboard().get_artifact("portfolio", "current")
    sleeve = {h["ticker"]: h.get("sleeve") or "?" for h in (port or {}).get("content", {}).get("holdings") or []}

    plans = _dplans()
    pending = next((p for p in reversed(plans) if p["trade_date"] > last_day), None)
    target = {d["ticker"]: float(d["target_weight"]) for d in (pending or {}).get("decisions") or []
              if d.get("target_weight") is not None}
    if pending:   # held stocks the plan leaves alone keep their weight
        for t in (n["ticker"] for n in pending.get("no_trade_decisions") or []):
            target.setdefault(t, held.get(t, 0.0))
        target = {t: w for t, w in target.items() if w > 0 or t in held}   # 0 = selling out: still a tick

    # NAV at each close since the prelims started, vs TAIEX indexed to the same base
    start = str(settings().get("ops", {}).get("prelim_start", "2026-10-26"))
    tx = sdk.bars("TAIEX", "1d", start=(pd.Timestamp(start) - pd.Timedelta(days=10)).strftime("%Y-%m-%d"),
                  adjusted=False).close
    base_day = str(tx[tx.index < pd.Timestamp(start)].index[-1].date()) if (tx.index < pd.Timestamp(start)).any() else None
    first_trade = plans[0]["trade_date"] if plans else None
    curve = []
    if base_day and first_trade:
        days = [str(d.date()) for d in tx.index if str(d.date()) >= first_trade]
        curve.append({"date": base_day, "nav": START_NAV, "taiex": float(tx[pd.Timestamp(base_day)])})
        for d in days:
            curve.append({"date": d, "nav": nav if d == last_day else _book_after_close(sdk, d)[0].nav,
                          "taiex": float(tx[pd.Timestamp(d)])})
    navs = pd.Series([c["nav"] for c in curve], dtype=float)
    mdd = float((navs / navs.cummax() - 1).min()) if len(navs) else 0.0

    w = held or target
    sl_w: dict[str, float] = {}
    for t, x in w.items():
        sl_w[sleeve.get(t, "?")] = sl_w.get(sleeve.get(t, "?"), 0.0) + x
    cash = 1 - sum(w.values())
    checks = [("持股 20–30 檔", 20 <= len(w) <= 30, f"{len(w)} 檔"),
              ("現金 0–25%", 0 <= cash <= 0.25, f"{cash:.1%}"),
              ("2330 ≤ 25%", w.get("2330", 0) <= 0.25, f"{w.get('2330', 0):.1%}"),
              ("其他個股 ≤ 10%", all(v <= 0.10 for k, v in w.items() if k != "2330"),
               f"最大 {max((v for k, v in w.items() if k != '2330'), default=0):.1%}")]
    return {
        "as_of": as_of, "last_close": last_day, "nav": nav, "cash": book.cash,
        "source": "DataPack" if not notes or not any("projected" in n or "starting book" in n for n in notes)
                  else "推估（D-Plan 以收盤價成交）",
        "notes": notes,
        "return": nav / START_NAV - 1,
        "taiex_return": curve[-1]["taiex"] / curve[0]["taiex"] - 1 if len(curve) > 1 else None,
        "mdd": mdd, "curve": curve,
        "showing": "holdings" if held else "target",
        "weights": [{"ticker": t, "name": names.get(t, ""), "sleeve": sleeve.get(t, "?"), "weight": x,
                     "target": target.get(t) if held else None}
                    for t, x in sorted(w.items(), key=lambda kv: -kv[1])],
        "sleeves": sl_w, "cash_weight": cash, "checks": checks,
        "pending": {"trade_date": pending["trade_date"], "file": pending["file"],
                    "posture": pending.get("market_view", {}).get("posture"),
                    "orders": {s: sum(o["side"] == s for o in pending.get("orders") or []) for s in ("BUY", "SELL")}}
                   if pending else None,
    }


def text(s: dict) -> str:
    """Short Discord caption for the PNG."""
    lines = [f"📈 **投資組合儀表板**（{s['last_close']} 收盤 · 帳戶來源：{s['source']}）",
             f"NAV **{s['nav'] / 1e8:,.2f} 億**（{s['return']:+.2%}"
             + (f"，加權指數 {s['taiex_return']:+.2%}" if s["taiex_return"] is not None else "") + f"）"
             f"　MDD {s['mdd']:.2%}　現金 {s['cash_weight']:.1%}"]
    if s["showing"] == "target" and s["pending"]:
        lines.append(f"尚未有成交持股：圖中是 {s['pending']['trade_date']} D-Plan 的目標權重。")
    elif s["pending"]:
        p = s["pending"]
        lines.append(f"待執行：{p['trade_date']} D-Plan（{p['posture']}，買 {p['orders']['BUY']} / 賣 {p['orders']['SELL']}）")
    bad = [c for c in s["checks"] if not c[1]]
    lines.append("規則檢查：" + ("全部通過 ✅" if not bad else "⚠️ " + "、".join(f"{c[0]}（{c[2]}）" for c in bad)))
    return "\n".join(lines)


def render(s: dict, out: Path) -> Path:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    fams = {f.name for f in font_manager.fontManager.ttflist}
    plt.rcParams.update({
        "font.family": [f for f in ("Noto Sans CJK TC", "Noto Sans CJK JP", "DejaVu Sans") if f in fams],
        "axes.unicode_minus": False, "figure.facecolor": SURFACE, "axes.facecolor": SURFACE,
        "axes.edgecolor": GRID, "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2,
        "text.color": INK, "font.size": 10})

    rows = s["weights"]
    fig = plt.figure(figsize=(13, max(8.5, 2.6 + 0.3 * len(rows))), dpi=150)
    gs = fig.add_gridspec(3, 2, width_ratios=[1.25, 1], height_ratios=[0.32, 1.2, 1.5],
                          left=0.11, right=0.97, top=0.95, bottom=0.05, hspace=0.45, wspace=0.12)

    # --- header: KPI tiles -----------------------------------------------------------------------------------
    hd = fig.add_subplot(gs[0, :])
    hd.axis("off")
    fig.text(0.02, 0.975, "主動AI供應鏈動能輪動 · 投資組合儀表板", fontsize=15, weight="bold", va="top")
    fig.text(0.97, 0.975, f"{s['last_close']} 收盤　帳戶：{s['source']}", fontsize=9.5, color=INK2, va="top", ha="right")
    tiles = [("NAV", f"{s['nav'] / 1e8:,.2f} 億"),
             ("累積報酬", f"{s['return']:+.2%}"),
             ("加權指數", f"{s['taiex_return']:+.2%}" if s["taiex_return"] is not None else "—"),
             ("最大回撤", f"{s['mdd']:.2%}"),
             ("現金", f"{s['cash_weight']:.1%}"),
             ("持股", f"{len(rows)} 檔")]
    for i, (k, v) in enumerate(tiles):
        x = -0.08 + i * 1.08 / len(tiles)
        hd.text(x, 0.78, k, transform=hd.transAxes, fontsize=10, color=INK2)
        hd.text(x, 0.05, v, transform=hd.transAxes, fontsize=19, weight="bold")

    # --- holdings: ranked horizontal bars, colored by sleeve -------------------------------------------------
    ax = fig.add_subplot(gs[1:, 0])
    y = list(range(len(rows)))[::-1]
    ax.barh(y, [r["weight"] * 100 for r in rows], height=0.62, color=[COLOR.get(r["sleeve"], COLOR["?"]) for r in rows],
            edgecolor=SURFACE, linewidth=1)
    if s["showing"] == "holdings":
        tgt = [(yy, r["target"]) for yy, r in zip(y, rows) if r["target"] is not None]
        if tgt:
            ax.scatter([t * 100 for _, t in tgt], [yy for yy, _ in tgt], marker="|", s=140, color=INK, linewidths=2,
                       zorder=3)
            ax.text(0.6, 1.01, "┃", transform=ax.transAxes, color=INK, fontsize=10, va="bottom", weight="bold")
            ax.text(0.625, 1.012, f"{s['pending']['trade_date']} D-Plan 目標", transform=ax.transAxes, fontsize=9,
                    va="bottom", color=INK2)
    ax.set_yticks(y, [f"{r['ticker']} {r['name']}" for r in rows], fontsize=9)
    for yy, r in zip(y, rows):
        ax.text(max(r["weight"], r["target"] or 0) * 100 + 0.15, yy, f"{r['weight']:.1%}", va="center", fontsize=8.5, color=INK2)
    xmax = max([r["weight"] for r in rows] + [r["target"] or 0 for r in rows] + [0.05]) * 100
    ax.axvline(10, color=MUTED, lw=1, ls=(0, (3, 3)))
    ax.text(10, len(rows) - 0.3, " 10% 上限", fontsize=8, color=MUTED, va="bottom")
    ax.set_xlim(0, max(xmax * 1.15, 11))
    ax.set_ylim(-0.7, len(rows) - 0.1)
    ax.xaxis.grid(True, color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    for sp in ("top", "right", "left"):
        ax.spines[sp].set_visible(False)
    ax.tick_params(axis="y", length=0)
    ax.set_xlabel("占 NAV (%)")
    title = "持股權重" if s["showing"] == "holdings" else f"{s['pending']['trade_date']} D-Plan 目標權重（尚未成交）" \
        if s["pending"] else "持股權重"
    ax.set_title(title, loc="left", fontsize=12, weight="bold", pad=24)
    used = [k for k in ("core", "satellite", "defensive", "?") if k in s["sleeves"]]
    for i, k in enumerate(used):
        ax.text(0.0 + i * 0.2, 1.01, "■", transform=ax.transAxes, color=COLOR[k], fontsize=11, va="bottom")
        ax.text(0.035 + i * 0.2, 1.012, SLEEVES[k], transform=ax.transAxes, fontsize=9, va="bottom", color=INK2)

    right = gs[1:, 1].subgridspec(3, 1, height_ratios=[0.55, 1.3, 0.95], hspace=0.75)

    # --- sleeves: one 100% stacked bar ------------------------------------------------------------------------
    sx = fig.add_subplot(right[0])
    left = 0.0
    parts = [(k, s["sleeves"][k]) for k in used] + [("cash", max(s["cash_weight"], 0))]
    for k, v in parts:
        sx.barh(0, v * 100, left=left * 100, height=0.6, color=COLOR[k], edgecolor=SURFACE, linewidth=2)
        if v >= 0.06:
            sx.text((left + v / 2) * 100, 0, f"{SLEEVES.get(k, '現金')}\n{v:.0%}", ha="center", va="center",
                    fontsize=8.5, color="white" if k in ("core", "satellite") else INK)
        left += v
    sx.set_xlim(0, 100)
    sx.set_ylim(-0.4, 0.7)
    sx.axis("off")
    sx.set_title("部位配置", loc="left", fontsize=12, weight="bold")

    # --- NAV vs TAIEX, both indexed to 100 at the last close before the prelims -----------------------------
    nx = fig.add_subplot(right[1])
    c = s["curve"]
    nx.set_title("淨值 vs 加權指數（初賽前收盤 = 100）", loc="left", fontsize=12, weight="bold")
    if len(c) > 1:
        d = [pd.Timestamp(p["date"]) for p in c]
        nv = [p["nav"] / c[0]["nav"] * 100 for p in c]
        tv = [p["taiex"] / c[0]["taiex"] * 100 for p in c]
        nx.plot(d, nv, color=COLOR["core"], lw=2, marker="o", ms=4)
        nx.plot(d, tv, color=MUTED, lw=2, marker="o", ms=4)
        nx.annotate(f"本基金 {nv[-1]:.1f}", (d[-1], nv[-1]), xytext=(6, 0), textcoords="offset points",
                    va="center", fontsize=9, color=INK)
        nx.annotate(f"加權 {tv[-1]:.1f}", (d[-1], tv[-1]), xytext=(6, 0), textcoords="offset points",
                    va="center", fontsize=9, color=INK2)
        nx.margins(x=0.15)
        nx.yaxis.grid(True, color=GRID, lw=0.8)
        import matplotlib.dates as mdates
        nx.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d"))
        nx.set_xticks(d[::max(1, -(-len(d) // 6))])   # trading days only, at most ~6 ticks
    else:
        nx.text(0.5, 0.5, "第一個交易日收盤後開始累積", ha="center", va="center", color=MUTED, transform=nx.transAxes)
        nx.axis("off")
    for sp in ("top", "right"):
        nx.spines[sp].set_visible(False)

    # --- rule checks -----------------------------------------------------------------------------------------
    cx = fig.add_subplot(right[2])
    cx.axis("off")
    cx.set_title("規則檢查", loc="left", fontsize=12, weight="bold")
    for i, (label, ok, val) in enumerate(s["checks"]):
        yy = 1 - (i + 0.5) / len(s["checks"])
        cx.text(0.0, yy, "✓" if ok else "✗", color=GOOD if ok else BAD, fontsize=12, weight="bold", va="center",
                transform=cx.transAxes, family="DejaVu Sans")
        cx.text(0.06, yy, label, fontsize=10, va="center", transform=cx.transAxes)
        cx.text(0.62, yy, val + ("" if ok else "　未通過"), fontsize=10, va="center", transform=cx.transAxes,
                color=INK if ok else BAD)

    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, facecolor=SURFACE)
    plt.close(fig)
    return out


def build(as_of: str | None = None, out_dir: Path | None = None) -> tuple[dict, Path]:
    s = snapshot(as_of)
    out = (out_dir or ROOT / "out" / "dashboard") / f"dashboard_{s['last_close']}.png"
    return s, render(s, out)


if __name__ == "__main__":
    s, p = build()
    print(text(s))
    print(p)
