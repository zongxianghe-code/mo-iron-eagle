#!/usr/bin/env python3
"""Per-side take-profit watcher for the MO position (same math as index.html sideTpStatus()).

Run right after tools/update_quotes.py (or on its own). Reads:
  - positions : index.html POSITION (via snapshot_close.load_page_data; single source, no copy)
  - marks     : quotes.json (same mark rule as the page's markOf: last, else mid, else bid/ask)
Writes (both local run artifacts, git-ignored):
  - side_alert.json        latest per-side status
  - side_alert_state.json  which sides were already alerted for the current leg set

Sides are by option type (all puts = put side, all calls = call side).
A side is MET when floating P&L (all its open legs, mark vs entry, x mult, before fees)
>= SIDE_TP x that side's opening net credit.  credit <= 0 -> 'na' (never alerts);
missing marks -> 'missing' (never alerts, state untouched).

NEW-alert rule: new = side is met AND was not already alerted for this exact leg set.
Re-arm: pct drops below SIDE_TP - HYST (5 pct points of credit), or the side's legs change.

Last stdout line (machine readable):
  SIDE_ALERT new=<put|call|put,call|none> met=<put|call|put,call|none> asOf=<quotes asOf> thr=65% put=<pct%|na|missing|-> call=<...>
new != none  <=>  「新触发，需要提醒」.
Exit code is 0 either way (use stdout).
"""
from __future__ import annotations
import argparse, hashlib, json, sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import snapshot_close as sc  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
TZ = ZoneInfo("Asia/Shanghai")
SIDE_TP = 0.65   # keep equal to `const SIDE_TP` in index.html
HYST = 0.05      # re-arm once pct < SIDE_TP - HYST
EPS = 1e-9
NAMES = {"P": "put", "C": "call"}


def side_status(page: dict, quotes: dict) -> dict:
    pos = page["POSITION"]
    mult = pos.get("mult") or 100
    chain = sc.chain_for_position(quotes, pos)
    out = {}
    for cp in ("P", "C"):
        legs = [L for L in pos.get("legs", []) if L.get("cp") == cp]
        if not legs:
            continue
        credit = floating = 0.0
        missing = []
        for L in legs:
            qty = L.get("qty") or 1
            credit += (1 if L["side"] == "short" else -1) * L["entry"] * qty
            mk = sc.mark_of(chain.get(f"{cp}{L['strike']}"))
            if mk is None:
                missing.append(f"{cp}{L['strike']}")
                continue
            floating += (L["entry"] - mk if L["side"] == "short" else mk - L["entry"]) * qty
        sig = hashlib.sha1(json.dumps(
            [pos.get("code"), sorted((L["side"], L["strike"], L.get("qty") or 1, L["entry"]) for L in legs)],
            separators=(",", ":")).encode()).hexdigest()[:12]
        st = {"legs": [f"{L['side']}{cp}{L['strike']}x{L.get('qty') or 1}@{L['entry']}" for L in legs],
              "sig": sig, "creditPts": round(credit, 4), "credit": round(credit * mult, 2),
              "missing": missing}
        if not credit > 0:
            st.update(state="na", floating=None, pct=None, target=None, met=False)
        elif missing:
            st.update(state="missing", floating=None, pct=None, target=None, met=False)
        else:
            st.update(state="ok", floating=round(floating * mult, 2), pct=round(floating / credit, 6),
                      target=round(SIDE_TP * credit * mult, 2),
                      met=floating >= SIDE_TP * credit - EPS)
        out[NAMES[cp]] = st
    return out


def apply_state(sides: dict, state: dict, now_s: str) -> tuple[list, dict]:
    """Return (newly_met_sides, new_state). State per side: {sig, alerted, alertedAt, pctAtAlert}."""
    new, ns = [], {}
    for name, st in sides.items():
        prev = state.get(name) or {}
        rec = {"sig": st["sig"], "alerted": bool(prev.get("alerted")),
               "alertedAt": prev.get("alertedAt"), "pctAtAlert": prev.get("pctAtAlert")}
        if prev.get("sig") != st["sig"]:                      # legs changed -> fresh start
            rec.update(alerted=False, alertedAt=None, pctAtAlert=None)
        if st["state"] == "na":
            rec.update(alerted=False, alertedAt=None, pctAtAlert=None)
        elif st["state"] == "ok":
            if st["met"] and not rec["alerted"]:
                rec.update(alerted=True, alertedAt=now_s, pctAtAlert=st["pct"])
                new.append(name)
            elif rec["alerted"] and st["pct"] < SIDE_TP - HYST - EPS:
                rec.update(alerted=False, alertedAt=None, pctAtAlert=None)
        # 'missing': leave alerted flag as is
        ns[name] = rec
    return new, ns


def fmt_pct(st: dict | None) -> str:
    if not st:
        return "-"
    if st["state"] in ("na", "missing"):
        return st["state"]
    return f"{st['pct'] * 100:.1f}%"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", default=str(ROOT / "index.html"))
    ap.add_argument("--quotes", default=str(ROOT / "quotes.json"))
    ap.add_argument("--out", default=str(ROOT / "side_alert.json"))
    ap.add_argument("--state", default=str(ROOT / "side_alert_state.json"))
    ap.add_argument("--dry-run", action="store_true", help="do not write state/json files")
    a = ap.parse_args()

    page = sc.load_page_data(Path(a.index))
    quotes = json.loads(Path(a.quotes).read_text(encoding="utf-8"))
    sides = side_status(page, quotes)
    sp = Path(a.state)
    try:
        state = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else {}
    except Exception:  # noqa: BLE001
        state = {}
    now_s = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    new, ns = apply_state(sides, state, now_s)
    met = [n for n, s in sides.items() if s["met"]]
    as_of = quotes.get("asOf") or ""
    payload = {"asOf": as_of, "checkedAt": now_s + " Asia/Shanghai", "threshold": SIDE_TP, "hysteresis": HYST,
               "code": page["POSITION"].get("code"), "new": new, "met": met,
               "sides": {n: {k: s[k] for k in ("state", "credit", "floating", "pct", "target", "met", "missing", "legs")}
                         for n, s in sides.items()}}
    if not a.dry_run:
        Path(a.out).write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        sp.write_text(json.dumps(ns, ensure_ascii=False, indent=1), encoding="utf-8")
    j = lambda xs: ",".join(xs) if xs else "none"  # noqa: E731
    print(f"SIDE_ALERT new={j(new)} met={j(met)} asOf={as_of.replace(' ', '_')} thr={SIDE_TP * 100:.0f}% "
          f"put={fmt_pct(sides.get('put'))} call={fmt_pct(sides.get('call'))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
