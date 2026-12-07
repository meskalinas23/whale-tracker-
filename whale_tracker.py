"""
Hyperliquid Whale Tracker
Pulls the public leaderboard, filters down to a shortlist of "quality" wallets
by size/ROI/volume, stores a daily historical snapshot of that shortlist, and
publishes an HTML report (Coin Dominance + Quality Whales + Active Whales)
for GitHub Pages.
"""

import numpy as np
import requests
import pandas as pd
import datetime as dt
import os
import time

LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; whale-tracker/1.0)"}

# ---- Filtering thresholds ----
MIN_ACCOUNT_VALUE = 250_000       # smaller tier floor — catches skilled smaller traders too
MIN_30D_ROI = 0.10                # 10%+ over 30 days to be considered
MIN_30D_VOLUME = 1_000_000        # skip near-inactive accounts
SHORTLIST_SIZE = 200              # how many wallets we keep and track historically
QUALITY_TIER_SIZE = 30            # top N of the shortlist = "Quality Whales"

# ---- Manually pinned wallets ----
# Add any wallet you specifically want tracked, with your own label.
# These always appear in a dedicated section, regardless of whether they'd
# pass the automatic size/ROI/volume filters.
PINNED_WALLETS = {
    "0xefe4c06b6d310978bead596e1798a4fc1d9d194b": "The Shorter",
}


def find_pinned_in_leaderboard(rows) -> dict:
    """Match pinned wallets against the full leaderboard to pull their real stats."""
    pinned_lower = {addr.lower(): label for addr, label in PINNED_WALLETS.items()}
    matches = {}
    for row in rows:
        addr = row.get("ethAddress", "").lower()
        if addr in pinned_lower:
            parsed = parse_row(row)
            if parsed:
                parsed["label"] = pinned_lower[addr]
                matches[addr] = parsed
    # any pinned wallet not found on the leaderboard still gets tracked via live positions only
    for addr, label in pinned_lower.items():
        if addr not in matches:
            matches[addr] = {
                "wallet": addr, "label": label, "account_value": 0,
                "day_pnl": 0, "day_roi": 0, "week_pnl": 0, "week_roi": 0,
                "month_pnl": 0, "month_roi": 0, "month_volume": 0,
                "not_on_leaderboard": True,
            }
    return matches

HISTORY_PATH = "whale_history.csv"
HISTORY_COLUMNS = [
    "date", "wallet", "account_value",
    "day_pnl", "day_roi", "week_pnl", "week_roi",
    "month_pnl", "month_roi", "month_volume",
]


def fetch_leaderboard():
    resp = requests.get(LEADERBOARD_URL, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    rows = data.get("leaderboardRows", data if isinstance(data, list) else [])
    return rows


def parse_row(row):
    """Extract the fields we care about from one leaderboard row."""
    perf = dict(row.get("windowPerformances", []))
    try:
        account_value = float(row.get("accountValue", 0))
        day = perf.get("day", {})
        week = perf.get("week", {})
        month = perf.get("month", {})
        return {
            "wallet": row.get("ethAddress", ""),
            "account_value": account_value,
            "day_pnl": float(day.get("pnl", 0)),
            "day_roi": float(day.get("roi", 0)),
            "week_pnl": float(week.get("pnl", 0)),
            "week_roi": float(week.get("roi", 0)),
            "month_pnl": float(month.get("pnl", 0)),
            "month_roi": float(month.get("roi", 0)),
            "month_volume": float(month.get("vlm", 0)),
        }
    except (ValueError, TypeError):
        return None


def build_shortlist(rows, limit=SHORTLIST_SIZE):
    parsed = [p for p in (parse_row(r) for r in rows) if p is not None]
    df = pd.DataFrame(parsed)

    df = df[df["account_value"] >= MIN_ACCOUNT_VALUE]
    df = df[df["month_roi"] >= MIN_30D_ROI]
    df = df[df["month_volume"] >= MIN_30D_VOLUME]

    df["score"] = df["month_roi"] * 0.6 + (df["week_roi"] * 0.3) + (df["day_roi"] * 0.1)
    df = df.sort_values("score", ascending=False)

    shortlist = df.head(limit).copy()
    return shortlist


# ---------------------------------------------------------------------------
# Deposit-adjusted performance
# The leaderboard's ROI can be distorted by money moved in or out. For every candidate
# wallet we pull its account-value history and its deposit/withdrawal ledger, remove the
# cash flows, and compute a time-weighted return (each stretch between samples is measured
# on the capital that was actually there, then chained together).
# ---------------------------------------------------------------------------
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
ADJ_CACHE_PATH = "wallet_adjusted.csv"
ADJ_CANDIDATES = int(os.environ.get("ADJ_CANDIDATES", "400"))      # raw top wallets considered
ADJ_PER_RUN_BUDGET = int(os.environ.get("ADJ_PER_RUN_BUDGET", "80"))  # wallets refreshed per run
ADJ_REFRESH_HOURS = 24            # re-check a wallet's cash flows at most this often
ADJ_REQUEST_PAUSE = 1.2           # seconds between calls (Hyperliquid limits heavy info calls)
ADJ_MIN_BASE = 500.0              # ignore return of a stretch if capital was below this ($)
ADJ_MIN_READY = 60                # need this many adjusted wallets before the ranking switches over
BIG_DEPOSIT_FRAC = 0.25           # deposits above 25% of current balance = flag
BIG_WITHDRAW_FRAC = 0.25          # withdrawals above 25% of starting balance = flag
ADJ_VERSION = 2                   # bump when the maths changes: old cached rows are then thrown away
ADJ_COLUMNS = [
    "wallet", "version", "computed_at", "twr_1d", "twr_7d", "twr_30d", "pnl_1d", "pnl_7d", "pnl_30d",
    "deposits_30d", "withdrawals_30d", "net_flow_30d", "av_start_30d", "check", "flags",
]


def hl_post(payload: dict, tries: int = 4):
    """POST to the Hyperliquid info API with backoff on rate limits / server errors. None on failure."""
    delay = 5
    for attempt in range(tries):
        try:
            resp = requests.post(HL_INFO_URL, json=payload, headers={"Content-Type": "application/json"}, timeout=25)
            if resp.status_code == 429 or resp.status_code >= 500:
                time.sleep(delay)
                delay *= 2
                continue
            resp.raise_for_status()
            return resp.json()
        except Exception:
            time.sleep(delay)
            delay *= 2
    return None


def _pairs(raw):
    out = []
    for item in raw or []:
        try:
            out.append((int(item[0]), float(item[1])))
        except (ValueError, TypeError, IndexError):
            continue
    return sorted(out)


def fetch_portfolio(wallet: str):
    """{'day'|'week'|'month': {'av': [(ts, value)], 'pnl': [(ts, value)]}} or None."""
    data = hl_post({"type": "portfolio", "user": wallet})
    if not isinstance(data, list):
        return None
    out = {}
    for entry in data:
        try:
            name, body = entry[0], entry[1]
        except (TypeError, IndexError):
            continue
        out[name] = {"av": _pairs(body.get("accountValueHistory")), "pnl": _pairs(body.get("pnlHistory"))}
    return out


def _f(x):
    try:
        return float(x)
    except (ValueError, TypeError):
        return 0.0


def fetch_flows(wallet: str, start_ms: int):
    """
    Money that crossed the wallet's boundary: [(ts_ms, usd)], inflow positive.
    Moves between this wallet's own perp and spot balances are ignored (not external).
    Returns None if the lookup failed (so we never pretend there were no deposits).
    """
    data = hl_post({"type": "userNonFundingLedgerUpdates", "user": wallet, "startTime": start_ms})
    if not isinstance(data, list):
        return None
    me = wallet.lower()
    flows = []
    for ev in data:
        try:
            t = int(ev["time"])
            d = ev.get("delta", {})
            kind = d.get("type")
        except (KeyError, TypeError, ValueError):
            continue
        if kind == "deposit":
            flows.append((t, abs(_f(d.get("usdc")))))
        elif kind == "withdraw":
            flows.append((t, -abs(_f(d.get("usdc")))))
        elif kind in ("internalTransfer", "subAccountTransfer", "spotTransfer", "send"):
            if kind in ("spotTransfer", "send"):
                amount = _f(d.get("usdcValue") or d.get("amount"))   # USD value at the time, any token
            else:
                amount = _f(d.get("usdc"))
            amount = abs(amount)
            dest, src = str(d.get("destination", "")).lower(), str(d.get("user", "")).lower()
            if dest == me and src != me:
                flows.append((t, amount))
            elif src == me and dest != me:
                flows.append((t, -amount))
    return flows


def window_metrics(av, pnl_hist, flows):
    """
    Time-weighted return and true profit over one window.
    Profit per stretch comes from Hyperliquid's own profit series (checked against real wallets:
    it already excludes deposits and transfers). If that series is missing we fall back to
    change in account value minus cash flows. The ledger is used to size the capital that was
    really in the account for each stretch (starting value + flows weighted by time in), so
    the return is a proper percentage. Stretches are chained together.
    """
    if len(av) < 2:
        return None
    have_pnl = len(pnl_hist) >= 2
    if have_pnl:
        pt = np.array([t for t, _ in pnl_hist], dtype=float)
        pv = np.array([v for _, v in pnl_hist], dtype=float)
        pnl_at = lambda t: float(np.interp(t, pt, pv))   # value at a time (clamped at the ends)
    total_pnl, mine_total, growth, skipped = 0.0, 0.0, 1.0, 0
    for (ta, va), (tb, vb) in zip(av, av[1:]):
        span = tb - ta
        if span <= 0:
            continue
        stretch = [(t, a) for t, a in flows if ta < t <= tb]
        net = sum(a for _, a in stretch)
        weighted = sum(a * (tb - t) / span for t, a in stretch)
        mine = (vb - va) - net                      # value change minus cash flows
        profit = (pnl_at(tb) - pnl_at(ta)) if have_pnl else mine
        mine_total += mine
        total_pnl += profit
        base = va + weighted
        if base >= ADJ_MIN_BASE:
            growth *= 1 + max(profit / base, -0.95)
        else:
            skipped += 1
    t0, t1 = av[0][0], av[-1][0]
    inside = [(t, a) for t, a in flows if t0 < t <= t1]
    deposits = sum(a for _, a in inside if a > 0)
    withdrawals = -sum(a for _, a in inside if a < 0)
    check = "unverified"
    if have_pnl:
        tol = max(1000.0, 0.05 * max(abs(total_pnl), abs(mine_total)))
        if abs(total_pnl - mine_total) <= tol:
            check = "ok"      # our ledger accounting and Hyperliquid's profit series agree
    return {"twr": growth - 1, "pnl": total_pnl, "deposits": deposits, "withdrawals": withdrawals,
            "av_start": av[0][1], "check": check}


def compute_wallet_adjusted(wallet: str):
    portfolio = fetch_portfolio(wallet)
    time.sleep(ADJ_REQUEST_PAUSE)
    start_ms = int((time.time() - 31 * 86400) * 1000)
    flows = fetch_flows(wallet, start_ms)
    if portfolio is None or flows is None or "month" not in portfolio:
        return None
    res = {}
    for key, name in (("1d", "day"), ("7d", "week"), ("30d", "month")):
        w = portfolio.get(name)
        res[key] = window_metrics(w["av"], w["pnl"], flows) if w else None
    if res["30d"] is None:
        return None
    m, d, wk = res["30d"], res["1d"], res["7d"]
    flags = []
    cur_av = portfolio["month"]["av"][-1][1]
    if cur_av > 0 and m["deposits"] / cur_av >= BIG_DEPOSIT_FRAC:
        flags.append("big_deposit")
    if m["av_start"] > 0 and m["withdrawals"] / m["av_start"] >= BIG_WITHDRAW_FRAC:
        flags.append("big_withdrawal")
    if m["check"] == "unverified":
        flags.append("unverified")
    return {
        "wallet": wallet.lower(), "version": ADJ_VERSION, "computed_at": pd.Timestamp.utcnow().isoformat(),
        "twr_1d": d["twr"] if d else None, "twr_7d": wk["twr"] if wk else None, "twr_30d": m["twr"],
        "pnl_1d": d["pnl"] if d else None, "pnl_7d": wk["pnl"] if wk else None, "pnl_30d": m["pnl"],
        "deposits_30d": m["deposits"], "withdrawals_30d": m["withdrawals"],
        "net_flow_30d": m["deposits"] - m["withdrawals"], "av_start_30d": m["av_start"],
        "check": m["check"], "flags": ",".join(flags),
    }


def load_adj_cache() -> pd.DataFrame:
    try:
        df = pd.read_csv(ADJ_CACHE_PATH)
        df["wallet"] = df["wallet"].str.lower()
        if "version" not in df.columns:
            return pd.DataFrame(columns=ADJ_COLUMNS)
        return df[df["version"] == ADJ_VERSION].copy()    # rows from older maths are discarded
    except FileNotFoundError:
        return pd.DataFrame(columns=ADJ_COLUMNS)


def refresh_adj_cache(cache: pd.DataFrame, priority_wallets: list, budget: int) -> pd.DataFrame:
    """Compute adjusted stats for wallets with no/old data, highest priority first, within a budget."""
    now = pd.Timestamp.utcnow()
    fresh = {}
    for _, r in cache.iterrows():
        try:
            age_h = (now - pd.to_datetime(r["computed_at"], utc=True)).total_seconds() / 3600
        except Exception:
            age_h = 1e9
        fresh[r["wallet"]] = age_h
    todo = []
    seen = set()
    for w in priority_wallets:
        wl = w.lower()
        if wl in seen:
            continue
        seen.add(wl)
        if fresh.get(wl, 1e9) >= ADJ_REFRESH_HOURS:
            todo.append(wl)
    todo = todo[:budget]
    print(f"Deposit adjustment: {len(todo)} wallet(s) to compute this run (budget {budget}).")
    new_rows = []
    for k, w in enumerate(todo):
        res = compute_wallet_adjusted(w)
        if res:
            new_rows.append(res)
        time.sleep(ADJ_REQUEST_PAUSE)
        if k % 20 == 0:
            print(f"...adjusted {k}/{len(todo)}")
    if new_rows:
        cache = pd.concat([cache[~cache["wallet"].isin([r["wallet"] for r in new_rows])], pd.DataFrame(new_rows)],
                          ignore_index=True)
        cache = cache.reindex(columns=ADJ_COLUMNS)
        cache.to_csv(ADJ_CACHE_PATH, index=False)
    return cache


def apply_adjusted(df: pd.DataFrame, cache: pd.DataFrame) -> pd.DataFrame:
    """
    Overwrite the ROI/PnL columns with deposit-adjusted values (raw leaderboard values are kept
    in raw_* columns). Safe to call twice. Wallets with no adjusted data keep raw numbers and
    are marked 'unadjusted'.
    """
    df = df.copy()
    num_cols = ("day_roi", "week_roi", "month_roi", "day_pnl", "week_pnl", "month_pnl", "account_value", "month_volume")
    for k in num_cols:
        if k in df.columns:
            df[k] = pd.to_numeric(df[k], errors="coerce").fillna(0.0).astype(float)   # ints (e.g. 0) would reject decimals
    for k in ("day_roi", "week_roi", "month_roi", "day_pnl", "month_pnl"):
        if f"raw_{k}" not in df.columns:
            df[f"raw_{k}"] = df[k] if k in df.columns else 0.0
        df[f"raw_{k}"] = pd.to_numeric(df[f"raw_{k}"], errors="coerce").fillna(0.0).astype(float)
    for col in ("net_flow_30d", "deposits_30d", "withdrawals_30d", "check", "flags"):
        df[col] = np.nan if col in ("net_flow_30d", "deposits_30d", "withdrawals_30d") else ""
    lookup = cache.set_index("wallet") if len(cache) else pd.DataFrame()
    for idx, row in df.iterrows():
        w = str(row["wallet"]).lower()
        if len(lookup) and w in lookup.index:
            c = lookup.loc[w]
            if pd.notna(c["twr_30d"]):
                df.loc[idx, "month_roi"] = c["twr_30d"]
                df.loc[idx, "month_pnl"] = c["pnl_30d"]
                if pd.notna(c["twr_7d"]):
                    df.loc[idx, "week_roi"] = c["twr_7d"]
                if pd.notna(c["twr_1d"]):
                    df.loc[idx, "day_roi"] = c["twr_1d"]
                if pd.notna(c["pnl_1d"]):
                    df.loc[idx, "day_pnl"] = c["pnl_1d"]
                for col in ("net_flow_30d", "deposits_30d", "withdrawals_30d"):
                    df.loc[idx, col] = c[col]
                df.loc[idx, "check"] = c["check"]
                df.loc[idx, "flags"] = c["flags"] if isinstance(c["flags"], str) else ""
                continue
        df.loc[idx, "flags"] = "unadjusted"
    return df


def rank_by_adjusted(candidates: pd.DataFrame, cache: pd.DataFrame):
    """Shortlist ranked on deposit-adjusted returns. Returns (shortlist, ready_count)."""
    df = apply_adjusted(candidates, cache)
    ready = df[df["flags"] != "unadjusted"].copy()
    ready = ready[ready["month_roi"] >= MIN_30D_ROI]
    ready["score"] = ready["month_roi"] * 0.6 + ready["week_roi"] * 0.3 + ready["day_roi"] * 0.1
    ready = ready.sort_values("score", ascending=False)
    return ready.head(SHORTLIST_SIZE).copy(), int((df["flags"] != "unadjusted").sum())


LOCKED_SHORTLIST_PATH = "locked_shortlist.csv"
LOCK_REFRESH_HOURS = 48  # how often the tracked wallet set is allowed to change


def get_locked_shortlist(fresh_shortlist: pd.DataFrame, lock: bool = True) -> pd.DataFrame:
    """
    Reuse the same set of tracked wallets for LOCK_REFRESH_HOURS, instead of
    re-deriving a fresh top-N every run. This keeps 'vs 24h ago' comparisons
    meaningful — they reflect the same wallets' real position changes, not
    a different population of wallets qualifying each hour.
    """
    now = pd.Timestamp.utcnow()
    try:
        locked = pd.read_csv(LOCKED_SHORTLIST_PATH)
        locked_at = pd.to_datetime(locked["locked_at"].iloc[0], utc=True)
        age_hours = (now - locked_at).total_seconds() / 3600
        # a lock made with older adjustment maths is stale: rebuild it
        made_with_current_maths = ("adj_version" in locked.columns and int(locked["adj_version"].iloc[0]) == ADJ_VERSION)
        if age_hours < LOCK_REFRESH_HOURS and (made_with_current_maths or not lock):
            print(f"Using locked shortlist from {age_hours:.1f}h ago ({len(locked)} wallets).")
            # re-attach current stats (roi/pnl/volume) for the locked wallets from the fresh pull,
            # so the numbers shown are still up to date even though membership is fixed
            merged = fresh_shortlist[fresh_shortlist["wallet"].isin(locked["wallet"])].copy()
            # any locked wallet that dropped off the fresh leaderboard entirely keeps its last known stats
            missing = locked[~locked["wallet"].isin(merged["wallet"])]
            if not missing.empty:
                merged = pd.concat([merged, missing.drop(columns=["locked_at"], errors="ignore")], ignore_index=True)
            return merged
    except (FileNotFoundError, KeyError, IndexError):
        pass

    if not lock:
        print("Deposit-adjusted data not ready yet: showing raw shortlist, not locking it.")
        return fresh_shortlist
    # time to create a new lock
    print(f"Locking a fresh shortlist ({len(fresh_shortlist)} wallets) for the next {LOCK_REFRESH_HOURS}h.")
    to_save = fresh_shortlist.copy()
    to_save["locked_at"] = now.isoformat()
    to_save["adj_version"] = ADJ_VERSION
    to_save.to_csv(LOCKED_SHORTLIST_PATH, index=False)
    return fresh_shortlist


def update_history(shortlist: pd.DataFrame):
    today = dt.date.today().isoformat()

    try:
        history = pd.read_csv(HISTORY_PATH)
    except FileNotFoundError:
        history = pd.DataFrame(columns=HISTORY_COLUMNS)

    history = history[history["date"] != today]

    new_rows = shortlist.copy()
    new_rows.insert(0, "date", today)
    new_rows = new_rows[HISTORY_COLUMNS]

    history = pd.concat([history, new_rows], ignore_index=True)
    history.to_csv(HISTORY_PATH, index=False)
    return history


def fetch_positions(wallet: str):
    """Get a wallet's current open perp positions from Hyperliquid's official API."""
    try:
        resp = requests.post(
            "https://api.hyperliquid.xyz/info",
            json={"type": "clearinghouseState", "user": wallet},
            headers={"Content-Type": "application/json"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        positions = []
        for p in data.get("assetPositions", []):
            pos = p.get("position", {})
            szi = float(pos.get("szi", 0))
            if szi == 0:
                continue
            leverage_info = pos.get("leverage", {})
            leverage_value = leverage_info.get("value") if isinstance(leverage_info, dict) else leverage_info
            positions.append({
                "coin": pos.get("coin", "?"),
                "side": "LONG" if szi > 0 else "SHORT",
                "size_usd": abs(szi) * float(pos.get("entryPx", 0)),
                "entry_price": float(pos.get("entryPx", 0)),
                "unrealized_pnl": float(pos.get("unrealizedPnl", 0)),
                "leverage": float(leverage_value) if leverage_value is not None else None,
            })
        return positions
    except Exception:
        return []


def positions_summary_html(positions, account_value):
    if not positions:
        return "<span style='color:#999'>no open positions / unavailable</span>"
    positions = sorted(positions, key=lambda p: p["size_usd"], reverse=True)[:3]
    parts = []
    for p in positions:
        color = "#0a7d2c" if p["side"] == "LONG" else "#c0392b"
        pct_of_capital = (p["size_usd"] / account_value * 100) if account_value > 0 else 0
        lev = f", {p['leverage']:.1f}x" if p.get("leverage") else ""
        parts.append(
            f"<span style='color:{color}'>{p['side']} {p['coin']} "
            f"<strong>{pct_of_capital:.0f}% of capital</strong> "
            f"(${p['size_usd']:,.0f} @ ${p['entry_price']:,.4f}{lev})</span>"
        )
    return " · ".join(parts)


COIN_HISTORY_PATH = "coin_exposure_history.csv"
COIN_HISTORY_COLUMNS = ["timestamp", "coin", "long_usd", "short_usd"]


def load_coin_history():
    try:
        df = pd.read_csv(COIN_HISTORY_PATH)
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        return df
    except FileNotFoundError:
        return pd.DataFrame(columns=COIN_HISTORY_COLUMNS)


def find_reference_snapshot(history_df, coin, target_time, tolerance_hours=3):
    """Find the historical row for this coin closest to ~24h before now, within a tolerance window."""
    if history_df.empty:
        return None
    coin_rows = history_df[history_df["coin"] == coin]
    if coin_rows.empty:
        return None
    coin_rows = coin_rows.copy()
    coin_rows["diff_hours"] = (coin_rows["timestamp"] - target_time).abs().dt.total_seconds() / 3600
    best = coin_rows.loc[coin_rows["diff_hours"].idxmin()]
    if best["diff_hours"] > tolerance_hours:
        return None
    return best


def pct_change_label(old_val, new_val, has_reference):
    if not has_reference:
        return "no data yet"
    if old_val == 0:
        if new_val == 0:
            return "—"
        return "🆕 new exposure"
    change = (new_val - old_val) / old_val * 100
    sign = "+" if change >= 0 else ""
    return f"{sign}{change:.0f}%"


def save_coin_history(history_df, dominance_df, now):
    new_rows = []
    for _, r in dominance_df.iterrows():
        new_rows.append({
            "timestamp": now.isoformat(),
            "coin": r["coin"],
            "long_usd": r["long_usd"],
            "short_usd": r["short_usd"],
        })
    new_df = pd.DataFrame(new_rows)
    combined = pd.concat([history_df.drop(columns=["diff_hours"], errors="ignore"), new_df], ignore_index=True)
    # keep only the last 14 days to avoid unbounded growth
    cutoff = now - pd.Timedelta(days=14)
    combined["timestamp"] = pd.to_datetime(combined["timestamp"])
    combined = combined[combined["timestamp"] >= cutoff]
    combined.to_csv(COIN_HISTORY_PATH, index=False)


def fetch_market_oi() -> dict:
    """
    Total Open Interest per coin, market-wide (not just our tracked whales).
    Free, official, no key — but this is TOTAL market size, not a long/short
    split (perpetuals always have equal long/short dollar value by design).
    """
    try:
        resp = requests.post(
            "https://api.hyperliquid.xyz/info",
            json={"type": "metaAndAssetCtxs"},
            headers={"Content-Type": "application/json"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        meta, asset_ctxs = data[0], data[1]
        universe = meta.get("universe", [])
        oi_by_coin = {}
        for u, ctx in zip(universe, asset_ctxs):
            coin = u.get("name")
            oi_raw = ctx.get("openInterest")
            mark_px = ctx.get("markPx")
            if coin and oi_raw is not None and mark_px is not None:
                oi_by_coin[coin] = float(oi_raw) * float(mark_px)
        return oi_by_coin
    except Exception as e:
        print(f"Could not fetch market-wide OI: {e}")
        return {}


def build_coin_dominance(positions_by_wallet: dict) -> pd.DataFrame:
    """Aggregate all tracked whales' positions by coin: how many long/short, net exposure, avg entry, avg leverage."""
    stats = {}
    for wallet, positions in positions_by_wallet.items():
        for p in positions:
            coin = p["coin"]
            if coin not in stats:
                stats[coin] = {
                    "coin": coin, "long_count": 0, "short_count": 0,
                    "long_usd": 0.0, "short_usd": 0.0,
                    "long_entry_weighted_sum": 0.0, "short_entry_weighted_sum": 0.0,
                    "leverage_weighted_sum": 0.0, "leverage_weight_total": 0.0,
                }
            size = p["size_usd"]
            entry = p["entry_price"]
            if p["side"] == "LONG":
                stats[coin]["long_count"] += 1
                stats[coin]["long_usd"] += size
                stats[coin]["long_entry_weighted_sum"] += entry * size
            else:
                stats[coin]["short_count"] += 1
                stats[coin]["short_usd"] += size
                stats[coin]["short_entry_weighted_sum"] += entry * size
            if p.get("leverage"):
                stats[coin]["leverage_weighted_sum"] += p["leverage"] * size
                stats[coin]["leverage_weight_total"] += size

    rows = list(stats.values())
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["total_usd"] = df["long_usd"] + df["short_usd"]
    df["net_usd"] = df["long_usd"] - df["short_usd"]
    df["total_traders"] = df["long_count"] + df["short_count"]
    df["avg_long_entry"] = df.apply(
        lambda r: r["long_entry_weighted_sum"] / r["long_usd"] if r["long_usd"] > 0 else None, axis=1
    )
    df["avg_short_entry"] = df.apply(
        lambda r: r["short_entry_weighted_sum"] / r["short_usd"] if r["short_usd"] > 0 else None, axis=1
    )
    df["avg_leverage"] = df.apply(
        lambda r: r["leverage_weighted_sum"] / r["leverage_weight_total"] if r["leverage_weight_total"] > 0 else None,
        axis=1,
    )
    df["long_pct"] = df.apply(lambda r: r["long_usd"] / r["total_usd"] * 100 if r["total_usd"] > 0 else 0, axis=1)
    df["short_pct"] = df.apply(lambda r: r["short_usd"] / r["total_usd"] * 100 if r["total_usd"] > 0 else 0, axis=1)
    df = df.sort_values("total_usd", ascending=False)
    return df


def coin_dominance_html(df: pd.DataFrame, history_df, now, market_oi: dict = None, top_n=15) -> str:
    if df.empty:
        return "<p>No position data available.</p>"
    market_oi = market_oi or {}
    target_time = now - pd.Timedelta(hours=12)
    rows = ""
    for _, r in df.head(top_n).iterrows():
        ref = find_reference_snapshot(history_df, r["coin"], target_time)
        has_ref = ref is not None
        long_change = pct_change_label(ref["long_usd"] if has_ref else None, r["long_usd"], has_ref)
        short_change = pct_change_label(ref["short_usd"] if has_ref else None, r["short_usd"], has_ref)

        net_color = "#0a7d2c" if r["net_usd"] > 0 else "#c0392b"
        net_label = "net LONG" if r["net_usd"] > 0 else "net SHORT"
        long_avg = f"${r['avg_long_entry']:,.4f}" if pd.notna(r["avg_long_entry"]) else "—"
        short_avg = f"${r['avg_short_entry']:,.4f}" if pd.notna(r["avg_short_entry"]) else "—"
        avg_lev = f"{r['avg_leverage']:.1f}x" if pd.notna(r["avg_leverage"]) else "—"
        ratio_label = f"{r['long_pct']:.0f}% long / {r['short_pct']:.0f}% short"

        coin_oi = market_oi.get(r["coin"])
        oi_label = f"${coin_oi:,.0f}" if coin_oi is not None else "—"
        our_share = f" ({r['total_usd']/coin_oi*100:.1f}% of it)" if coin_oi and coin_oi > 0 else ""

        rows += f"""
        <tr>
            <td><strong>{r['coin']}</strong></td>
            <td>{r['total_traders']} tracked whale(s)</td>
            <td>${r['long_usd']:,.0f} ({r['long_count']}) <span style="color:#666">{long_change} vs 12h ago</span></td>
            <td>${r['short_usd']:,.0f} ({r['short_count']}) <span style="color:#666">{short_change} vs 12h ago</span></td>
            <td style="color:{net_color}"><strong>${abs(r['net_usd']):,.0f} {net_label}</strong><br><span style="color:#666; font-weight:normal;">{ratio_label}</span></td>
            <td>{long_avg}</td>
            <td>{short_avg}</td>
            <td>{avg_lev}</td>
            <td>{oi_label}<span style="color:#999">{our_share}</span></td>
        </tr>
        """
    return f"""
    <table>
        <thead><tr><th>Coin</th><th>Whales holding it</th><th>Long exposure</th><th>Short exposure</th><th>Net positioning</th><th>Avg Long Entry</th><th>Avg Short Entry</th><th>Avg Leverage</th><th>Market OI (whole market)</th></tr></thead>
        <tbody>{rows}</tbody>
    </table>
    """


def roi_cell(w, key):
    """Deposit-adjusted ROI, with the raw leaderboard figure underneath when it differs."""
    adj = float(w[key]) * 100
    raw_val = w.get(f"raw_{key}")
    txt = f"{adj:.1f}%"
    try:
        raw = float(raw_val) * 100
        if abs(raw - adj) >= 1:
            txt += f"<br><span class='raw'>raw {raw:.1f}%</span>"
    except (TypeError, ValueError):
        pass
    return txt


def _money(x):
    sign = "+" if x >= 0 else "-"
    x = abs(x)
    if x >= 1e6:
        return f"{sign}${x/1e6:.2f}M"
    if x >= 1e3:
        return f"{sign}${x/1e3:.0f}k"
    return f"{sign}${x:.0f}"


def flows_cell(w):
    """Net deposits over 30 days plus warning flags."""
    flags = str(w.get("flags", "") or "")
    if "unadjusted" in flags:
        return "<span class='raw'>&#9203; not adjusted yet</span>"
    parts = []
    net = w.get("net_flow_30d")
    try:
        net = float(net)
        parts.append(_money(net))
    except (TypeError, ValueError):
        parts.append("n/a")
    if "big_deposit" in flags:
        parts.append("<span class='warn'>&#9888; big deposit</span>")
    if "big_withdrawal" in flags:
        parts.append("<span class='warn'>&#9888; big withdrawal</span>")
    if "unverified" in flags:
        parts.append("<span class='raw'>? unverified</span>")
    return "<br>".join(parts)


TABLE_HEAD = ("<thead><tr><th>Wallet</th><th>Account Value</th><th>Account Leverage</th><th>24h ROI</th><th>7D ROI</th>"
              "<th>30D ROI</th><th>Net deposits 30D</th><th>30D Volume</th><th>Current Positions (top 3)</th></tr></thead>")


def build_html_report(shortlist: pd.DataFrame, leaderboard_rows=None, adj_cache=None) -> str:
    today = dt.date.today().isoformat()

    quality = shortlist.head(QUALITY_TIER_SIZE)
    active = shortlist.sort_values("day_pnl", ascending=False).head(QUALITY_TIER_SIZE)

    pinned = find_pinned_in_leaderboard(leaderboard_rows or [])
    pinned_df = pd.DataFrame(list(pinned.values())) if pinned else pd.DataFrame()
    if not pinned_df.empty and adj_cache is not None:
        pinned_df = apply_adjusted(pinned_df, adj_cache)

    wallets_to_check = list(pd.concat([quality["wallet"], active["wallet"]]).unique())
    for addr in pinned.keys():
        if addr not in wallets_to_check:
            wallets_to_check.append(addr)

    print(f"Fetching live positions for {len(wallets_to_check)} wallets...")
    positions_by_wallet = {}
    for w in wallets_to_check:
        positions_by_wallet[w] = fetch_positions(w)
        time.sleep(0.15)

    dominance_df = build_coin_dominance(positions_by_wallet)
    now = pd.Timestamp.utcnow()
    coin_history_df = load_coin_history()
    market_oi = fetch_market_oi()
    dominance_html = coin_dominance_html(dominance_df, coin_history_df, now, market_oi=market_oi)
    save_coin_history(coin_history_df, dominance_df, now)

    def table_rows(df, show_label=False):
        rows = ""
        for _, w in df.iterrows():
            wallet = w["wallet"]
            short_addr = wallet[:6] + "..." + wallet[-4:]
            explorer_url = f"https://hyperdash.info/trader/{wallet}"
            positions = positions_by_wallet.get(wallet, [])
            positions_html = positions_summary_html(positions, w["account_value"])

            total_position_usd = sum(p["size_usd"] for p in positions)
            account_leverage = total_position_usd / w["account_value"] if w["account_value"] > 0 else 0
            leverage_label = f"{account_leverage:.1f}x" if positions else "—"

            label_html = ""
            if show_label and w.get("label"):
                label_html = f"<span style='background:#fff3cd; color:#856404; padding:1px 6px; border-radius:3px; font-size:0.8em; margin-left:4px;'>🏷️ {w['label']}</span>"

            nol = w.get("not_on_leaderboard")
            if isinstance(nol, (bool, np.bool_)) and bool(nol):   # a missing value (NaN) must not count as True
                rows += f"""
                <tr>
                    <td><a href="{explorer_url}" target="_blank">{short_addr}</a>{label_html}</td>
                    <td colspan="7" style="color:#999;">not on current leaderboard — showing live positions only</td>
                    <td>{positions_html}</td>
                </tr>
                """
                continue

            rows += f"""
            <tr>
                <td><a href="{explorer_url}" target="_blank">{short_addr}</a>{label_html}</td>
                <td>${w['account_value']:,.0f}</td>
                <td>{leverage_label}</td>
                <td>{roi_cell(w, 'day_roi')}</td>
                <td>{roi_cell(w, 'week_roi')}</td>
                <td>{roi_cell(w, 'month_roi')}</td>
                <td>{flows_cell(w)}</td>
                <td>${w['month_volume']:,.0f}</td>
                <td>{positions_html}</td>
            </tr>
            """
        return rows

    quality_html = table_rows(quality)
    active_html = table_rows(active)
    pinned_html = table_rows(pinned_df, show_label=True) if not pinned_df.empty else ""

    html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Hyperliquid Whale Tracker</title>
    <style>
        body {{ font-family: -apple-system, Arial, sans-serif; max-width: 1300px; margin: 20px auto; padding: 0 15px; }}
        table {{ border-collapse: collapse; width: 100%; margin-top: 10px; font-size: 0.85em; }}
        th, td {{ border: 1px solid #ddd; padding: 6px 10px; text-align: left; }}
        th {{ background: #f5f5f5; }}
        .updated {{ color: #666; font-size: 0.9em; }}
        h2 {{ margin-top: 30px; }}
        a {{ color: #1a73e8; text-decoration: none; }}
        a:hover {{ text-decoration: underline; }}
        nav {{ margin-bottom: 20px; }}
        nav a {{ margin-right: 15px; }}
        .raw {{ color: #999; font-size: 0.8em; }}
        .warn {{ color: #b45f06; font-weight: bold; font-size: 0.85em; }}
    </style>
</head>
<body>
    <nav><strong>Hyperliquid Whales</strong> | <a href="stocks.html">TradFi (Hyperliquid)</a> | <a href="robinhood.html">Robinhood Chain</a></nav>
    <h1>Hyperliquid Whale Tracker</h1>
    <p class="updated">Last updated: {today}</p>

    <h2>📊 Coin Dominance (aggregated across all tracked whales)</h2>
    {dominance_html}

    {"<h2>📌 Pinned Whales (manually tracked)</h2><table>" + TABLE_HEAD + "<tbody>" + pinned_html + "</tbody></table>" if pinned_html else ""}

    <h2>🏆 Quality Whales (top {QUALITY_TIER_SIZE} by blended score)</h2>
    <table>
        {TABLE_HEAD}
        <tbody>{quality_html}</tbody>
    </table>

    <h2>🔥 Active Whales (top {QUALITY_TIER_SIZE} by today's PnL, within shortlist)</h2>
    <table>
        {TABLE_HEAD}
        <tbody>{active_html}</tbody>
    </table>

    <p style="color:#555; font-size:0.85em; margin-top:20px;">
        ROI figures are <strong>deposit-adjusted</strong> (time-weighted return: money deposited or withdrawn is removed, the raw leaderboard figure is shown in grey when it differs). Net deposits = deposits minus withdrawals over 30 days. Shortlist criteria: account value ≥ ${MIN_ACCOUNT_VALUE:,.0f}, 30D ROI ≥ {MIN_30D_ROI*100:.0f}%,
        30D volume ≥ ${MIN_30D_VOLUME:,.0f}. Score = 0.6×30D ROI + 0.3×7D ROI + 0.1×24h ROI (early formula, will refine with backtesting).
        Click a wallet to view its full history on Hyperdash. Leverage/entry prices are size-weighted averages across tracked whales.
        This tracks public on-chain positioning only — not financial advice, and past performance doesn't guarantee future results.
    </p>
</body>
</html>
"""
    return html


def main():
    print("Fetching Hyperliquid leaderboard...")
    rows = fetch_leaderboard()
    print(f"Got {len(rows)} total wallets.")

    candidates = build_shortlist(rows, limit=ADJ_CANDIDATES)
    print(f"Candidates after raw filtering: {len(candidates)} wallets.")

    if len(candidates) == 0:
        print("No wallets passed the filters — check thresholds.")
        return

    # ---- deposit adjustment: refresh cached stats, most important wallets first
    try:
        locked_now = pd.read_csv(LOCKED_SHORTLIST_PATH)["wallet"].tolist()
    except (FileNotFoundError, KeyError):
        locked_now = []
    priority = list(PINNED_WALLETS.keys()) + locked_now + candidates["wallet"].tolist()
    adj_cache = refresh_adj_cache(load_adj_cache(), priority, ADJ_PER_RUN_BUDGET)

    fresh_shortlist, ready = rank_by_adjusted(candidates, adj_cache)
    print(f"Deposit-adjusted data ready for {ready} of {len(candidates)} candidates.")
    if ready >= ADJ_MIN_READY and len(fresh_shortlist) > 0:
        shortlist = get_locked_shortlist(fresh_shortlist, lock=True)
    else:
        # cold start: fall back to the raw ranking (not locked) until enough wallets are adjusted
        fresh_shortlist = candidates.head(SHORTLIST_SIZE).copy()
        shortlist = get_locked_shortlist(fresh_shortlist, lock=False)
    shortlist = apply_adjusted(shortlist, adj_cache)
    print(f"Tracking {len(shortlist)} wallets this run.")

    update_history(shortlist)
    print(f"Updated {HISTORY_PATH}")


    html = build_html_report(shortlist, rows, adj_cache)
    os.makedirs("docs", exist_ok=True)
    with open("docs/index.html", "w") as f:
        f.write(html)
    print("Wrote docs/index.html")


if __name__ == "__main__":
    main()
