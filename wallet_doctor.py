"""
Diagnostic for one wallet: lists every deposit/withdrawal/transfer event Hyperliquid reports
for the last 31 days, how the tracker counts each one, and the account-value and profit
series it compares against. Usage: python wallet_doctor.py 0xWALLET
"""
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
    by_type = defaultdict(lambda: [0, 0.0])
    for ev in raw:
        d = ev.get("delta", {})
        k = d.get("type", "?")
        amt = W._f(d.get("usdc") or d.get("usdcValue") or d.get("amount"))
        by_type[k][0] += 1
        by_type[k][1] += amt
    for k, (n, total) in sorted(by_type.items(), key=lambda x: -abs(x[1][1])):
        print(f"  {k:<22} events={n:<5} sum={total:>16,.2f}")

    print("\n--- 25 biggest events (time, type, amount, from -> to)")
    def size(ev):
        d = ev.get("delta", {})
        return abs(W._f(d.get("usdc") or d.get("usdcValue") or d.get("amount")))
    for ev in sorted(raw, key=size, reverse=True)[:25]:
        d = ev.get("delta", {})
        amt = d.get("usdc") or d.get("usdcValue") or d.get("amount")
        extra = ""
        if d.get("type") in ("internalTransfer", "subAccountTransfer", "spotTransfer"):
            extra = f"  {str(d.get('user'))[:10]} -> {str(d.get('destination'))[:10]}"
        if d.get("type") == "accountClassTransfer":
            extra = f"  toPerp={d.get('toPerp')}"
        print(f"  {fmt_t(ev['time'])}  {d.get('type', '?'):<22} {str(amt):>16}{extra}")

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
