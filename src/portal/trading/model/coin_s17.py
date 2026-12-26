import json
import os
import time

BOOK = "s17"
RULE = "S17.0 MAX20"
STATE_FILE = "state_s17.json"
MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-XRP", "KRW-SOL", "KRW-DOGE", "KRW-XLM", "KRW-ADA",
           "KRW-SUI", "KRW-HBAR", "KRW-LINK", "KRW-NEAR", "KRW-TRX", "KRW-AVAX", "KRW-DOT")
LOOKBACK = 20
SEED_KRW = 1000000
SLOTS = len(MARKETS)
MAX_ORDER_KRW = 500000
MIN_ORDER_KRW = 5000
FEE = 0.0005
SLIP = 0.0005
DAY_SEC = 86400
DECISION_DELAY_SEC = 10          # judge 10 s after the UTC 00:00 close
LATE_SEC = 3600                  # on time = within an hour of the close
OPEN_WAIT_SEC = 3600             # wait this long for the new day's open
DATA_GIVE_UP_SEC = 6 * 3600      # then go on without a market whose candles fail
RETRY_SEC = 60                   # after a failed market or a missing open, from the pass's end
CONTINUE_SEC = 10                # after a pass cut by the time budget, from the pass's end
IDLE_MAX_SEC = 300
FETCH_BUDGET_SEC = 5.0
CLIENT_TIMEOUT_SEC = 2.5
HALT_DRAWDOWN = 0.15
CANDLE_KEEP_DAYS = 400
PROCESSED_KEPT = 400


def day_floor(sec):
    return int(sec) // DAY_SEC * DAY_SEC


def utc_day(sec):
    return time.strftime("%Y-%m-%d", time.gmtime(int(sec)))


def krw_tick(price):
    """Upbit KRW-market price unit (checked against 2026-12 60m candles:
    BTC/ETH 1,000, SOL 50, AVAX 5, XRP/NEAR/ADA/DOT 1, DOGE/HBAR 0.1)."""
    p = float(price or 0)
    for floor, tick in ((2000000, 1000.0), (1000000, 1000.0), (500000, 500.0), (100000, 100.0),
                        (50000, 50.0), (10000, 10.0), (5000, 5.0), (100, 1.0), (10, 0.1),
                        (1, 0.01), (0.1, 0.001), (0.01, 0.0001), (0.001, 0.00001)):
        if p >= floor:
            return tick
    return 0.000001


def signal(closes, n=LOOKBACK):
    """closes: completed daily closes oldest first, the judged day last.
    -> (on, highest close of the last n days or None)."""
    closes = [float(c) for c in closes]
    if len(closes) < n:
        return False, None
    top = max(closes[-n:])
    return closes[-1] >= top, top


def buy_fill(open_px):
    return float(open_px) * (1 + SLIP) + krw_tick(open_px) / 2


def buy_qty(krw, open_px):
    return float(krw) * (1 - FEE) / buy_fill(open_px)


def sell_fill(open_px):
    return max(float(open_px) * (1 - SLIP) - krw_tick(open_px) / 2, 0.0)


def sell_value(qty, open_px):
    """Proceeds of a virtual sell (and the liquidation mark of a holding)."""
    return float(qty) * sell_fill(open_px) * (1 - FEE)


def day_signal(rows, day_start, n=LOOKBACK):
    """rows: {day_start: {"o","h","l","c"}} of one market. None when that day
    has no candle (no trade: the signal does not change that day)."""
    if day_start not in rows:
        return None
    closes = [rows[t]["c"] for t in sorted(rows) if t <= day_start]
    on, top = signal(closes, n)
    return {"on": on, "close": float(rows[day_start]["c"]), "max20": top, "days": min(len(closes), n)}


class _QuoteOnly:
    """Everything this ledger may ask Upbit: public quotes, nothing else."""
    __slots__ = ("_api",)

    def __init__(self, api):
        self._api = api

    def day_candles(self, market, count):
        return self._api.day_candles(market, count=count)

    def ticker(self, markets):
        return self._api.ticker(markets)


class S17Shadow:
    def __init__(self, api, state_dir, candle_dir, log_tools, now=None, notify=None, reference=None,
                 mono=None, budget_sec=FETCH_BUDGET_SEC):
        self.api = _QuoteOnly(api)
        self.state_dir = state_dir
        self.candle_dir = candle_dir
        self.tools = log_tools  # coin_engine.CoinEngine: decision-log writer, atomic replace
        self.now = now or time.time
        self.mono = mono or time.monotonic
        self.budget_sec = float(budget_sec)
        self.notify = notify or (lambda text: None)
        self.candles = {}
        self._fresh = {}        # market -> the close (day start) after which it was last fetched
        self._need_open = set() # fetched markets still missing the new day's open they need
        self._pass_start = None
        self._retry_at = 0.0
        os.makedirs(state_dir, exist_ok=True)
        os.makedirs(candle_dir, exist_ok=True)
        self.state_path = os.path.join(state_dir, STATE_FILE)
        self.decision_log_file = log_tools.decision_log_path(state_dir, BOOK)
        self.state = self._load_state()
        if not os.path.exists(self.state_path):
            if reference:
                self.state["reference"] = dict(reference)  # A's seed/mode at the start (P3)
            self.save()  # the start is fixed the moment the ledger exists
        try:
            log_tools.ensure_decision_log(self.decision_log_file, BOOK, self.now(),
                                          complete_from=int(self.state["first_day_end"]), bar_sec=DAY_SEC)
        except Exception as exc:  # the log never stops the ledger
            print(f"Stock8 coin S17: decision log init failed: {str(exc)[:200]}")

    # ------------------------------------------------------------------ state
    def _load_state(self):
        """The ledger, or a new one only when there is none. A file that cannot
        be read right now (OSError: locked by a reader, antivirus, disk) raises,
        so the worker retries on its next pass: restarting would move the start
        and break the pre-registered evaluation period. Only a file that was
        read but is not a valid ledger (broken JSON) is kept aside as .bad."""
        state = None
        try:
            with open(self.state_path, encoding="utf-8") as handle:
                text = handle.read()
        except FileNotFoundError:
            text = None
        if text is not None:
            try:
                state = json.loads(text)
            except ValueError:
                state = None
            if isinstance(state, dict) and state.get("version") == 1 and state.get("book") == BOOK:
                return state
        now = int(self.now())
        if text is not None:
            self.tools.replace_with_retry(self.state_path, self.state_path + f".bad{now}")
        start_end = day_floor(now)
        return {"version": 1, "book": BOOK, "rule": RULE, "created_at": now,
                "start_day_end": start_end, "first_day_end": start_end + DAY_SEC,
                "baseline": None, "signals": {}, "last_day_end": 0, "processed": [],
                "cash": float(SEED_KRW), "positions": {}, "trades": [], "realized_krw": 0.0,
                "equity": float(SEED_KRW), "peak_equity": float(SEED_KRW), "drawdown": 0.0, "max_drawdown": 0.0,
                "equity_days": [], "halted": False, "halt_reason": "", "halted_at": 0,
                "last_error": "", "last_error_at": 0, "updated_at": now}

    def save(self):
        self.state["updated_at"] = int(self.now())
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self.state, handle, ensure_ascii=False)
        self.tools.replace_with_retry(tmp, self.state_path)

    def _candle_path(self, market):
        return os.path.join(self.candle_dir, f"{market}_1d.json")

    def _cached(self, market):
        rows = self.candles.get(market)
        if rows is None:
            try:
                with open(self._candle_path(market), encoding="utf-8") as handle:
                    rows = {int(r["t"]): r for r in json.load(handle)}
            except (OSError, ValueError, TypeError, KeyError):
                rows = {}
            self.candles[market] = rows
        return rows

    def _save_candles(self, market):
        rows = self.candles.get(market) or {}
        keep = [rows[t] for t in sorted(rows)][-CANDLE_KEEP_DAYS:]
        self.candles[market] = {int(r["t"]): r for r in keep}
        tmp = self._candle_path(market) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(keep, handle)
        self.tools.replace_with_retry(tmp, self._candle_path(market))

    # ------------------------------------------------------------------- step
    def next_day_end(self):
        last = int(self.state.get("last_day_end") or 0)
        return last + DAY_SEC if last else int(self.state["first_day_end"])

    def step(self):
        """One worker pass. Idle passes touch nothing (no I/O, no Upbit)."""
        now = self.now()
        if self.state.get("halted"):
            return {"next_delay": IDLE_MAX_SEC, "processed": 0}
        target = self.next_day_end()
        latest = day_floor(now - DECISION_DELAY_SEC)
        if target > latest:
            return {"next_delay": max(1.0, min(IDLE_MAX_SEC, target + DECISION_DELAY_SEC - now)), "processed": 0}
        if now < self._retry_at:
            return {"next_delay": max(1.0, self._retry_at - now), "processed": 0}
        self._pass_start = self.mono()
        errors, pending = self._fetch(target, latest)
        processed = 0
        day_end = target
        if pending:
            # the time budget ran out: keep what came in, fetch the rest next pass
            self._error(f"일봉 조회 이어서 받는 중 ({len(pending)}종목 남음)")
            return self._again(CONTINUE_SEC, processed)
        while day_end <= latest and not self.state.get("halted"):
            if not self._process(day_end, latest, errors, now):
                break
            processed += 1
            day_end += DAY_SEC
        if day_end <= latest and not self.state.get("halted"):
            return self._again(RETRY_SEC, processed)
        self._retry_at = 0.0
        if self.state.get("last_error"):
            self.state.update(last_error="", last_error_at=0)
            self.save()
        end = self.now()
        return {"next_delay": max(1.0, min(IDLE_MAX_SEC, self.next_day_end() + DECISION_DELAY_SEC - end)),
                "processed": processed}

    def _again(self, wait, processed):
        """Retry `wait` seconds after this pass ends (not after it began)."""
        self._retry_at = self.now() + wait
        self.save()  # keeps last_error visible to the progress check
        return {"next_delay": float(wait), "processed": processed}

    def _over_budget(self):
        return self._pass_start is not None and self.mono() - self._pass_start >= self.budget_sec

    def _fetch(self, target, latest):
        """Day candles merged into the cache, within the pass's time budget.
        A market fetched after the latest close is reused, so a retry asks
        only for the failed or not yet fetched ones, and for one whose new
        day's open is still missing but needed for a trade.
        -> ({market: error}, [markets left for later])."""
        first_needed = (target - DAY_SEC) - DAY_SEC * (LOOKBACK + 1)
        if not self.state.get("baseline"):
            first_needed -= DAY_SEC
        count = min(200, (latest - first_needed) // DAY_SEC + 3)
        errors, pending = {}, []
        for market in MARKETS:
            if self._fresh.get(market) == latest and market not in self._need_open:
                continue
            if self._over_budget():
                pending.append(market)
                continue
            try:
                fresh = self.api.day_candles(market, count)
            except Exception as exc:
                errors[market] = str(exc)[:160]
                continue
            rows = self._cached(market)
            for r in fresh or []:
                rows[int(r["t"])] = {"t": int(r["t"]), "o": float(r["o"]), "h": float(r["h"]),
                                     "l": float(r["l"]), "c": float(r["c"]), "v": float(r.get("v", 0) or 0)}
            self._fresh[market] = latest
            try:
                self._save_candles(market)
            except Exception as exc:
                print(f"Stock8 coin S17: candle cache write failed ({market}): {str(exc)[:160]}")
        return errors, pending

    def _signals(self, day_start, errors):
        return {m: (None if m in errors else day_signal(self._cached(m), day_start)) for m in MARKETS}

    def _process(self, day_end, latest, errors, now):
        """Day closing at day_end; fills at the open of the day starting at
        day_end. False = wait (data not there yet): the ledger is left as it
        was (only last_error changes)."""
        if errors and now < day_end + DATA_GIVE_UP_SEC:
            self._error(f"일봉 조회 실패 {len(errors)}종목: {next(iter(errors.values()))}")
            return False
        st = self.state
        baseline = None
        if not st.get("baseline"):
            # The baseline (signals of the day completed just before the
            # ledger was created) is computed from the day candles at the
            # first processed day and stored together with that day, below;
            # the creation itself needs no Upbit call.
            base = self._signals(int(st["start_day_end"]) - DAY_SEC, errors)
            baseline = {"day_end": int(st["start_day_end"]), "markets": {m: _sig_record(s) for m, s in base.items()}}
            prev = {m: bool(s and s["on"]) for m, s in base.items()}
        else:
            prev = dict(st.get("signals") or {})
        sigs = self._signals(day_end - DAY_SEC, errors)
        positions = st.setdefault("positions", {})
        opens = {}
        for m in MARKETS:
            row = None if m in errors else self._cached(m).get(day_end)
            if row and float(row.get("o") or 0) > 0:
                opens[m] = float(row["o"])
        sells = [m for m in MARKETS if m in positions and sigs[m] is not None and not sigs[m]["on"]]
        buys = [m for m in MARKETS if m not in positions and sigs[m] is not None and sigs[m]["on"] and not prev.get(m)]
        missing = {m for m in sells + buys if m not in opens}
        if missing and now < day_end + OPEN_WAIT_SEC:
            self._error("새 일봉 시가 대기 중")
            if day_end == latest:
                self._need_open = missing  # the next pass fetches only these again
            return False
        self._need_open = set()
        if baseline is not None:
            st["baseline"] = baseline
            st["signals"] = dict(prev)
        delay = int(now) - day_end
        late = delay > LATE_SEC
        seen = self._seen([m for m in sells + buys if m in opens]) if day_end == latest else {}
        acts = {}
        for m in sells:
            if m not in opens:
                acts[m] = {"action": "NO_OPEN"}  # sold at a later open (the signal is still OFF)
                continue
            pos = positions.pop(m)
            proceeds = sell_value(pos["qty"], opens[m])
            pnl = proceeds - float(pos["krw"])
            st["cash"] = float(st["cash"]) + proceeds
            st["realized_krw"] = float(st.get("realized_krw") or 0) + pnl
            st.setdefault("trades", []).append({
                **pos, "market": m, "exit_day_end": day_end, "exit_open": opens[m], "exit_fill": sell_fill(opens[m]),
                "exit_seen": seen.get(m), "exit_late": late, "proceeds": proceeds, "pnl": pnl,
                "pnl_pct": pnl / float(pos["krw"]) * 100 if float(pos["krw"]) > 0 else 0.0})
            acts[m] = {"action": "SELL", "fill": sell_fill(opens[m]), "qty": pos["qty"], "krw": proceeds, "pnl": pnl}
        for m in buys:
            if m not in opens:
                acts[m] = {"action": "NO_OPEN"}
                continue
            value = float(st["cash"]) + self._holdings_value(opens, day_end)
            amount = min(value / SLOTS, float(st["cash"]), float(MAX_ORDER_KRW))
            if amount < MIN_ORDER_KRW:
                acts[m] = {"action": "SKIP_SMALL", "krw": amount}
                continue
            qty = buy_qty(amount, opens[m])
            st["cash"] = float(st["cash"]) - amount
            positions[m] = {"qty": qty, "krw": amount, "entry_day_end": day_end, "entry_open": opens[m],
                            "entry_fill": buy_fill(opens[m]), "entry_seen": seen.get(m), "entry_late": late}
            acts[m] = {"action": "BUY", "fill": buy_fill(opens[m]), "qty": qty, "krw": amount}
        for m in MARKETS:
            if sigs[m] is not None:
                st["signals"][m] = bool(sigs[m]["on"])
        equity = float(st["cash"]) + self._holdings_value(opens, day_end)
        peak = max(float(st.get("peak_equity") or SEED_KRW), equity)
        drawdown = equity / peak - 1 if peak > 0 else 0.0
        st.update(equity=equity, peak_equity=peak, drawdown=drawdown,
                  max_drawdown=min(float(st.get("max_drawdown") or 0), drawdown), last_day_end=day_end)
        st.setdefault("equity_days", []).append([day_end, round(equity, 2)])
        st["processed"] = (st.get("processed") or []) + [[day_end, int(now)]]
        del st["processed"][:-PROCESSED_KEPT]
        markets = {}
        for m in MARKETS:
            rec = _sig_record(sigs[m])
            rec["prev"] = "ON" if prev.get(m) else "OFF"
            rec["open"] = opens.get(m)
            if m in acts:
                rec.update(acts[m])
            elif sigs[m] is None:
                rec["action"] = "NO_DATA"
            elif m in positions:
                rec["action"] = "HOLD"
            else:
                rec["action"] = "ON_NOT_HELD" if sigs[m]["on"] else "FLAT"
            if m in seen:
                rec["seen"] = seen[m]
            markets[m] = rec
        halted_now = drawdown < -HALT_DRAWDOWN
        if halted_now:
            st.update(halted=True, halted_at=int(now),
                      halt_reason=f"장부 낙폭 {drawdown * 100:.1f}% (고점 ₩{round(peak):,} → ₩{round(equity):,}), 기준 −{HALT_DRAWDOWN * 100:.0f}%")
        self.save()  # the state is the source of truth; the log follows it
        entry = {"bar_end": day_end, "day": utc_day(day_end - DAY_SEC), "at": int(now), "delay_sec": delay,
                 "late": late, "done_at": int(now), "markets": markets, "cash": round(float(st["cash"]), 2),
                 "equity": round(equity, 2), "drawdown": round(drawdown, 6)}
        try:
            self.tools.append_decision_log(self.decision_log_file, entry, BOOK, now)
        except Exception as exc:
            print(f"Stock8 coin S17: decision log write failed (day {day_end}): {str(exc)[:200]}")
        if halted_now:
            try:
                self.notify(f"⛔ S17 섀도 조기 중단 · {st['halt_reason']} (가상 장부, 주문 없음)")
            except Exception:
                pass
        return True

    def _holdings_value(self, opens, day_end):
        total = 0.0
        for m, pos in (self.state.get("positions") or {}).items():
            price = opens.get(m)
            if not price:
                row = self._cached(m).get(day_end - DAY_SEC)
                price = float(row["c"]) if row else float(pos.get("entry_open") or 0)
            total += sell_value(pos["qty"], price)
        return total

    def _seen(self, markets):
        """The price the worker actually saw (reported beside the open).
        Reference only: skipped once the pass's time budget is spent."""
        if not markets or self._over_budget():
            return {}
        try:
            rows = self.api.ticker(markets)
        except Exception:
            return {}
        out = {}
        for m in markets:
            price = float((rows.get(m) or {}).get("trade_price", 0) or 0)
            if price > 0:
                out[m] = price
        return out

    def _error(self, text):
        self.state["last_error"] = str(text)[:200]
        self.state["last_error_at"] = int(self.now())

    def snapshot(self):
        st = self.state
        return {"rule": RULE, "created_at": st.get("created_at"), "first_day_end": st.get("first_day_end"),
                "last_day_end": st.get("last_day_end"), "equity": st.get("equity"), "cash": st.get("cash"),
                "max_drawdown": st.get("max_drawdown"), "holdings": sorted(st.get("positions") or {}),
                "trades": len(st.get("trades") or []), "halted": bool(st.get("halted")),
                "halt_reason": st.get("halt_reason", ""), "last_error": st.get("last_error", "")}


def _sig_record(sig):
    if sig is None:
        return {"signal": "NA"}
    return {"signal": "ON" if sig["on"] else "OFF", "close": sig["close"], "max20": sig["max20"], "days": sig["days"]}


class CoinS17:
    Shadow = S17Shadow
    BOOK = BOOK
    RULE = RULE
    STATE_FILE = STATE_FILE
    MARKETS = MARKETS
    LOOKBACK = LOOKBACK
    SEED_KRW = SEED_KRW
    DAY_SEC = DAY_SEC
    LATE_SEC = LATE_SEC
    DECISION_DELAY_SEC = DECISION_DELAY_SEC
    HALT_DRAWDOWN = HALT_DRAWDOWN
    FETCH_BUDGET_SEC = FETCH_BUDGET_SEC
    CLIENT_TIMEOUT_SEC = CLIENT_TIMEOUT_SEC
    signal = staticmethod(signal)
    day_signal = staticmethod(day_signal)
    krw_tick = staticmethod(krw_tick)
    buy_fill = staticmethod(buy_fill)
    sell_fill = staticmethod(sell_fill)
    sell_value = staticmethod(sell_value)
    day_floor = staticmethod(day_floor)


Model = CoinS17
