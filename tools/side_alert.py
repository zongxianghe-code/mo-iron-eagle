#!/usr/bin/env python3
"""Per-pair take-profit watcher for the MO position (same math as index.html sideTpPairs()).

Run right after tools/update_quotes.py (or on its own). Reads:
  - positions : index.html POSITION (via snapshot_close.load_page_data; single source, no copy)
  - marks     : quotes.json (same mark rule as the page's markOf: last, else mid, else bid/ask)
Writes (both local run artifacts, git-ignored):
  - side_alert.json        latest per-pair status + leftover legs
  - side_alert_state.json  which pairs were already alerted for the current leg set of that pair

Pairing (keep identical to index.html):
  - Same option type (P with P, C with C), one short + one long.
  - Credit wings only: Put  K_short = K_long + 400; Call K_long = K_short + 400.
    A 400-wide debit wing is not paired.
  - Each lot is in at most one pair. Multiple legs at the same strike are matched
    in POSITION.legs order. A short strike maps to exactly one long-strike target,
    so there is no strike-level ambiguity.
  - Unpaired legs are listed as leftover and never generate a SIDE_TP alert
    (no defined 400-wing credit).

A pair is MET when floating P&L of its two legs (mark vs entry, x mult, before fees)
>= SIDE_TP x that pair's opening net credit. credit <= 0 -> 'na' (never alerts);
missing marks -> 'missing' (never alerts, state untouched).

Pair id is stable: {cp}{K_short}-{cp}{K_long}, e.g. P5900-P5500, C6000-C6400.

NEW-alert rule: new = pair is met AND was not already alerted for this exact
(leg set + entries + qty) of the pair.
Re-arm: pct drops below SIDE_TP - HYST (5 percentage points of credit, i.e. 75%
when SIDE_TP is 80%), or the pair's legs change (including a fill that alters
qty/entry). A disappeared pair is dropped from state.
If SIDE_TP itself changes, all alerted flags are cleared so a pair can fire a
NEW alert the first time it reaches the new threshold. Changing the threshold
does not invent an alert for a pair that is still below it.

Last stdout line (machine readable), always starts with SIDE_ALERT:
  SIDE_ALERT new=<id,id|none> met=<id,id|none> asOf=<quotes asOf, spaces as _> thr=80% <id>=<pct%|na|missing> ... leftover=<P6100,P5200|none>
new != none  <=>  「新触发，需要提醒」 (alert once per id listed in new).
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
SIDE_TP = 0.80   # keep equal to `const SIDE_TP` in index.html
SIDE_TP_WIDTH = 400
HYST = 0.05      # re-arm once pct < SIDE_TP - HYST (75% when threshold is 80%)
EPS = 1e-9


def target_long_strike(cp: str, k_short: int) -> int:
    return int(k_short) - SIDE_TP_WIDTH if cp == "P" else int(k_short) + SIDE_TP_WIDTH


def pair_id(cp: str, k_short: int, k_long: int) -> str:
    return f"{cp}{int(k_short)}-{cp}{int(k_long)}"


def _cp_key(cp: str) -> int:
    return 0 if cp == "P" else 1


def form_pairs(legs: list) -> tuple[list, list]:
    """Return (pairs, leftover) from open POSITION.legs. Each pair: id, cp, kShort, kLong, shorts, longs.
    shorts/longs are lists of {leg, qty} (qty may be a partial of the original leg).
    leftover is a list of {leg, qty}.
    """
    long_avail = [
        {"leg": L, "i": i, "left": L.get("qty") or 1}
        for i, L in enumerate(legs)
        if L.get("side") == "long"
    ]
    shorts = [
        {"leg": L, "i": i}
        for i, L in enumerate(legs)
        if L.get("side") == "short"
    ]
    shorts.sort(key=lambda x: (_cp_key(x["leg"]["cp"]), int(x["leg"]["strike"]), x["i"]))
    grouped: dict[str, dict] = {}
    leftover: list[dict] = []
    for s in shorts:
        left = s["leg"].get("qty") or 1
        want = target_long_strike(s["leg"]["cp"], s["leg"]["strike"])
        for t in long_avail:
            if left <= 0:
                break
            if t["leg"]["cp"] != s["leg"]["cp"] or int(t["leg"]["strike"]) != want or t["left"] <= 0:
                continue
            take = min(left, t["left"])
            pid = pair_id(s["leg"]["cp"], s["leg"]["strike"], t["leg"]["strike"])
            if pid not in grouped:
                grouped[pid] = {
                    "id": pid,
                    "cp": s["leg"]["cp"],
                    "kShort": int(s["leg"]["strike"]),
                    "kLong": int(t["leg"]["strike"]),
                    "shorts": [],
                    "longs": [],
                }
            grouped[pid]["shorts"].append({"leg": s["leg"], "qty": take})
            grouped[pid]["longs"].append({"leg": t["leg"], "qty": take})
            t["left"] -= take
            left -= take
        if left > 0:
            leftover.append({"leg": s["leg"], "qty": left})
    for t in long_avail:
        if t["left"] > 0:
            leftover.append({"leg": t["leg"], "qty": t["left"]})
    leftover.sort(key=lambda x: (
        _cp_key(x["leg"]["cp"]),
        0 if x["leg"]["side"] == "short" else 1,
        int(x["leg"]["strike"]),
    ))
    pairs = sorted(grouped.values(), key=lambda p: (_cp_key(p["cp"]), p["kShort"]))
    return pairs, leftover


def _leg_sig_parts(items: list) -> list:
    return sorted(
        (it["leg"]["side"], it["leg"]["cp"], int(it["leg"]["strike"]), it["qty"], it["leg"]["entry"])
        for it in items
    )


def _fmt_leg(it: dict) -> str:
    L, q = it["leg"], it["qty"]
    return f"{L['side']}{L['cp']}{int(L['strike'])}x{q}@{L['entry']}"


def pair_status(page: dict, quotes: dict) -> tuple[dict, list]:
    """Return ({pair_id: status}, leftover_status_list)."""
    pos = page["POSITION"]
    mult = pos.get("mult") or 100
    chain = sc.chain_for_position(quotes, pos)
    pairs, leftover_raw = form_pairs(pos.get("legs") or [])
    out: dict[str, dict] = {}
    for P in pairs:
        credit = floating = 0.0
        missing: list[str] = []
        qty = 0
        for sign_short, items in ((True, P["shorts"]), (False, P["longs"])):
            for it in items:
                L, q = it["leg"], it["qty"]
                qty += q if sign_short else 0
                credit += (1 if sign_short else -1) * L["entry"] * q
                mk = sc.mark_of(chain.get(f"{L['cp']}{L['strike']}"))
                if mk is None:
                    missing.append(f"{L['cp']}{L['strike']}")
                    continue
                floating += (L["entry"] - mk if sign_short else mk - L["entry"]) * q
        missing = list(dict.fromkeys(missing))
        sig = hashlib.sha1(json.dumps(
            [pos.get("code"), _leg_sig_parts(P["shorts"] + P["longs"])],
            separators=(",", ":")).encode()).hexdigest()[:12]
        st = {
            "id": P["id"],
            "name": f"空 {P['cp']}{P['kShort']} + 多 {P['cp']}{P['kLong']}",
            "legs": [_fmt_leg(it) for it in P["shorts"] + P["longs"]],
            "sig": sig,
            "qty": qty,
            "creditPts": round(credit, 4),
            "credit": round(credit * mult, 2),
            "missing": missing,
        }
        if not credit > 0:
            st.update(state="na", floating=None, pct=None, target=None, met=False)
        elif missing:
            st.update(state="missing", floating=None, pct=None, target=None, met=False)
        else:
            st.update(
                state="ok",
                floating=round(floating * mult, 2),
                pct=round(floating / credit, 6),
                target=round(SIDE_TP * credit * mult, 2),
                met=floating >= SIDE_TP * credit - EPS,
            )
        out[P["id"]] = st
    leftover = []
    for it in leftover_raw:
        L, q = it["leg"], it["qty"]
        mk = sc.mark_of(chain.get(f"{L['cp']}{L['strike']}"))
        pnl = None if mk is None else round(
            (L["entry"] - mk if L["side"] == "short" else mk - L["entry"]) * q * mult, 2
        )
        leftover.append({
            "leg": f"{L['side']}{L['cp']}{int(L['strike'])}x{q}@{L['entry']}",
            "id": f"{L['cp']}{int(L['strike'])}",
            "side": L["side"],
            "cp": L["cp"],
            "strike": int(L["strike"]),
            "qty": q,
            "entry": L["entry"],
            "mark": mk,
            "floating": pnl,
        })
    return out, leftover


def load_state(path: Path) -> dict:
    """Load {threshold, hysteresis, pairs}. Accepts the older flat {pair_id: rec} file."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:  # noqa: BLE001
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    if isinstance(raw.get("pairs"), dict):
        return {
            "threshold": raw.get("threshold"),
            "hysteresis": raw.get("hysteresis"),
            "pairs": raw["pairs"],
        }
    pairs = {k: v for k, v in raw.items() if isinstance(v, dict) and ("sig" in v or "alerted" in v)}
    return {"threshold": raw.get("threshold"), "hysteresis": raw.get("hysteresis"), "pairs": pairs}


def apply_state(pairs: dict, state: dict, now_s: str) -> tuple[list, dict]:
    """Return (newly_met_ids, wrapped state).

    State file shape: {threshold, hysteresis, pairs: {id: {sig, alerted, alertedAt, pctAtAlert}}}.
    If the stored threshold differs from the current SIDE_TP, every alerted flag is
    cleared first — a pair previously notified at 65% can fire again at 80%.
    This does not invent a new alert unless the pair is already at the new threshold.
    """
    prev_all = dict(state.get("pairs") or {})
    if state.get("threshold") != SIDE_TP:
        for k, v in list(prev_all.items()):
            if isinstance(v, dict):
                prev_all[k] = {**v, "alerted": False, "alertedAt": None, "pctAtAlert": None}
    new, ns = [], {}
    for name, st in pairs.items():
        prev = prev_all.get(name) or {}
        rec = {
            "sig": st["sig"],
            "alerted": bool(prev.get("alerted")),
            "alertedAt": prev.get("alertedAt"),
            "pctAtAlert": prev.get("pctAtAlert"),
        }
        if prev.get("sig") != st["sig"]:
            rec.update(alerted=False, alertedAt=None, pctAtAlert=None)
        if st["state"] == "na":
            rec.update(alerted=False, alertedAt=None, pctAtAlert=None)
        elif st["state"] == "ok":
            if st["met"] and not rec["alerted"]:
                rec.update(alerted=True, alertedAt=now_s, pctAtAlert=st["pct"])
                new.append(name)
            elif rec["alerted"] and st["pct"] is not None and st["pct"] < SIDE_TP - HYST - EPS:
                rec.update(alerted=False, alertedAt=None, pctAtAlert=None)
        ns[name] = rec
    return new, {"threshold": SIDE_TP, "hysteresis": HYST, "pairs": ns}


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
    pairs, leftover = pair_status(page, quotes)
    sp = Path(a.state)
    state = load_state(sp)
    now_s = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    new, ns = apply_state(pairs, state, now_s)
    met = [pid for pid, st in pairs.items() if st["met"]]
    as_of = quotes.get("asOf") or ""
    payload = {
        "asOf": as_of,
        "checkedAt": now_s + " Asia/Shanghai",
        "threshold": SIDE_TP,
        "width": SIDE_TP_WIDTH,
        "hysteresis": HYST,
        "code": page["POSITION"].get("code"),
        "new": new,
        "met": met,
        "pairs": {
            pid: {k: st[k] for k in ("id", "name", "state", "credit", "floating", "pct", "target", "met", "missing", "legs", "qty")}
            for pid, st in pairs.items()
        },
        "leftover": leftover,
    }
    if not a.dry_run:
        Path(a.out).write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        sp.write_text(json.dumps(ns, ensure_ascii=False, indent=1), encoding="utf-8")
    j = lambda xs: ",".join(xs) if xs else "none"  # noqa: E731
    pct_parts = " ".join(f"{pid}={fmt_pct(st)}" for pid, st in pairs.items())
    left_ids = [x["id"] for x in leftover]
    extra = (("%s " % pct_parts) if pct_parts else "") + f"leftover={j(left_ids)}"
    print(f"SIDE_ALERT new={j(new)} met={j(met)} asOf={as_of.replace(' ', '_')} thr={SIDE_TP * 100:.0f}% {extra}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
