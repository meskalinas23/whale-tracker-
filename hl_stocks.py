"""
TradFi on Hyperliquid: what the tracked whales hold in the builder-deployed (HIP-3) markets
(stocks, indices, commodities...), at what leverage, and when they opened, with the US market
session (pre-market / regular / post-market / overnight / weekend) of every recent fill.

Whales = the same lists the main tracker uses: the locked shortlist (30-day leaders, deposit
adjusted), the top 30 by score ("Quality"), the top 30 by today's P/L ("Active") and pinned wallets.
Writes docs/stocks.html. Run from GitHub Actions; needs no laptop and no paid API.
"""

import html as html_lib
import os
import time
from collections import defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import whale_tracker as W

LEVERAGE_FLAG = float(os.environ.get("STOCK_LEVERAGE_FLAG", "10"))   # flag opens at or above this leverage
BIG_FILL_USD = float(os.environ.get("STOCK_BIG_FILL_USD", "100000"))  # ... or fills at least this big
POSITION_PAUSE = 0.15            # seconds between info calls
POSITION_TIME_BUDGET = 900       # stop looking up positions after this many seconds (page says if partial)
MAX_FILL_WALLETS = 120           # wallets whose recent fills are fetched (positions first, then top tags)
FILL_LOOKBACK_DAYS = 7           # how far back we look to find when a position was opened
FEED_HOURS = 48                  # alert feed window
FEED_MAX_ROWS = 150
MAX_CONSECUTIVE_FAILURES = 15    # give up on a phase if the API keeps failing
ET = ZoneInfo("America/New_York")
OUT_PATH = "docs/stocks.html"


# ---------------------------------------------------------------------------
# US market session of a timestamp (clock only: public holidays are not handled)
# ---------------------------------------------------------------------------
def session_of(ms: int) -> str:
    t = datetime.fromtimestamp(ms / 1000, tz=ET)
    wd, mins = t.weekday(), t.hour * 60 + t.minute
    if wd == 5 or (wd == 6 and mins < 20 * 60) or (wd == 4 and mins >= 20 * 60):
        return "weekend"
    if wd >= 5:   # Sunday evening
        return "overnight"
    if 4 * 60 <= mins < 9 * 60 + 30:
        return "pre-market"
    if 9 * 60 + 30 <= mins < 16 * 60:
        return "regular"
    if 16 * 60 <= mins < 20 * 60:
        return "post-market"
    return "overnight"


def _fnum(x, default=0.0):
    try:
        v = float(x)
        return v if np.isfinite(v) else default
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Markets
# ---------------------------------------------------------------------------
def fetch_dexes() -> list:
    data = W.hl_post({"type": "perpDexs"})
    out = []
    for d in data or []:
        if isinstance(d, dict) and d.get("name"):
            out.append(d["name"])
    return out


def fetch_markets(dexes: list) -> dict:
    """coin ('xyz:NVDA') -> market info for every HIP-3 market we can read."""
    markets = {}
    for dex in dexes:
        data = W.hl_post({"type": "metaAndAssetCtxs", "dex": dex})
        time.sleep(POSITION_PAUSE)
        try:
            meta, ctxs = data[0], data[1]
            universe = meta["universe"]
        except (TypeError, KeyError, IndexError):
            print(f"Skipping dex '{dex}': no market data.")
            continue
        for u, c in zip(universe, ctxs):
            if u.get("isDelisted"):
                continue
            name = u.get("name", "")
            mark = _fnum(c.get("markPx")) or _fnum(c.get("oraclePx"))
            prev = _fnum(c.get("prevDayPx"))
            markets[name] = {
                "coin": name, "dex": dex, "symbol": name.split(":", 1)[-1],
                "mark": mark, "prev": prev,
                "chg": (mark / prev - 1) * 100 if prev > 0 and mark > 0 else None,
                "volume": _fnum(c.get("dayNtlVlm")),
                "oi_usd": _fnum(c.get("openInterest")) * mark,
                "funding": _fnum(c.get("funding")),
                "max_lev": _fnum(u.get("maxLeverage")),
            }
    return markets


# ---------------------------------------------------------------------------
# Whale roster (same rules as the main tracker)
# ---------------------------------------------------------------------------
def load_roster() -> dict:
    """wallet(lower) -> {'tags': set, 'roi30': x, 'flags': str}"""
    roster = {}
    try:
        df = pd.read_csv(W.LOCKED_SHORTLIST_PATH)
    except FileNotFoundError:
        df = pd.DataFrame(columns=["wallet"])
    if len(df):
        df["wallet"] = df["wallet"].astype(str).str.lower()
        for col in ("score", "day_pnl", "month_roi"):
            if col not in df.columns:
                df[col] = 0.0
        quality = set(df.sort_values("score", ascending=False).head(30)["wallet"])
        active = set(df.sort_values("day_pnl", ascending=False).head(30)["wallet"])
        for _, r in df.iterrows():
            w = r["wallet"]
            tags = set()
            if w in quality:
                tags.add("Quality")
            if w in active:
                tags.add("Active")
            roster[w] = {"tags": tags, "roi30": _fnum(r["month_roi"]), "flags": str(r.get("flags", "") or "")}
    for w, label in getattr(W, "PINNED_WALLETS", {}).items():
        e = roster.setdefault(w.lower(), {"tags": set(), "roi30": None, "flags": ""})
        e["tags"].add(f"Pinned: {label}")
    cache = W.load_adj_cache()
    if len(cache):
        look = cache.set_index("wallet")
        for w, e in roster.items():
            if w in look.index and pd.notna(look.loc[w, "twr_30d"]):
                e["roi30"] = float(look.loc[w, "twr_30d"])
                f = look.loc[w, "flags"]
                e["flags"] = f if isinstance(f, str) else ""
    return roster


# ---------------------------------------------------------------------------
# Positions and fills
# ---------------------------------------------------------------------------
def fetch_positions(roster: dict, dexes_with_markets: list):
    """-> (positions list, wallets_checked, complete flag)"""
    positions, checked = [], 0
    started, failures = time.time(), 0
    for w in roster:
        if time.time() - started > POSITION_TIME_BUDGET:
            print("Position lookup stopped early (time budget).")
            return positions, checked, False
        got_any = False
        for dex in dexes_with_markets:
            state = W.hl_post({"type": "clearinghouseState", "user": w, "dex": dex}, tries=2)
            time.sleep(POSITION_PAUSE)
            if not isinstance(state, dict):
                failures += 1
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    print("Too many failed calls in a row, stopping position lookup.")
                    return positions, checked, False
                continue
            failures = 0
            got_any = True
            for ap in state.get("assetPositions", []):
                p = ap.get("position", {})
                szi = _fnum(p.get("szi"))
                if szi == 0:
                    continue
                lev = p.get("leverage") or {}
                positions.append({
                    "wallet": w, "coin": p.get("coin", ""), "dex": dex, "side": "LONG" if szi > 0 else "SHORT",
                    "size": abs(szi), "notional": abs(_fnum(p.get("positionValue"))),
                    "entry": _fnum(p.get("entryPx")), "upnl": _fnum(p.get("unrealizedPnl")),
                    "leverage": _fnum(lev.get("value")), "lev_type": lev.get("type", ""),
                    "liq": _fnum(p.get("liquidationPx"), None) if p.get("liquidationPx") else None,
                    "margin": _fnum(p.get("marginUsed")),
                })
        checked += 1 if got_any else 0
    return positions, checked, True


def fetch_fills(wallets: list, prefixes: tuple):
    """HIP-3 fills of the given wallets over the lookback window, newest first per wallet."""
    start_ms = int((time.time() - FILL_LOOKBACK_DAYS * 86400) * 1000)
    fills, failures = [], 0
    for w in wallets:
        data = W.hl_post({"type": "userFillsByTime", "user": w, "startTime": start_ms}, tries=2)
        time.sleep(POSITION_PAUSE * 4)    # this call is heavier for the rate limit
        if not isinstance(data, list):
            failures += 1
            if failures >= MAX_CONSECUTIVE_FAILURES:
                print("Too many failed fill lookups in a row, stopping.")
                break
            continue
        failures = 0
        for f in data:
            coin = str(f.get("coin", ""))
            if not coin.startswith(prefixes):
                continue
            fills.append({
                "wallet": w, "coin": coin, "px": _fnum(f.get("px")), "sz": _fnum(f.get("sz")),
                "time": int(f.get("time", 0)), "dir": str(f.get("dir", "")),
                "start_pos": _fnum(f.get("startPosition")), "pnl": _fnum(f.get("closedPnl")),
            })
    return fills


def is_open_fill(f) -> bool:
    d = f["dir"]
    return d.startswith("Open") or ">" in d    # opening, adding, or flipping through zero


def opened_info(fills_for_pair: list):
    """(opened_ms or None, last_add_ms or None). None opened = before the lookback window."""
    ordered = sorted(fills_for_pair, key=lambda f: f["time"])
    opened = None
    for f in ordered:
        if is_open_fill(f) and (abs(f["start_pos"]) < 1e-9 or ">" in f["dir"]):
            opened = f["time"]
    adds = [f["time"] for f in ordered if is_open_fill(f) and (opened is None or f["time"] >= opened)]
    return opened, (max(adds) if adds else None)


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------
def _money(x):
    x = float(x)
    if abs(x) >= 1e9:
        return f"${x / 1e9:.2f}B"
    if abs(x) >= 1e6:
        return f"${x / 1e6:.2f}M"
    if abs(x) >= 1e3:
        return f"${x / 1e3:.0f}k"
    return f"${x:.0f}"


def _px(x):
    return f"${x:,.2f}" if x >= 1 else f"${x:.4f}"


def _ts(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%b %d %H:%M")


def _wallet_cell(w, roster):
    e = roster.get(w, {})
    tags = "".join(f"<span class='tag'>{html_lib.escape(t)}</span>" for t in sorted(e.get("tags", [])))
    roi = e.get("roi30")
    roi_txt = f"<br><span class='raw'>30D {roi * 100:.0f}% (adj.)</span>" if isinstance(roi, float) else ""
    warn = "<br><span class='warn'>&#9888; deposit flag</span>" if any(x in e.get("flags", "") for x in ("big_deposit", "big_withdrawal")) else ""
    short = f"{w[:6]}...{w[-4:]}"
    return f"<a href='https://hyperdash.com/address/{w}' target='_blank'>{short}</a> {tags}{roi_txt}{warn}"


def build_page(markets, positions, fills, roster, meta) -> str:
    now_ms = int(time.time() * 1000)
    pos_by_pair = {(p["wallet"], p["coin"]): p for p in positions}
    fills_by_pair = defaultdict(list)
    for f in fills:
        fills_by_pair[(f["wallet"], f["coin"])].append(f)

    # ---- attach open time + session to each position
    for p in positions:
        o, last_add = opened_info(fills_by_pair.get((p["wallet"], p["coin"]), []))
        p["opened"], p["last_add"] = o, last_add
        m = markets.get(p["coin"])
        p["mark"] = m["mark"] if m else 0.0
        p["liq_dist"] = abs(p["liq"] - p["mark"]) / p["mark"] * 100 if p["liq"] and p["mark"] else None

    # ---- market summary
    summary = defaultdict(lambda: {"long": 0.0, "short": 0.0, "n": set(), "entry_w": 0.0, "lev_w": 0.0, "tot": 0.0})
    for p in positions:
        s = summary[p["coin"]]
        s["long" if p["side"] == "LONG" else "short"] += p["notional"]
        s["n"].add(p["wallet"])
        s["entry_w"] += p["entry"] * p["notional"]
        s["lev_w"] += p["leverage"] * p["notional"]
        s["tot"] += p["notional"]
    held = sorted(summary, key=lambda c: -(summary[c]["long"] + summary[c]["short"]))
    mrows = ""
    for coin in held:
        s, m = summary[coin], markets.get(coin, {})
        net = s["long"] - s["short"]
        cls = "long" if net >= 0 else "short"
        chg = m.get("chg")
        chg_txt = f"{chg:+.1f}%" if chg is not None else "n/a"
        mrows += (f"<tr><td><b>{html_lib.escape(coin)}</b></td><td>{_px(m.get('mark', 0))}<br><span class='raw'>{chg_txt} 24h</span></td>"
                  f"<td>{len(s['n'])}</td><td>{_money(s['long'])}</td><td>{_money(s['short'])}</td>"
                  f"<td class='{cls}'>{_money(abs(net))} net {'LONG' if net >= 0 else 'SHORT'}</td>"
                  f"<td>{_px(s['entry_w'] / s['tot']) if s['tot'] else 'n/a'}</td><td>{s['lev_w'] / s['tot']:.1f}x</td>"
                  f"<td>{_money(m.get('oi_usd', 0))}</td><td>{_money(m.get('volume', 0))}</td>"
                  f"<td>{m.get('funding', 0) * 100:.4f}%</td></tr>")
    if not mrows:
        mrows = "<tr><td colspan='11'>No tracked whale holds a stock-market position right now.</td></tr>"

    # ---- positions table
    prow = ""
    for p in sorted(positions, key=lambda x: -x["notional"])[:300]:
        cls = "long" if p["side"] == "LONG" else "short"
        if p["opened"]:
            opened = f"{_ts(p['opened'])} UTC<br><span class='sess s-{session_of(p['opened'])}'>{session_of(p['opened'])}</span>"
        else:
            opened = f"before {FILL_LOOKBACK_DAYS}d ago"
        add = ""
        if p["last_add"] and p["last_add"] != p["opened"]:
            add = f"<br><span class='raw'>last add {_ts(p['last_add'])} ({session_of(p['last_add'])})</span>"
        lev_cls = "hot" if p["leverage"] >= LEVERAGE_FLAG else ""
        liq = f"{_px(p['liq'])}<br><span class='raw'>{p['liq_dist']:.0f}% away</span>" if p["liq"] and p["liq_dist"] is not None else "n/a"
        pnl_cls = "long" if p["upnl"] >= 0 else "short"
        prow += (f"<tr><td>{_wallet_cell(p['wallet'], roster)}</td><td><b>{html_lib.escape(p['coin'])}</b></td>"
                 f"<td class='{cls}'>{p['side']}</td><td>{_money(p['notional'])}</td><td>{_px(p['entry'])}</td><td>{_px(p['mark'])}</td>"
                 f"<td class='{pnl_cls}'>{_money(p['upnl'])}</td><td class='{lev_cls}'>{p['leverage']:.0f}x {html_lib.escape(p['lev_type'])}</td>"
                 f"<td>{liq}</td><td>{opened}{add}</td></tr>")
    if not prow:
        prow = "<tr><td colspan='10'>No positions.</td></tr>"

    # ---- alert feed: opens and adds in the last FEED_HOURS
    cutoff = now_ms - FEED_HOURS * 3600 * 1000
    feed = []
    for f in fills:
        if f["time"] < cutoff or not is_open_fill(f):
            continue
        notional = f["px"] * f["sz"]
        pos = pos_by_pair.get((f["wallet"], f["coin"]))
        lev = pos["leverage"] if pos else None
        sess = session_of(f["time"])
        offhours = sess != "regular"
        flagged = offhours and ((lev is not None and lev >= LEVERAGE_FLAG) or notional >= BIG_FILL_USD)
        feed.append((f, notional, lev, sess, flagged))
    feed.sort(key=lambda x: (not x[4], -x[0]["time"]))
    frow = ""
    for f, notional, lev, sess, flagged in feed[:FEED_MAX_ROWS]:
        d = f["dir"]
        cls = "long" if "Long" in d.split(">")[-1] else "short"
        lev_txt = f"{lev:.0f}x" if lev is not None else "closed"
        mark = "&#9888; " if flagged else ""
        frow += (f"<tr class='{'flag' if flagged else ''}'><td>{mark}{_ts(f['time'])} UTC</td><td><span class='sess s-{sess}'>{sess}</span></td>"
                 f"<td>{_wallet_cell(f['wallet'], roster)}</td><td><b>{html_lib.escape(f['coin'])}</b></td>"
                 f"<td class='{cls}'>{html_lib.escape(d)}</td><td>{_money(notional)}</td><td>{_px(f['px'])}</td><td>{lev_txt}</td></tr>")
    if not frow:
        frow = f"<tr><td colspan='8'>No opens or adds by tracked whales in stock markets in the last {FEED_HOURS}h.</td></tr>"

    partial = "" if meta["complete"] else "<p class='warn'>&#9888; Position lookup stopped early this run, so some whales are missing.</p>"
    nmarkets = len(markets)
    updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>TradFi whales on Hyperliquid</title>
<style>
 body {{ font-family: -apple-system, Arial, sans-serif; max-width: 1300px; margin: 20px auto; padding: 0 15px; }}
 table {{ border-collapse: collapse; width: 100%; margin: 8px 0 22px; font-size: 0.88em; }}
 th, td {{ border: 1px solid #ddd; padding: 6px 8px; text-align: left; vertical-align: top; }} th {{ background: #f5f5f5; }}
 .long {{ color: #0a7d2c; font-weight: bold; }} .short {{ color: #c0392b; font-weight: bold; }}
 .raw {{ color: #888; font-size: 0.85em; }} .warn {{ color: #b45f06; font-weight: bold; font-size: 0.9em; }}
 .tag {{ background: #fff3cd; color: #856404; padding: 1px 6px; border-radius: 3px; font-size: 0.8em; margin-left: 3px; }}
 .hot {{ color: #c0392b; font-weight: bold; }} tr.flag {{ background: #fff4e0; }}
 .sess {{ padding: 1px 6px; border-radius: 3px; font-size: 0.8em; background: #eee; }}
 .s-pre-market {{ background: #dbeafe; }} .s-post-market {{ background: #ede9fe; }} .s-overnight {{ background: #e5e7eb; }} .s-weekend {{ background: #fde68a; }}
 .muted {{ color: #666; font-size: 0.9em; }} nav a {{ margin-right: 15px; }}
 .scroll {{ overflow-x: auto; }}
</style></head><body>
<nav><a href="index.html">Hyperliquid Whales</a> | <strong>TradFi (Hyperliquid)</strong> | <a href="robinhood.html">Robinhood Chain</a></nav>
<h1>TradFi whales on Hyperliquid</h1>
<p class="muted">Updated {updated}. {meta['wallets']} tracked wallets checked across {meta['dexes']} builder markets ({nmarkets} markets), {len(positions)} open positions found.
Whales are the same lists as the main tracker (shortlist ranked on deposit-adjusted returns; <b>Quality</b> = top 30 by score, <b>Active</b> = top 30 by today's profit, plus pinned).</p>
{partial}
<h2>Positions by market</h2>
<div class="scroll"><table><thead><tr><th>Market</th><th>Price</th><th>Whales</th><th>Long</th><th>Short</th><th>Net</th><th>Avg entry</th><th>Avg leverage</th><th>Open interest</th><th>24h volume</th><th>Funding / hour</th></tr></thead><tbody>{mrows}</tbody></table></div>
<h2>Whale positions (biggest first)</h2>
<p class="muted">Leverage in red at {LEVERAGE_FLAG:g}x or more. "Opened" is found from the wallet's fills over the last {FILL_LOOKBACK_DAYS} days and labeled with the US session at that time (Eastern time, holidays not handled).</p>
<div class="scroll"><table><thead><tr><th>Wallet</th><th>Market</th><th>Side</th><th>Size</th><th>Entry</th><th>Price now</th><th>Unrealized P/L</th><th>Leverage</th><th>Liquidation</th><th>Opened</th></tr></thead><tbody>{prow}</tbody></table></div>
<h2>Recent opens and adds (last {FEED_HOURS}h)</h2>
<p class="muted">&#9888; = opened or added outside regular hours with {LEVERAGE_FLAG:g}x+ leverage or a fill of {_money(BIG_FILL_USD)}+. Leverage shown is the wallet's current leverage on that market ("closed" if the position is gone). Only wallets from the lists above are covered ({meta['fill_wallets']} wallets this run).</p>
<div class="scroll"><table><thead><tr><th>Time</th><th>Session</th><th>Wallet</th><th>Market</th><th>Action</th><th>Size</th><th>Price</th><th>Leverage</th></tr></thead><tbody>{frow}</tbody></table></div>
<p class="muted">Stock perps trade 24/7 on Hyperliquid. Session labels are only the clock in New York, so labels on commodities or crypto-index markets are for reference. This tracks public on-chain positioning only, not financial advice.</p>
</body></html>"""


def main():
    dexes = fetch_dexes()
    print(f"Builder markets (dexes): {dexes}")
    markets = fetch_markets(dexes)
    if not markets:
        print("No markets read, nothing to write.")
        return
    dex_with_markets = sorted({m["dex"] for m in markets.values()})
    roster = load_roster()
    print(f"Roster: {len(roster)} wallets, markets: {len(markets)} across {len(dex_with_markets)} dexes.")
    if not roster:
        print("No whale roster yet (locked_shortlist.csv missing).")

    positions, checked, complete = fetch_positions(roster, dex_with_markets)
    print(f"Positions: {len(positions)} from {checked} wallets (complete={complete}).")

    # fills: wallets with a stock position first, then Quality/Active/Pinned, capped
    order = []
    for p in sorted(positions, key=lambda x: -x["notional"]):
        if p["wallet"] not in order:
            order.append(p["wallet"])
    for w, e in roster.items():
        if e["tags"] and w not in order:
            order.append(w)
    fill_wallets = order[:MAX_FILL_WALLETS]
    prefixes = tuple(f"{d}:" for d in dex_with_markets)
    fills = fetch_fills(fill_wallets, prefixes)
    print(f"Fills: {len(fills)} from {len(fill_wallets)} wallets.")

    page = build_page(markets, positions, fills, roster,
                      {"complete": complete, "wallets": checked, "dexes": len(dex_with_markets), "fill_wallets": len(fill_wallets)})
    os.makedirs("docs", exist_ok=True)
    with open(OUT_PATH, "w") as f:
        f.write(page)
    print(f"Wrote {OUT_PATH}")


if __name__ == "__main__":
    main()
