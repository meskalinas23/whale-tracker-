"""
Diagnostic for one wallet: lists every deposit/withdrawal/transfer event Hyperliquid reports
for the last 31 days, how the tracker counts each one, and the account-value and profit
series it compares against. Usage: python wallet_doctor.py 0xWALLET
"""
import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone

import whale_tracker as W


def fmt_t(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def main(wallet: str):
    wallet = wallet.lower()
    start_ms = int((time.time() - 31 * 86400) * 1000)
    print(f"=== Wallet {wallet}")

    raw = W.hl_post({"type": "userNonFundingLedgerUpdates", "user": wallet, "startTime": start_ms})
    if not isinstance(raw, list):
        print("Ledger lookup FAILED:", raw)
        return
    print(f"\n--- Ledger: {len(raw)} events in last 31 days")

    def value_of(d):
        for key in ("usdcValue", "usdc", "amount"):
            if d.get(key) not in (None, ""):
                return abs(W._f(d.get(key)))
        return 0.0

    def direction(d):
        user, dest = str(d.get("user", "")).lower(), str(d.get("destination", "")).lower()
        if dest == wallet and user != wallet:
            return "IN"
        if user == wallet and dest != wallet:
            return "OUT"
        return "-"

    agg = defaultdict(lambda: [0, 0.0, 0.0])   # (type, direction, token) -> events, value($), raw amount
    for ev in raw:
        d = ev.get("delta", {})
        key = (d.get("type", "?"), direction(d), str(d.get("token", "")))
        agg[key][0] += 1
        agg[key][1] += value_of(d)
        agg[key][2] += abs(W._f(d.get("amount")))
    print("  type                   dir  token         events    value($)         token amount")
    for (k, dr, tok), (n, val, amt) in sorted(agg.items(), key=lambda x: -x[1][1]):
        print(f"  {k:<22} {dr:<4} {tok[:12]:<12} {n:>7} {val:>14,.0f} {amt:>16,.2f}")

    print("\n--- raw example of each event type (first 2)")
    shown = defaultdict(int)
    for ev in raw:
        k = ev.get("delta", {}).get("type", "?")
        if shown[k] < 2:
            shown[k] += 1
            print(f"  {k}: {json.dumps(ev.get('delta'))[:400]}")

    print("\n--- 20 biggest events (time, type, direction, token, value)")
    for ev in sorted(raw, key=lambda e: value_of(e.get("delta", {})), reverse=True)[:20]:
        d = ev.get("delta", {})
        print(f"  {fmt_t(ev['time'])}  {d.get('type', '?'):<20} {direction(d):<4} {str(d.get('token', ''))[:10]:<10} {value_of(d):>14,.0f}  {str(d.get('user', ''))[:10]} -> {str(d.get('destination', ''))[:10]}")

    flows = W.fetch_flows(wallet, start_ms) or []
    dep = sum(a for _, a in flows if a > 0)
    wd = -sum(a for _, a in flows if a < 0)
    print(f"\n--- Counted by the tracker: deposits ${dep:,.0f}, withdrawals ${wd:,.0f}, net ${dep - wd:,.0f}")

    pf = W.fetch_portfolio(wallet)
    if not pf:
        print("Portfolio lookup FAILED")
        return
    for name in ("month", "perpMonth"):
        w = pf.get(name)
        if not w or len(w["av"]) < 2:
            continue
        av, pnl = w["av"], w["pnl"]
        print(f"\n--- Window '{name}': {len(av)} samples, {fmt_t(av[0][0])} -> {fmt_t(av[-1][0])}")
        print(f"  account value: start ${av[0][1]:,.0f}  end ${av[-1][1]:,.0f}  change ${av[-1][1] - av[0][1]:,.0f}")
        if len(pnl) >= 2:
            print(f"  Hyperliquid profit series: start ${pnl[0][1]:,.0f}  end ${pnl[-1][1]:,.0f}  change ${pnl[-1][1] - pnl[0][1]:,.0f}")
        m = W.window_metrics(av, pnl, flows)
        if m:
            print(f"  tracker result: return {m['twr'] * 100:.1f}%  profit ${m['pnl']:,.0f}  check={m['check']}")
    print("\nPaste everything above back to Claude.")


if __name__ == "__main__":
    W.ADJ_REQUEST_PAUSE = 1.0
    main(sys.argv[1])
