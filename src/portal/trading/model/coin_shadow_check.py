import calendar
import datetime
import time

BAR_SEC = 4 * 3600
WARMUP_SEC = 52 * 86400          # SMA50 of daily closes + 55 4h bars + ATR14
EXIT_TOLERANCE_SEC = 2 * 3600
GATE_WEEKS = 8
GATE_ENTRIES = 15
GATE_MATCH = 90.0
GATE_SLIPPAGE = 0.15
MIN_SAMPLES = 5
STATE_DECISIONS_KEPT = 60        # coin_engine.DECISIONS_KEPT
LATE_DECISION_SEC = 15 * 60      # past the entry window (coin_engine.ENTRY_WINDOW_SEC)
KST = datetime.timedelta(hours=9)


def kst_epoch(text):
    """trade_log 'created' (KST, naive) -> epoch seconds."""
    stamp = datetime.datetime.fromisoformat(str(text)[:19]) - KST
    return calendar.timegm(stamp.timetuple())


def first_bar_end(sec):
    return (int(sec) // BAR_SEC + 1) * BAR_SEC


def _key(ev):
    return (ev["market"], int(ev.get("bar_end") or first_bar_end(ev["time"]) - BAR_SEC))


def shadow_trades(events):
    """events: [{"time", "market", "side" BUY/SELL/SKIP, "bar_end", "price"}]
    -> ({(market, entry_bar_end): {"exit", "entry_px", "exit_px"}}, {skipped keys})."""
    open_by_market, out, skipped = {}, {}, set()
    for ev in sorted(events, key=lambda e: e["time"]):
        if ev["side"] == "BUY":
            key = _key(ev)
            open_by_market[ev["market"]] = key
            out[key] = {"exit": None, "entry_px": float(ev.get("price") or 0), "exit_px": 0.0}
        elif ev["side"] == "SELL" and ev["market"] in open_by_market:
            out[open_by_market.pop(ev["market"])].update(exit=int(ev["time"]), exit_px=float(ev.get("price") or 0))
        elif ev["side"] == "SKIP":
            skipped.add(_key(ev))
    return out, skipped


def replay_trades(strategy, candles_by_market, start, end):
    """{(market, signal_bar_end): {"exit" (None while open), "entry_px", "exit_px"}}."""
    out = {}
    for market, candles in candles_by_market.items():
        if not candles or int(candles[0]["t"]) + WARMUP_SEC > start:
            continue  # not enough history to judge this window
        for entry_t, epx, exit_t, xpx, why in strategy.replay(candles, start, end):
            out[(market, int(entry_t))] = {"exit": None if why == "end" else int(exit_t), "entry_px": float(epx),
                                           "exit_px": 0.0 if why == "end" else float(xpx)}
    return out


def _slip(model, actual, side):
    """Cost of the real fill against the model, % (positive = worse)."""
    if model <= 0 or actual <= 0:
        return None
    return round(((actual / model - 1) if side == "BUY" else (1 - actual / model)) * 100, 4)


def _median(values):
    v = sorted(values)
    if not v:
        return None
    mid = len(v) // 2
    return round(v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2, 4)


def _compare(key, r, sh, skipped, last_e):
    r_has, s_has = bool(r), bool(sh)
    r_exit, s_exit = r.get("exit"), sh.get("exit")
    if r_has and s_has:
        if r_exit is None and s_exit is None:
            status = "match"  # same entry, both still holding
        elif r_exit is None or s_exit is None:
            # one side exited near the window's end: wait for the next close
            done = r_exit if s_exit is None else s_exit
            status = "pending" if done >= last_e - EXIT_TOLERANCE_SEC else "exit_differs"
        else:
            status = "match" if abs(r_exit - s_exit) <= EXIT_TOLERANCE_SEC else "exit_differs"
    elif r_has and key in skipped:
        status = "match"  # SPEC 5b: price already at the stop, skipped live
    else:
        status = "replay_only" if r_has else "shadow_only"
    slips = []
    if r_has and s_has:
        slips.append(_slip(r.get("entry_px", 0), sh.get("entry_px", 0), "BUY"))
        if r_exit is not None and s_exit is not None:
            slips.append(_slip(r.get("exit_px", 0), sh.get("exit_px", 0), "SELL"))
    return {"market": key[0], "bar_end": key[1], "status": status, "replay_exit": r_exit, "shadow_exit": s_exit,
            "skipped": key in skipped and not s_has, "slippage": [x for x in slips if x is not None]}


def _state_complete_from(state, first_e):
    """First bar from which state["decisions"] still holds every decided bar:
    the oldest kept one once the list has been trimmed, else the run's start."""
    bars = sorted(int(d.get("bar_end") or 0) for d in state.get("decisions") or [])
    if bars and len(bars) >= STATE_DECISIONS_KEPT:
        return bars[0]
    return first_e


def _log_complete_from(log):
    """First bar from which the worker's decision log is complete: its
    complete_from (the seeded state's start, or the first close after logging
    began), or the bar after the newest one trimmed off."""
    if not log:
        return None
    if log.get("complete_from"):
        start = int(log["complete_from"])
    elif log.get("started_at"):
        start = first_bar_end(int(log["started_at"]))
    else:
        start = None
    bars = [int(b.get("bar_end") or 0) for b in log.get("bars") or []]
    if start is None:
        if not bars:
            return None
        start = min(bars)
    trimmed = int(log.get("trimmed_before") or 0)
    return max(start, trimmed + BAR_SEC) if trimmed else start


def _covered_through(ledger, first_e):
    """Last bar the ledger already vouched for (complete up to it)."""
    if ledger.get("covered_through"):
        return int(ledger["covered_through"])
    window = ledger.get("window") or []
    if len(window) == 2 and window[1]:
        return int(window[1])  # pre-12-23 ledger: last close of its last check
    decided = [int(x) for x in ledger.get("decided") or []]
    return max(decided) if decided else first_e - BAR_SEC


def _in_ranges(bar, ranges):
    return any(lo <= bar <= hi for lo, hi in ranges)


def _delay_stats(log, first_e, last_e):
    delays = sorted(int(b.get("delay_sec") or 0) for b in (log or {}).get("bars") or []
                    if first_e <= int(b.get("bar_end") or 0) <= last_e)
    if not delays:
        return {"samples": 0, "median_sec": None, "max_sec": None, "late_count": 0}
    return {"samples": len(delays), "median_sec": _median(delays), "max_sec": delays[-1],
            "late_count": sum(1 for d in delays if d > LATE_DECISION_SEC)}


def log_coverage(log, now, since=None):
    """Coverage of one decision log on its own (the probe ledger)."""
    start = _log_complete_from(log)
    if start is None:
        return None
    start = max(start, first_bar_end(since) if since else 0)
    last_e = int(now) // BAR_SEC * BAR_SEC
    expected = list(range(start, last_e + 1, BAR_SEC)) if last_e >= start else []
    done = {int(b.get("bar_end") or 0) for b in log.get("bars") or []}
    missed = [e for e in expected if e not in done]
    return {"since": start, "expected_bars": len(expected), "decided_bars": len(expected) - len(missed),
            "missed_count": len(missed), "missed_bars": missed[-12:],
            "coverage_pct": round((len(expected) - len(missed)) / len(expected) * 100, 1) if expected else None,
            "delay": _delay_stats(log, start, last_e)}


def check(strategy, state, events, candles_by_market, ledger, now, decision_log=None):
    """Returns (summary, ledger). ledger: {"started_at", "decided": [bar_end],
    "covered_through", "unrecorded": [[from_bar, to_bar]],
    "compared": {"MARKET|bar_end": {...}}, "window": [start, end]}."""
    ledger = dict(ledger or {})
    started = int(ledger.get("started_at") or state.get("created_at") or now)
    ledger["started_at"] = started
    first_e = first_bar_end(started)
    last_e = int(now) // BAR_SEC * BAR_SEC
    covered = _covered_through(ledger, first_e)  # before this check adds anything

    decided = set(int(x) for x in ledger.get("decided", []))
    decided |= {int(d["bar_end"]) for d in state.get("decisions") or [] if int(d.get("bar_end") or 0) >= first_e}
    decided |= {int(b["bar_end"]) for b in (decision_log or {}).get("bars") or []
                if first_e <= int(b.get("bar_end") or 0) <= last_e}
    ledger["decided"] = sorted(decided)

    ranges = [tuple(int(x) for x in r) for r in ledger.get("unrecorded") or [] if len(r) == 2]
    sources = [_state_complete_from(state, first_e)]
    log_from = _log_complete_from(decision_log)
    if log_from is not None:
        sources.append(log_from)
    complete_from = max(first_e, min(sources))
    if complete_from > covered + BAR_SEC:
        gap = (max(first_e, covered + BAR_SEC), min(complete_from - BAR_SEC, last_e))
        if gap[0] <= gap[1] and gap not in ranges:
            ranges.append(gap)
    ledger["unrecorded"] = [list(r) for r in sorted(ranges)]
    if last_e >= first_e:
        ledger["covered_through"] = max(covered, last_e)

    expected_all = list(range(first_e, last_e + 1, BAR_SEC)) if last_e >= first_e else []
    unrecorded = {e for e in expected_all if e not in decided and _in_ranges(e, ranges)}
    expected = [e for e in expected_all if e not in unrecorded]
    missed = [e for e in expected if e not in decided]

    # compare closed history only: window ends at the last 4h close
    candle_start = min((int(c[0]["t"]) for c in candles_by_market.values() if c), default=now)
    start = max(first_e - BAR_SEC, candle_start + WARMUP_SEC)
    compared = dict(ledger.get("compared") or {})
    if last_e > start:
        replay = replay_trades(strategy, candles_by_market, start, last_e)
        shadow_all, skipped = shadow_trades(events)
        shadow = {k: v for k, v in shadow_all.items() if start <= k[1] <= last_e}
        for key in set(replay) | set(shadow):
            compared[f"{key[0]}|{key[1]}"] = _compare(key, replay.get(key) or {}, shadow.get(key) or {}, skipped, last_e)
        ledger["window"] = [start, last_e]
    ledger["compared"] = compared

    rows = sorted(compared.values(), key=lambda r: r["bar_end"])
    settled = [r for r in rows if r["status"] != "pending"]
    matched = sum(1 for r in settled if r["status"] == "match")
    match_pct = round(matched / len(settled) * 100, 1) if settled else None
    entries = sum(1 for ev in events if ev["side"] == "BUY" and ev["time"] >= started)
    slips = [x for r in rows for x in (r.get("slippage") or [])]
    slip_median = _median(slips)
    weeks = max(0.0, (now - started) / (7 * 86400))
    summary = {
        "started_at": started,
        "weeks": round(weeks, 1),
        "entries": entries,
        "expected_bars": len(expected),
        "decided_bars": len(expected) - len(missed),
        "missed_bars": missed[-12:],
        "missed_count": len(missed),
        "coverage_pct": round((len(expected) - len(missed)) / len(expected) * 100, 1) if expected else None,
        # bars nobody can vouch for (lost before the worker kept its own log)
        "unrecorded_count": len(unrecorded),
        "unrecorded_ranges": ledger["unrecorded"],
        "decision_log_since": log_from,
        "decision_delay": _delay_stats(decision_log, first_e, last_e),
        "compared": rows[-20:],
        "compared_count": len(settled),
        "matched": matched,
        "match_pct": match_pct,
        "slippage_median_pct": slip_median,
        "slippage_samples": len(slips),
        "window": ledger.get("window"),
        "gates": {
            "weeks": {"value": round(weeks, 1), "target": GATE_WEEKS, "ok": weeks >= GATE_WEEKS},
            "entries": {"value": entries, "target": GATE_ENTRIES, "ok": entries >= GATE_ENTRIES},
            "match": {"value": match_pct, "target": GATE_MATCH,
                      "ok": match_pct is not None and match_pct >= GATE_MATCH and len(settled) >= MIN_SAMPLES},
            "slippage": {"value": slip_median, "target": GATE_SLIPPAGE,
                         "ok": slip_median is not None and slip_median <= GATE_SLIPPAGE and len(slips) >= MIN_SAMPLES},
        },
        "checked_at": int(now),
    }
    summary["ready"] = all(g["ok"] for g in summary["gates"].values())
    return summary, ledger


WEEK_SEC = 7 * 86400
S17_CHECKPOINTS = (13, 17, 21, 25)    # weeks; +4 while closed trades < S17_MIN_TRADES
S17_MAX_WEEKS = 26
S17_MIN_TRADES = 12
S17_MAX_DRAWDOWN = -12.0              # P2, %
S17_ON_TIME = 95.0                    # P4, %
S17_TOP_SHARE = 60.0                  # P5, %


def s17_evaluation(start, trades, now):
    """-> {"week", "at", "status"}: status "running" (before the due day),
    "due" (evaluate at "at"). A checkpoint with fewer than S17_MIN_TRADES
    closed trades by then moves the day 4 weeks on, up to S17_MAX_WEEKS."""
    exits = sorted(int(t.get("exit_day_end") or 0) for t in trades or [])
    for week in S17_CHECKPOINTS + (S17_MAX_WEEKS,):
        at = int(start) + week * WEEK_SEC
        if now < at:
            return {"week": week, "at": at, "status": "running"}
        closed = sum(1 for x in exits if x <= at)
        if closed >= S17_MIN_TRADES or week == S17_MAX_WEEKS:
            return {"week": week, "at": at, "status": "due", "closed_trades": closed,
                    "short_sample": closed < S17_MIN_TRADES}
    return {"week": S17_MAX_WEEKS, "at": int(start) + S17_MAX_WEEKS * WEEK_SEC, "status": "due"}


def _s17_days(state, log):
    """{day_end: processed_at} from the ledger and its decision log."""
    out = {int(d): int(at) for d, at in state.get("processed") or []}
    for b in (log or {}).get("bars") or []:
        out.setdefault(int(b.get("bar_end") or 0), int(b.get("at") or 0))
    return out


def _s17_signal_check(s17, state, log, candles_by_market):
    """P4: every recorded signal (baseline included) against a recompute from
    the cached day candles."""
    rows = {m: {int(r["t"]): r for r in rs or []} for m, rs in candles_by_market.items()}
    judged = []
    base = state.get("baseline") or {}
    if base.get("day_end"):
        judged.append((int(base["day_end"]), base.get("markets") or {}))
    for b in (log or {}).get("bars") or []:
        judged.append((int(b.get("bar_end") or 0), b.get("markets") or {}))
    checked, matched, unchecked, mismatches = 0, 0, 0, []
    for day_end, markets in judged:
        for m, rec in markets.items():
            logged = (rec or {}).get("signal")
            if logged not in ("ON", "OFF"):
                continue
            sig = s17.day_signal(rows.get(m) or {}, day_end - s17.DAY_SEC)
            if sig is None:
                unchecked += 1
                continue
            checked += 1
            if ("ON" if sig["on"] else "OFF") == logged:
                matched += 1
            else:
                mismatches.append({"market": m, "day_end": day_end, "logged": logged, "recomputed": "ON" if sig["on"] else "OFF"})
    return {"checked": checked, "matched": matched, "unchecked": unchecked, "mismatches": mismatches[-10:],
            "match_pct": round(matched / checked * 100, 2) if checked else None}


def _s17_marks(log):
    """{day_end: {market: open}} from the decision log."""
    return {int(b.get("bar_end") or 0): {m: r.get("open") for m, r in (b.get("markets") or {}).items() if (r or {}).get("open")}
            for b in (log or {}).get("bars") or []}


def _s17_market_pnl(s17, state, log, upto):
    """Per-market profit at `upto`: realized (exits by then) + open positions
    at the liquidation value of the last processed open by then."""
    marks = _s17_marks(log)
    mark_days = sorted(d for d in marks if d <= upto)
    mark = marks[mark_days[-1]] if mark_days else {}
    pnl = {}
    held = []
    for t in state.get("trades") or []:
        if int(t.get("entry_day_end") or 0) > upto:
            continue
        if int(t.get("exit_day_end") or 0) <= upto:
            pnl[t["market"]] = pnl.get(t["market"], 0.0) + float(t.get("pnl") or 0)
        else:
            held.append((t["market"], t))
    for m, pos in (state.get("positions") or {}).items():
        if int(pos.get("entry_day_end") or 0) <= upto:
            held.append((m, pos))
    for m, pos in held:
        price = mark.get(m) or pos.get("entry_open") or 0
        pnl[m] = pnl.get(m, 0.0) + s17.sell_value(pos["qty"], price) - float(pos.get("krw") or 0)
    return pnl


def _a_return(a_state, reference, start, upto):
    """A shadow ledger's return over [start, upto] from its equity_days
    (UTC day -> last equity of that day). None + note when not comparable."""
    days = [d for d in (a_state or {}).get("equity_days") or [] if isinstance(d, (list, tuple)) and len(d) == 2]
    if not days:
        return None, "A 섀도 장부 없음"
    if int((a_state or {}).get("created_at") or 0) > int(start):
        return None, "A 섀도 장부가 S17 시작 뒤에 새로 시작됨"
    ref_seed = (reference or {}).get("a_seed_krw")
    if ref_seed and int(float((a_state or {}).get("seed_krw") or 0)) != int(float(ref_seed)):
        return None, "기간 중 A 시드가 바뀜"
    start_day = time.strftime("%Y-%m-%d", time.gmtime(int(start)))
    end_day = time.strftime("%Y-%m-%d", time.gmtime(int(upto)))
    before = [e for d, e in days if d < start_day]
    until = [e for d, e in days if d <= end_day]
    if not before or not until or float(before[-1]) <= 0:
        return None, "A 시작 전날 평가액 없음"
    return round((float(until[-1]) / float(before[-1]) - 1) * 100, 2), ""


def s17_check(s17, state, log, candles_by_market, a_state, now):
    """Read-only S17 summary: progress, ledger, P1-P5 at the evaluation day
    (or now, before it). s17: coin_s17.CoinS17; state: state_s17.json; log:
    decisions_s17.json; candles: {market: [day rows]}; a_state: A's
    state_shadow.json."""
    start = int(state.get("created_at") or now)
    first = int(state.get("first_day_end") or 0)
    seed = float(s17.SEED_KRW)
    trades = state.get("trades") or []
    ev = s17_evaluation(start, trades, now)
    upto = min(int(now), int(ev["at"]))
    latest = (int(upto) - s17.DECISION_DELAY_SEC) // s17.DAY_SEC * s17.DAY_SEC
    days = _s17_days(state, log)
    expected = list(range(first, latest + 1, s17.DAY_SEC)) if first and latest >= first else []
    delays = {d: days[d] - d for d in expected if d in days}
    missed = [d for d in expected if d not in days]
    late = [d for d, x in delays.items() if x > s17.LATE_SEC]
    on_time = len(delays) - len(late)
    on_time_pct = round(on_time / len(expected) * 100, 2) if expected else None

    curve = [(int(d), float(e)) for d, e in state.get("equity_days") or [] if int(d) <= upto]
    equity = curve[-1][1] if curve else seed
    peak, mdd = seed, 0.0
    for _d, e in curve:
        peak = max(peak, e)
        mdd = min(mdd, e / peak - 1)
    ret = (equity / seed - 1) * 100

    closed = [t for t in trades if int(t.get("exit_day_end") or 0) <= upto]
    pnl = _s17_market_pnl(s17, state, log, upto)
    net = sum(pnl.values())
    top_market, top_share = None, None
    if net > 0:
        top_market = max(pnl, key=lambda m: pnl[m])
        top_share = round(pnl[top_market] / net * 100, 1)
    a_ret, a_note = _a_return(a_state, state.get("reference"), start, upto)
    sig = _s17_signal_check(s17, state, log, candles_by_market)

    marks = _s17_marks(log)
    last_mark = marks.get(max(marks)) if marks else {}
    holdings = []
    for m, pos in sorted((state.get("positions") or {}).items(), key=lambda kv: s17.MARKETS.index(kv[0]) if kv[0] in s17.MARKETS else 99):
        price = (last_mark or {}).get(m) or pos.get("entry_open") or 0
        value = s17.sell_value(pos["qty"], price)
        holdings.append({"market": m, "qty": pos["qty"], "krw": pos.get("krw"), "entry_day_end": pos.get("entry_day_end"),
                         "entry_fill": pos.get("entry_fill"), "mark": price, "value": round(value, 2),
                         "unrealized_krw": round(value - float(pos.get("krw") or 0), 2)})
    seen = []
    for t in list(trades) + list((state.get("positions") or {}).values()):
        for side, px, ref in (("BUY", t.get("entry_seen"), t.get("entry_open")), ("SELL", t.get("exit_seen"), t.get("exit_open"))):
            if px and ref:
                seen.append(round((float(px) / float(ref) - 1) * 100 * (1 if side == "BUY" else -1), 4))

    halted = bool(state.get("halted"))
    gates = {
        "P1_return": {"value": round(ret, 2), "target": "> 0%", "ok": ret > 0},
        "P2_drawdown": {"value": round(mdd * 100, 2), "target": f">= {S17_MAX_DRAWDOWN}%", "ok": mdd * 100 >= S17_MAX_DRAWDOWN},
        "P3_vs_a": {"value": a_ret, "s17": round(ret, 2), "target": "S17 >= A", "note": a_note,
                    "ok": a_ret is not None and ret >= a_ret},
        "P4_integrity": {"match_pct": sig["match_pct"], "on_time_pct": on_time_pct,
                         "target": f"신호 100%, 제시간 >= {S17_ON_TIME}%",
                         "ok": sig["match_pct"] == 100.0 and on_time_pct is not None and on_time_pct >= S17_ON_TIME},
        "P5_concentration": {"value": top_share, "market": top_market, "target": f"<= {S17_TOP_SHARE}%",
                             "ok": top_share is not None and top_share <= S17_TOP_SHARE},
    }
    status = "halted" if halted else ev["status"]
    return {
        "rule": state.get("rule", s17.RULE), "started_at": start, "first_day_end": first,
        "days": round(max(0.0, now - start) / s17.DAY_SEC, 1), "weeks": round(max(0.0, now - start) / WEEK_SEC, 1),
        "evaluation": dict(ev, status=status), "as_of": upto,
        "equity": round(equity, 2), "cash": round(float(state.get("cash") or 0), 2), "return_pct": round(ret, 2),
        "max_drawdown_pct": round(mdd * 100, 2), "drawdown_pct": round(float(state.get("drawdown") or 0) * 100, 2),
        "holdings": holdings, "closed_trades": len(closed), "open_trades": len(state.get("positions") or {}),
        "wins": sum(1 for t in closed if float(t.get("pnl") or 0) > 0),
        "realized_krw": round(sum(float(t.get("pnl") or 0) for t in closed), 2),
        "market_pnl": {m: round(v, 2) for m, v in pnl.items()},
        "a_return_pct": a_ret, "a_note": a_note,
        "expected_days": len(expected), "processed_days": len(delays), "on_time_days": on_time,
        "late_days": len(late), "late_list": late[-10:], "missed_days": len(missed), "missed_list": missed[-10:],
        "on_time_pct": on_time_pct, "signal_check": sig,
        "seen_vs_open": {"samples": len(seen), "median_pct": _median(seen)},
        "gates": gates, "passed": all(g["ok"] for g in gates.values()) and not halted and ev["status"] == "due",
        "halted": halted, "halt_reason": state.get("halt_reason", ""), "last_error": state.get("last_error", ""),
        "checked_at": int(now),
    }


class CoinShadowCheck:
    check = staticmethod(check)
    s17_check = staticmethod(s17_check)
    s17_evaluation = staticmethod(s17_evaluation)
    log_coverage = staticmethod(log_coverage)
    kst_epoch = staticmethod(kst_epoch)
    shadow_trades = staticmethod(shadow_trades)
    replay_trades = staticmethod(replay_trades)
    GATE_WEEKS = GATE_WEEKS
    GATE_ENTRIES = GATE_ENTRIES
    GATE_MATCH = GATE_MATCH
    GATE_SLIPPAGE = GATE_SLIPPAGE


Model = CoinShadowCheck
