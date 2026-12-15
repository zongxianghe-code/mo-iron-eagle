#!/usr/bin/env python3
"""Two extra watchers for the MO board, run after tools/update_quotes.py alongside tools/side_alert.py.

1) MO2612 remaining legs combined P&L (LEG3_ALERT)
   Expected set: MO2612 short C6000 @139.6, short C6200 @161.0, long C6600 @79.8 (1 lot each, x100).
   Combined floating P&L = sum over legs of (mark - entry) x 100 x qty x (+1 long / -1 short),
   mark = latest, else mid, else bid/ask (same as the page's markOf), from the MO2612 chain.
   Zone: combined P&L > -LEG3_LOSS (loss less than 5000, profit included).
   NEW alert once when the set enters the zone; re-arm only when P&L <= -LEG3_LOSS.
   The legs are read from index.html (POSITION plus EXTRA_POSITIONS). If the MO2612 open legs are
   not exactly the expected set, or any other month has open legs, the check reports legs=changed,
   never alerts, and leaves its state untouched.

2) MO2701 entry conditions (ENTRY2701_ALERT), same four conditions as the board's first page:
   iv      : MO2701 ATM IV > 25%
   days    : MO2701 remaining trading days > 5 (today before 15:00 counts, through expiry, weekends excluded)
   book    : 盘口正常 = strike ladder wide enough: every suggested leg's exact strike (3-leg and
             4-leg sets) is listed in the MO2701 chain. Not about order-book quantities.
             A strike counts as listed only if its own key exists with a price; no substitute strike.
   ivdown  : ATM IV now < 1 trading hour ago < 2 trading hours ago (same month; points within +-10
             trading minutes; 'na' while history is insufficient) -- uses quotes.json ivHist
   Always evaluated for MO2701, whatever month the signal page shows.
   NEW alert once when all four first pass; re-arm when at least one condition stops passing.

State: extra_alert_state.json (git-ignored). Output json: extra_alert.json (git-ignored).
Last stdout lines (machine readable):
  LEG3_ALERT new=<yes|no> active=<yes|no> pnl=<amount|na> thr=5000 legs=<ok|changed> asOf=<...> [detail]
  ENTRY2701_ALERT new=<yes|no> met=<yes|no> iv=<pass|fail|na> days=<...> book=<...> ivdown=<...> ... legs3=<...> legs4=<...>
new=yes  <=>  alert August now.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import snapshot_close as sc  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
LEG3_MONTH = "2612"
LEG3_EXPECTED = {("short", "C", 6000, 139.6, 1), ("short", "C", 6200, 161.0, 1), ("long", "C", 6600, 79.8, 1)}
LEG3_LOSS = 5000.0
ENTRY_MONTH = "2701"
IV_MIN = 0.25
DAYS_MIN = 5
EXP = {"2611": "2026-11-20", "2612": "2026-12-18", "2701": "2027-01-15", "2702": "2027-02-19",
       "2703": "2027-03-19", "2706": "2027-06-18"}
EXP_HOLIDAYS = {"2026-01-01", "2026-01-02", "2027-01-01"}


def yn(b: bool) -> str:
    return "yes" if b else "no"


def exp_of(code: str) -> date:
    if code in EXP:
        return date.fromisoformat(EXP[code])
    y, m = 2000 + int(code[:2]), int(code[2:])
    d = date(y, m, 1)
    first_fri = 1 + (4 - d.weekday()) % 7
    e = date(y, m, first_fri + 14)
    while e.weekday() >= 5 or e.isoformat() in EXP_HOLIDAYS:
        e += timedelta(days=1)
    return e


def trading_days_left(code: str, now: datetime) -> int:
    d = now.date()
    if now.hour >= 15:
        d += timedelta(days=1)
    e = exp_of(code)
    n = 0
    while d <= e:
        if d.weekday() < 5:
            n += 1
        d += timedelta(days=1)
    return n


def trad_min(ts: str):
    try:
        dt = datetime.strptime(ts[:16].replace("T", " "), "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    dn = (dt.date() - date(1970, 1, 1)).days
    wk, dow = (dn + 3) // 7, (dn + 3) % 7
    idx = wk * 5 + min(dow, 4)
    mins = dt.hour * 60 + dt.minute
    cl = lambda x, a, b: max(a, min(b, x))  # noqa: E731
    return idx * 240 + cl(mins - 570, 0, 120) + cl(mins - 780, 0, 120)


def eval_iv_down(hist: list, month: str) -> dict:
    h = []
    for e in hist or []:
        if not e or e.get("month") != month or not (e.get("iv") or 0) > 0:
            continue
        m = trad_min(e.get("t", ""))
        if m is not None:
            h.append({"iv": e["iv"], "t": e["t"], "m": m})
    h.sort(key=lambda e: (e["m"], e["t"]))
    if not h:
        return {"state": "na", "have": 0}
    cur, tol = h[-1], 10

    def near(target):
        best = None
        for e in h:
            if e is cur:
                continue
            dd = abs(e["m"] - target)
            if dd <= tol and (best is None or dd < best[1]):
                best = (e, dd)
        return best and best[0]

    p1, p2 = near(cur["m"] - 60), near(cur["m"] - 120)
    if not p1 or not p2:
        return {"state": "na", "have": cur["m"] - h[0]["m"], "cur": cur}
    ok = cur["iv"] < p1["iv"] and p1["iv"] < p2["iv"]
    return {"state": "pass" if ok else "fail", "cur": cur, "p1": p1, "p2": p2}


def month_block(quotes: dict, month: str) -> dict:
    """iv / atm / chain / F for month from whichever quotes block is that month."""
    if quotes.get("signalMonth") == month:
        return {"iv": quotes.get("signalIv"), "atm": quotes.get("signalAtm"), "chain": quotes.get("signalChain") or {},
                "F": quotes.get("signalF")}
    if quotes.get("nearMonth") == month:
        return {"iv": quotes.get("iv"), "atm": quotes.get("atm"), "chain": quotes.get("chain") or {},
                "F": (quotes.get("im") or {}).get("last")}
    b = (quotes.get("posBooks") or {}).get(month) or {}
    if b:
        return {"iv": None, "atm": b.get("atm"), "chain": b.get("chain") or {}, "F": (b.get("im") or {}).get("last")}
    if quotes.get("posMonth") == month:
        return {"iv": None, "atm": quotes.get("posAtm"), "chain": quotes.get("posChain") or {},
                "F": (quotes.get("posIm") or {}).get("last")}
    return {"iv": None, "atm": None, "chain": {}, "F": None}


def leg_key(L: dict) -> tuple:
    return (L.get("side"), L.get("cp"), int(L.get("strike")), float(L.get("entry")), int(L.get("qty") or 1))


def leg3_check(page: dict, extra: list, quotes: dict) -> dict:
    pos = page["POSITION"]
    legs, others = [], []
    if sc.pos_month_of(pos) == LEG3_MONTH:
        legs += list(pos.get("legs") or [])
    elif pos.get("legs"):
        others.append(pos.get("code"))
    for b in extra:
        if sc.pos_month_of(b) == LEG3_MONTH:
            legs += list(b.get("legs") or [])
        elif b.get("legs"):
            others.append(b.get("code"))
    got = {leg_key(L) for L in legs}
    same = got == LEG3_EXPECTED and len(legs) == len(LEG3_EXPECTED) and not others
    out = {"legs_ok": same, "legs": sorted(f"{a}{b}{c}x{e}@{d}" for a, b, c, d, e in got), "otherMonths": others}
    if not same:
        out.update(pnl=None, active=False)
        return out
    chain = sc.chain_for_position(quotes, {"code": "MO" + LEG3_MONTH})
    pnl, missing, detail = 0.0, [], []
    for L in legs:
        mk = sc.mark_of(chain.get(f"{L['cp']}{L['strike']}"))
        if mk is None:
            missing.append(f"{L['cp']}{L['strike']}")
            continue
        sign = 1 if L["side"] == "long" else -1
        v = (mk - L["entry"]) * 100 * int(L.get("qty") or 1) * sign
        pnl += v
        detail.append(f"{L['cp']}{L['strike']}={mk}:{v:+.0f}")
    if missing:
        out.update(pnl=None, active=False, missing=missing)
        return out
    out.update(pnl=round(pnl, 2), active=pnl > -LEG3_LOSS, detail=detail)
    return out


def listed(chain: dict, cp: str, k: int) -> bool:
    """True only if this exact contract is in the chain with some price (no nearest-strike substitute)."""
    o = chain.get(f"{cp}{int(k)}")
    if not isinstance(o, dict):
        return False
    return any((o.get(f) or 0) > 0 for f in ("bid", "ask", "last", "settle"))


def ladder_check(chain: dict, atm) -> dict:
    """Check the suggested 3-leg and 4-leg strikes (same offsets as index.html suggestLegs)."""
    out = {"strikes": [], "missing3": [], "missing4": [], "book3": "na", "book4": "na", "book": "na", "range": None}
    ks = sorted({int(k[1:]) for k in chain})
    if ks:
        out["range"] = (ks[0], ks[-1])
    if not atm or not chain:
        return out
    a = int(atm)
    s3 = [("P", a - 100), ("P", a - 500), ("C", a + 300)]
    s4 = [("P", a - 100), ("P", a - 500), ("C", a + 400), ("C", a + 800)]
    out["missing3"] = [f"{cp}{k}" for cp, k in s3 if not listed(chain, cp, k)]
    out["missing4"] = [f"{cp}{k}" for cp, k in s4 if not listed(chain, cp, k)]
    out["book3"] = "fail" if out["missing3"] else "pass"
    out["book4"] = "fail" if out["missing4"] else "pass"
    out["book"] = "pass" if out["book3"] == "pass" and out["book4"] == "pass" else "fail"
    out["strikes"] = ks
    return out


def px(chain: dict, cp: str, k: int, field: str):
    o = chain.get(f"{cp}{k}") or {}
    return o.get(field) or o.get("last") or None


def entry_check(quotes: dict, now: datetime) -> dict:
    blk = month_block(quotes, ENTRY_MONTH)
    iv = blk.get("iv")
    if iv is None:
        pts = [e for e in quotes.get("ivHist") or [] if e.get("month") == ENTRY_MONTH and e.get("iv")]
        iv = pts[-1]["iv"] if pts else None
    days = trading_days_left(ENTRY_MONTH, now)
    ivd = eval_iv_down(quotes.get("ivHist") or [], ENTRY_MONTH)
    atm0 = blk.get("atm")
    lad = ladder_check(blk.get("chain") or {}, atm0)
    cond = {
        "iv": "na" if iv is None else ("pass" if iv > IV_MIN else "fail"),
        "days": "pass" if days > DAYS_MIN else "fail",
        "book": lad["book"],
        "ivdown": ivd["state"],
    }
    met = all(v == "pass" for v in cond.values())
    atm = blk.get("atm")
    chain = blk.get("chain") or {}
    legs3 = legs4 = None
    if atm:
        a = int(atm)
        legs3 = [("sellP", a - 100, px(chain, "P", a - 100, "bid")), ("buyP", a - 500, px(chain, "P", a - 500, "ask")),
                 ("sellC", a + 300, px(chain, "C", a + 300, "bid"))]
        legs4 = [("sellP", a - 100, px(chain, "P", a - 100, "bid")), ("buyP", a - 500, px(chain, "P", a - 500, "ask")),
                 ("sellC", a + 400, px(chain, "C", a + 400, "bid")), ("buyC", a + 800, px(chain, "C", a + 800, "ask"))]
    return {"cond": cond, "met": met, "iv": iv, "days": days, "ivd": ivd, "atm": atm, "F": blk.get("F"),
            "legs3": legs3, "legs4": legs4, "ladder": lad}


def fmt_legs(legs) -> str:
    if not legs:
        return "na"
    return ",".join(f"{n}{k}" + (f"@{p}" if p else "") for n, k, p in legs)


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:  # noqa: BLE001
        return {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", default=str(ROOT / "index.html"))
    ap.add_argument("--quotes", default=str(ROOT / "quotes.json"))
    ap.add_argument("--state", default=str(ROOT / "extra_alert_state.json"))
    ap.add_argument("--out", default=str(ROOT / "extra_alert.json"))
    ap.add_argument("--dry-run", action="store_true", help="do not write state/json files")
    a = ap.parse_args()

    page = sc.load_page_data(Path(a.index))
    extra = sc.load_extra_positions(Path(a.index))
    quotes = json.loads(Path(a.quotes).read_text(encoding="utf-8"))
    now = datetime.now(TZ)
    now_s = now.strftime("%Y-%m-%d %H:%M:%S")
    st = load_state(Path(a.state))

    l3 = leg3_check(page, extra, quotes)
    s3 = st.get("leg3") or {}
    sig = ",".join(sorted(f"{x[0]}{x[1]}{x[2]}@{x[3]}x{x[4]}" for x in LEG3_EXPECTED))
    alerted = bool(s3.get("alerted")) if s3.get("sig") == sig else False
    l3_new = False
    if l3["legs_ok"] and l3.get("pnl") is not None:
        if l3["active"] and not alerted:
            l3_new, alerted = True, True
        elif not l3["active"]:
            alerted = False
        st["leg3"] = {"sig": sig, "alerted": alerted, "lastPnl": l3["pnl"], "checkedAt": now_s,
                      "alertedAt": now_s if l3_new else s3.get("alertedAt")}

    en = entry_check(quotes, now)
    s4 = st.get("entry2701") or {}
    armed_alerted = bool(s4.get("alerted"))
    en_new = False
    if en["met"] and not armed_alerted:
        en_new, armed_alerted = True, True
    elif not en["met"]:
        armed_alerted = False
    st["entry2701"] = {"alerted": armed_alerted, "met": en["met"], "cond": en["cond"], "checkedAt": now_s,
                       "alertedAt": now_s if en_new else s4.get("alertedAt")}

    as_of = quotes.get("asOf") or ""
    pnl_s = "na" if l3.get("pnl") is None else f"{l3['pnl']:.0f}"
    if not l3["legs_ok"]:
        tail = " current=" + (",".join(l3["legs"]) or "none") + (
            " otherMonths=" + ",".join(l3["otherMonths"]) if l3["otherMonths"] else "")
    elif l3.get("missing"):
        tail = " missing=" + ",".join(l3["missing"])
    else:
        tail = " detail=" + ",".join(l3["detail"])
    line3 = (f"LEG3_ALERT new={yn(l3_new)} active={yn(bool(l3.get('active')))} pnl={pnl_s} thr={LEG3_LOSS:.0f} "
             f"legs={'ok' if l3['legs_ok'] else 'changed'} asOf={as_of.replace(' ', '_')}{tail}")

    c = en["cond"]
    ivd = en["ivd"]
    ivs = "na" if en["iv"] is None else f"{en['iv'] * 100:.2f}%"
    ivd_txt = ""
    if ivd.get("p1") and ivd.get("p2"):
        ivd_txt = (f" ivpath={ivd['p2']['iv'] * 100:.2f}%({ivd['p2']['t'][5:]})>"
                   f"{ivd['p1']['iv'] * 100:.2f}%({ivd['p1']['t'][5:]})>{ivd['cur']['iv'] * 100:.2f}%({ivd['cur']['t'][5:]})")
    lad = en["ladder"]
    line4 = (f"ENTRY2701_ALERT new={yn(en_new)} met={yn(en['met'])} iv={c['iv']} days={c['days']} book={c['book']} "
             f"ivdown={c['ivdown']} ivval={ivs} daysleft={en['days']} atm={en['atm']} "
             f"book3={lad['book3']} book4={lad['book4']} "
             f"missing3={','.join(lad['missing3']) or 'none'} missing4={','.join(lad['missing4']) or 'none'} "
             + (f"strikeRange={lad['range'][0]}-{lad['range'][1]} " if lad.get("range") else "strikeRange=na ")
             + f"signalMonth={quotes.get('signalMonth')} legs3={fmt_legs(en['legs3'])} legs4={fmt_legs(en['legs4'])}"
             f"{ivd_txt} asOf={as_of.replace(' ', '_')}")

    if not a.dry_run:
        Path(a.state).write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        Path(a.out).write_text(json.dumps({"asOf": as_of, "checkedAt": now_s, "leg3": l3, "entry2701": en,
                                           "lines": [line3, line4]}, ensure_ascii=False, indent=1, default=str),
                               encoding="utf-8")
    print(line3)
    print(line4)
    return 0


if __name__ == "__main__":
    sys.exit(main())
