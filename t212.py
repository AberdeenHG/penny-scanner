"""Trading 212 auto-trader for the penny scanner.

Places real orders through the official Trading 212 Public API (beta) when the scanner sends
its own BUY / TAKE PROFIT / SELL / STOP / EXIT alerts. OFF unless T212_ENABLED=on, and it uses
the PRACTICE (demo) account unless T212_MODE=live.

What it does
  BUY alert      → limit buy, pay no more than the alert price + T212_MAX_SLIP (1%), DAY order,
                   sized to T212_PER_TRADE in your account currency (whole shares)
  buy filled     → protective stop-sell (good till cancelled) at the scanner's stop
  TAKE PROFIT    → market-sell half (or 3/4 once target 2 is hit), new stop for the rest
  SELL/STOP/EXIT → cancel the stop, market-sell everything the bot bought
  falling + loss → sells early (see T212_EXIT_LOSS / T212_MAX_LOSS); checked every scanner cycle, in
                   every session, because Trading 212 stop orders may not trigger outside regular hours
  pre/after-hours → market buy with extendedHours (T212_EXTENDED=on); overnight too (T212_OVERNIGHT=on)
  15:55 ET       → sells anything bought before the close (T212_FLAT_BY_CLOSE=on), the plans are intraday
  19:55 ET       → sells anything bought after-hours (half-days: 5 min before each session ends)

Your own holdings (T212_CLOSE_MINE=on, the default; off = the bot never sells your shares)
  SELL/STOP/EXIT alert on a stock you hold → market-sells your shares too (TAKE PROFIT → half)
  SEC black-swan / dilution filing on a stock you hold → sells your shares
  Telegram 'close ABCD' / 'sell half ABCD' → asks you to reply YES, then sells
  Peak watch (with T212_GUARD=on, every T212_WATCH_EVERY_MIN, default 3), from each stock's own
  recent high, never from what you paid:
    peak passed → it ran T212_PEAK_RUN (20%) off its low to a high, is now T212_PEAK_DROP (5%) under
                  that high and fell 3 checks in a row → sell all
    slide       → T212_SLIDE (8%) under its high of the last 2 days, T212_SLIDE_FALLS (4) lower prices
                  in a row and no new high for 30 min → sell all
  Shares in pies and tickers in T212_GUARD_SKIP are never sold. Only during US trading sessions.
  Pause / resume from Telegram: 'autoclose off' / 'autoclose on' (the bot pins the switch in your chat,
  both scanners read the pin within 2 minutes; your 'close ABCD' requests still work while paused).

Settings (GitHub → Settings → Secrets and variables → Actions)
  secrets:   T212_API_KEY, T212_API_SECRET
  variables: T212_ENABLED      on | off (default off)        — the kill switch
             T212_MODE         practice | live (default practice)
             T212_PER_TRADE    money per trade, account currency (default 50)
             T212_MAX_TRADES   new buys per scanner per day (default 5)
             T212_MAX_OPEN     positions open at once per scanner (default 3)
             T212_SIGNALS      which alerts buy: BUY, EARLY, ENTER, WATCH (default BUY,EARLY)
                               EARLY = the bot's own day-trade entry on any up-move alert (parabolic,
                               runner, black swan up, overnight, ENTER?): only while the stock is up
                               T212_EARLY_MIN_GAIN..T212_EARLY_MAX_GAIN on the day (10%..60%, so it doesn't
                               chase a +150% spike), holding above VWAP but not stretched more than
                               T212_EARLY_MAX_VWAP (15%) over it, no bad news / wide spread / SEC pump risk.
             T212_LIVE_UNPROVEN  on to also allow ENTER/WATCH buys with real money (default off)
             EARLY waits for the pullback: after the alert it watches the stock and buys only once it has
                               dipped T212_PB_MIN (3%)..T212_PB_MAX (12%) from the burst high, held VWAP, and
                               turned back up T212_PB_TURN (2%) off the low, still under the high. The stop goes
                               just under that pullback low. Gives up after T212_PB_WAIT_MIN (60) or if VWAP breaks.
                               Only for alerts in T212_EARLY_GROUPS (default 'early breakout', the one setup with
                               a positive paper record so far; 'any' = every up-move alert).
             SURGE = buy a stock that is rising very fast RIGHT NOW (parabolic / black swan up / runner),
                               no pullback wait: up at least T212_SURGE_MIN_GAIN (20%) on the day and
                               T212_SURGE_MIN_15M (10%) in the last 15 min, above VWAP, within T212_SURGE_NEAR_HIGH (3%)
                               of the day's high, not past T212_SURGE_MAX_GAIN (+300%), no bad news / wide spread /
                               SEC pump risk. Sized at T212_SURGE_SIZE (0.5) of T212_PER_TRADE. Stop T212_SURGE_STOP (4%)
                               under the buy. Exits are quicker than other trades: from +T212_SURGE_LOCK_START (3%)
                               the stop goes to breakeven and it sells on a T212_SURGE_TRAIL (4%) drop from the peak;
                               sold if not up 2% after T212_SURGE_TIME_MIN (10). Add SURGE to T212_SIGNALS to use it;
                               with real money it also needs T212_LIVE_UNPROVEN=on (it has no track record yet).
                               If both SURGE and EARLY are on, a stock that qualifies as a surge is bought at once,
                               otherwise the EARLY pullback rule still applies.
             Profit lock (every bot trade): once up T212_LOCK_START (5%) the stop moves to breakeven, and
                               it sells when the price drops T212_LOCK_TRAIL (4%) from its peak.
             Time stop (EARLY trades): sold if not up T212_TIME_MIN_GAIN (2%) after T212_TIME_STOP_MIN (30).
             T212_EXTENDED     on to also trade pre-market and after-hours (market orders: the API takes
                               no limit orders outside regular hours).
             T212_EXIT_LOSS    sell early when down this much from the buy price AND still falling over
                               the last T212_EXIT_FALLS checks (default 0.03 = 3%, 3 checks)
             T212_MAX_LOSS     sell at once when down this much, falling or not (default 0.06 = 6%)
                               Tighter outside regular hours: T212_EXT_EXIT_LOSS / T212_EXT_MAX_LOSS for
                               pre-market and after-hours (2.5% / 5%), T212_NIGHT_EXIT_LOSS / T212_NIGHT_MAX_LOSS
                               overnight (2% / 4%). The stop order placed at buy time is never wider than
                               that session's max loss.
             T212_OVERNIGHT    on to also buy in the overnight session (only stocks Trading 212 offers 24/5,
                               market orders, T212_OVERNIGHT_SIZE of the normal amount, default 0.5)
             T212_MAX_SLIP     highest % over the alert price to pay (default 0.01)
             T212_BUY_TIMEOUT_MIN  cancel an unfilled buy after this many minutes (default 5)
             T212_FLAT_BY_CLOSE    on | off (default on)

Portfolio guard (your own holdings, separate from the bot's trades)
  T212_GUARD          off | warn | on (default off). on = keeps a trailing stop-sell on every holding;
                      warn = only messages you when a holding falls through its stop level
  T212_GUARD_PCT      how far below the highest price seen the stop sits (default 0.10 = 10%)
  T212_GUARD_SKIP     tickers to leave alone, e.g. AUID,TSLA
  The stop only ever moves UP (it follows new highs) and is re-placed if you cancel it. Shares in pies,
  and positions opened today (e.g. the bot's own buys), are not touched. Run it in ONE scanner only.

Safety: order requests are never retried (the API is not idempotent, a retry can buy twice);
an unclear result is checked against your positions on the next cycle instead.
"""
from __future__ import annotations

import logging
import math
from types import SimpleNamespace
import os
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("t212")
NY = ZoneInfo("America/New_York")
HOSTS = {"practice": "https://demo.trading212.com", "live": "https://live.trading212.com"}
BUY_KINDS = ("BUY", "ENTRY", "PARABOLIC", "BLACKSWAN", "RUNNER")
SELL_ALL_KINDS = ("STOP", "SELL", "EXIT")
# seconds between calls, from the API docs (per account)
MIN_GAP = {"positions": 1.1, "summary": 5.1, "instruments": 50.5, "limit": 2.1, "stop": 2.1, "order": 1.1,
           "history": 3.1}
UK = ZoneInfo("Europe/London")


def default_session(ts: float) -> str | None:
    """US sessions by the clock (no holidays); the scanner passes its own session_at instead."""
    t = datetime.fromtimestamp(ts, NY)
    if t.weekday() >= 5:
        return None
    hm = (t.hour, t.minute)
    if (4, 0) <= hm < (9, 30):
        return "premarket"
    if (9, 30) <= hm < (16, 0):
        return "regular"
    if (16, 0) <= hm < (20, 0):
        return "afterhours"
    return None


class OrderUnclear(Exception):
    """An order request whose result we can't know (timeout, 5xx). Never retried."""


class ApiError(Exception):
    def __init__(self, status: int, text: str) -> None:
        super().__init__(f"HTTP {status}: {text[:200]}")
        self.status, self.text = status, text


def _on(env, name, default="off") -> bool:
    return (env.get(name) or default).strip().lower() in ("on", "true", "yes", "1")


def _num(env, name, default: float) -> float:
    try:
        return float(env.get(name) or default)
    except ValueError:
        return default


def fp(p: float | None) -> str:
    if p is None:
        return "?"
    return f"${p:.4f}" if p < 1 else f"${p:.2f}"


def tick_round(price: float) -> float:
    """US price increments: $0.0001 under $1, $0.01 from $1."""
    return round(price, 4) if price < 1 else round(price, 2)


class Api:
    def __init__(self, mode: str, key: str, secret: str, session: requests.Session | None = None) -> None:
        self.base = HOSTS[mode]
        self.s = session or requests.Session()
        # pasted values often carry stray spaces / line breaks, which Trading 212 rejects with 401
        key, secret = "".join((key or "").split()), "".join((secret or "").split())
        self.s.auth = (key, secret)  # HTTP Basic: key is the username, secret the password
        self.swapped = False
        self.auth_ok: bool | None = None
        self.last: dict[str, float] = {}
        log.info("Trading 212 key: %d characters, secret: %d characters (values never logged)",
                 len(key), len(secret))

    def _unauthorised(self) -> bool:
        """After a 401, try once with key and secret swapped (pasted into each other's boxes).
        True when it's worth retrying the request."""
        if self.auth_ok or self.swapped:
            return False
        self.swapped = True
        self.s.auth = (self.s.auth[1], self.s.auth[0])
        log.warning("Trading 212 said 401 (unauthorised); trying with key and secret swapped")
        return True

    def _ok(self) -> None:
        if not self.auth_ok:
            self.auth_ok = True
            log.info("Trading 212 accepted the API key%s",
                     " (T212_API_KEY and T212_API_SECRET are swapped in GitHub, fix when convenient)"
                     if self.swapped else "")

    def _wait(self, bucket: str) -> None:
        gap = MIN_GAP.get(bucket, 0)
        dt = time.time() - self.last.get(bucket, 0)
        if dt < gap:
            time.sleep(gap - dt)
        self.last[bucket] = time.time()

    def get(self, path: str, bucket: str, params: dict | None = None):
        for attempt in range(3):          # reads are safe to retry
            self._wait(bucket)
            try:
                r = self.s.get(self.base + path, params=params, timeout=15)
            except requests.RequestException as e:
                if attempt == 2:
                    raise ApiError(0, str(e))
                time.sleep(2)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(3 * (attempt + 1))
                continue
            if r.status_code == 401 and self._unauthorised():
                continue
            if r.status_code >= 400:
                raise ApiError(r.status_code, r.text)
            self._ok()
            return r.json() if r.content else None
        raise ApiError(429, "rate limited")

    def post(self, path: str, body: dict, bucket: str):
        """Order placement: exactly one attempt."""
        self._wait(bucket)
        try:
            r = self.s.post(self.base + path, json=body, timeout=20)
        except requests.RequestException as e:
            raise OrderUnclear(str(e))
        if r.status_code >= 500:
            raise OrderUnclear(f"HTTP {r.status_code}")
        if r.status_code >= 400:
            raise ApiError(r.status_code, r.text)
        return r.json() if r.content else {}

    def delete(self, path: str) -> bool:
        """Cancel an order. True if cancelled or already gone."""
        try:
            r = self.s.delete(self.base + path, timeout=15)
        except requests.RequestException:
            return False
        return r.status_code < 300 or r.status_code == 404

    # endpoints
    def summary(self):
        return self.get("/api/v0/equity/account/summary", "summary")

    def instruments(self):
        return self.get("/api/v0/equity/metadata/instruments", "instruments")

    def positions(self, ticker: str | None = None) -> list:
        return self.get("/api/v0/equity/positions", "positions", {"ticker": ticker} if ticker else None) or []

    def history_orders(self, pages: int = 4) -> list:
        """Filled and cancelled orders, newest first (needs the key's History - Orders permission)."""
        out, path, params = [], "/api/v0/equity/history/orders", {"limit": 50}
        for _ in range(pages):
            data = self.get(path, "history", params) or {}
            out += data.get("items") or []
            nxt = data.get("nextPagePath")
            if not nxt:
                break
            path, params = nxt, None
        return out

    def active_orders(self) -> list:
        return self.get("/api/v0/equity/orders", "order") or []

    def limit(self, ticker, qty, price):
        return self.post("/api/v0/equity/orders/limit", {"ticker": ticker, "quantity": qty,
                                                         "limitPrice": price, "timeValidity": "DAY"}, "limit")

    def market(self, ticker, qty, extended=False):
        return self.post("/api/v0/equity/orders/market",
                         {"ticker": ticker, "quantity": qty, "extendedHours": extended}, "market")

    def stop(self, ticker, qty, price):
        return self.post("/api/v0/equity/orders/stop", {"ticker": ticker, "quantity": qty, "stopPrice": price,
                                                        "timeValidity": "GOOD_TILL_CANCEL"}, "stop")

    def cancel(self, order_id) -> bool:
        return self.delete(f"/api/v0/equity/orders/{order_id}")


class Trader:
    def __init__(self, env=None, api: Api | None = None, notify=None, state: dict | None = None,
                 fx_fetch=None, clock=time.time, session_fn=None, filings_fn=None, risk_fn=None,
                 classify_fn=None, info_fn=None) -> None:
        env = os.environ if env is None else env
        self.enabled = _on(env, "T212_ENABLED")
        self.mode = "live" if (env.get("T212_MODE") or "").strip().lower() == "live" else "practice"
        key, secret = env.get("T212_API_KEY") or "", env.get("T212_API_SECRET") or ""
        if self.enabled and not (key and secret) and api is None:
            log.warning("T212_ENABLED is on but T212_API_KEY / T212_API_SECRET are missing — auto-trading off")
            self.enabled = False
        self.guard_mode = (env.get("T212_GUARD") or "off").strip().lower()
        if self.guard_mode not in ("on", "warn"):
            self.guard_mode = "off"
        if self.guard_mode != "off" and not (key and secret) and api is None:
            log.warning("T212_GUARD is set but T212_API_KEY / T212_API_SECRET are missing — guard off")
            self.guard_mode = "off"
        self.close_mine_on = self.close_mine_env = _on(env, "T212_CLOSE_MINE", "on")   # the scanner can pause it
        self.watch_every = _num(env, "T212_WATCH_EVERY_MIN", 3) * 60
        self.peak_run = _num(env, "T212_PEAK_RUN", 0.20)
        self.peak_drop = _num(env, "T212_PEAK_DROP", 0.05)
        self.peak_falls = max(2, int(_num(env, "T212_PEAK_FALLS", 3)))
        self.slide = _num(env, "T212_SLIDE", 0.08)
        self.slide_falls = max(2, int(_num(env, "T212_SLIDE_FALLS", 4)))
        self.slide_calm = _num(env, "T212_SLIDE_NO_HIGH_MIN", 30) * 60
        self.guard_pct = _num(env, "T212_GUARD_PCT", 0.10)
        self.guard_every = _num(env, "T212_GUARD_EVERY_MIN", 10) * 60
        self.guard_skip = {x.strip().upper().split("_")[0] for x in (env.get("T212_GUARD_SKIP") or "").split(",")
                           if x.strip()}
        self.api = api or (Api(self.mode, key, secret) if (self.enabled or self.guard_mode != "off") else None)
        self.per_trade = _num(env, "T212_PER_TRADE", 50)
        self.max_trades = int(_num(env, "T212_MAX_TRADES", 5))
        self.max_open = int(_num(env, "T212_MAX_OPEN", 3))
        self.signals = {x.strip().upper().rstrip("?") for x in (env.get("T212_SIGNALS") or "BUY,EARLY").split(",")
                        if x.strip()}
        if self.mode == "live" and not _on(env, "T212_LIVE_UNPROVEN"):
            self.signals &= {"BUY", "EARLY"}   # real money: proven BUY calls and the bot's own EARLY rule
        self.early_min = _num(env, "T212_EARLY_MIN_GAIN", 0.10)
        self.early_max = _num(env, "T212_EARLY_MAX_GAIN", 0.60)
        self.early_vwap = _num(env, "T212_EARLY_MAX_VWAP", 0.15)
        self.early_groups = {x.strip().lower() for x in (env.get("T212_EARLY_GROUPS") or "early breakout").split(",")
                             if x.strip()}
        self.pb_min = _num(env, "T212_PB_MIN", 0.03)
        self.pb_max = _num(env, "T212_PB_MAX", 0.12)
        self.pb_turn = _num(env, "T212_PB_TURN", 0.02)
        self.pb_wait = _num(env, "T212_PB_WAIT_MIN", 60) * 60
        # SURGE: buy a stock rising very fast at once (no pullback wait), sell quickly near the peak
        self.surge_min = _num(env, "T212_SURGE_MIN_GAIN", 0.20)
        self.surge_max = _num(env, "T212_SURGE_MAX_GAIN", 3.00)
        self.surge_15m = _num(env, "T212_SURGE_MIN_15M", 0.10)
        self.surge_near_high = _num(env, "T212_SURGE_NEAR_HIGH", 0.03)
        self.surge_stop = _num(env, "T212_SURGE_STOP", 0.04)
        self.surge_size = _num(env, "T212_SURGE_SIZE", 0.5)
        self.surge_lock = _num(env, "T212_SURGE_LOCK_START", 0.03)
        self.surge_trail = _num(env, "T212_SURGE_TRAIL", 0.04)
        self.surge_time = _num(env, "T212_SURGE_TIME_MIN", 10) * 60
        self.lock_start = _num(env, "T212_LOCK_START", 0.05)
        self.lock_trail = _num(env, "T212_LOCK_TRAIL", 0.04)
        self.time_stop = _num(env, "T212_TIME_STOP_MIN", 30) * 60
        self.time_gain = _num(env, "T212_TIME_MIN_GAIN", 0.02)
        self.extended = _on(env, "T212_EXTENDED")
        self.overnight = _on(env, "T212_OVERNIGHT")
        self.night_size = _num(env, "T212_OVERNIGHT_SIZE", 0.5)
        # (sell early when down this much AND falling, sell at once when down this much) per session:
        # tighter outside regular hours, where spreads are wider and Trading 212 stop orders may not trigger
        self.limits = {
            "regular": (_num(env, "T212_EXIT_LOSS", 0.03), _num(env, "T212_MAX_LOSS", 0.06)),
            "premarket": (_num(env, "T212_EXT_EXIT_LOSS", 0.025), _num(env, "T212_EXT_MAX_LOSS", 0.05)),
            "afterhours": (_num(env, "T212_EXT_EXIT_LOSS", 0.025), _num(env, "T212_EXT_MAX_LOSS", 0.05)),
            "overnight": (_num(env, "T212_NIGHT_EXIT_LOSS", 0.02), _num(env, "T212_NIGHT_MAX_LOSS", 0.04)),
        }
        self.exit_loss, self.max_loss = self.limits["regular"]
        self.exit_falls = max(2, int(_num(env, "T212_EXIT_FALLS", 3)))
        self.slip = _num(env, "T212_MAX_SLIP", 0.01)
        self.buy_timeout = _num(env, "T212_BUY_TIMEOUT_MIN", 5) * 60
        self.flat_by_close = _on(env, "T212_FLAT_BY_CLOSE", "on")
        self.notify = notify or (lambda text: None)
        self.fx_fetch = fx_fetch or yahoo_fx
        self.clock = clock
        self.session_fn = session_fn or default_session   # the scanner passes its own (holidays, half-days)
        # SEC watch (the scanner passes these): a ticker's filing history, its pump-risk flags before a buy,
        # and how to grade one filing
        self.filings_fn, self.risk_fn, self.classify_fn = filings_fn, risk_fn, classify_fn
        self.info_fn = info_fn            # sym -> {day_gain, last, vwap, g15} from the scanner, for EARLY buys
        self.sec_every = _num(env, "T212_SEC_EVERY_MIN", 30) * 60
        self.sec_watch_on = _on(env, "T212_SEC_WATCH", "on")
        self.state: dict = {}
        self.attach(state if state is not None else {})
        self.tickers: dict[str, dict] | None = None
        self.currency: str | None = None
        self.fx: tuple[float, float] | None = None   # (rate, fetched at)
        self.label = "practice" if self.mode == "practice" else "REAL MONEY"
        if self.enabled:
            log.info("Trading 212 auto-trading ON (%s) · %.0f per trade · signals %s",
                     self.mode, self.per_trade, ",".join(sorted(self.signals)) or "none")

    # ── state ────────────────────────────────────────────────────────────
    def attach(self, state: dict) -> None:
        """state = the scanner's state dict; the bot keeps its own part under "t212"."""
        self.state = state
        book = state.setdefault("t212", {})
        book.setdefault("pos", {})
        book.setdefault("days", {})
        book.setdefault("log", [])
        book.setdefault("guard", {})
        book.setdefault("sec_seen", {})
        book.setdefault("watch", {})
        book.setdefault("pullback", {})

    def journal(self, what: str, sym: str, qty: float, price: float | None, session: str | None,
                entry: float | None = None) -> None:
        """The bot's own trade diary (kept 7 days) for 'what did the co-trader buy today?'."""
        j = self.book.setdefault("journal", [])
        j.append({"t": self.clock(), "what": what, "sym": sym, "qty": qty, "price": price, "session": session,
                  "entry": entry})
        cut = self.clock() - 7 * 86400
        self.book["journal"] = [e for e in j if e["t"] >= cut][-300:]

    @property
    def book(self) -> dict:
        return self.state["t212"]

    def today(self) -> str:
        return datetime.fromtimestamp(self.clock(), NY).date().isoformat()

    def record(self, text: str) -> None:
        self.book["log"] = (self.book["log"] + [f"{datetime.fromtimestamp(self.clock(), NY):%m-%d %H:%M} {text}"])[-100:]
        log.info("T212 %s", text)

    # ── lookups ──────────────────────────────────────────────────────────
    def ticker_for(self, sym: str) -> dict | None:
        if self.tickers is None:
            rows = self.api.instruments() or []
            self.tickers = {}
            for r in rows:
                t = r.get("ticker") or ""
                if r.get("type") == "STOCK" and t.endswith("_US_EQ") and r.get("shortName"):
                    self.tickers.setdefault(r["shortName"].upper(), r)
            log.info("Trading 212: %d US stocks tradable", len(self.tickers))
        return self.tickers.get(sym.upper())

    def account_currency(self) -> str:
        if not self.currency:
            self.currency = ((self.api.summary() or {}).get("currency") or "GBP").upper()
        return self.currency

    def usd_per_unit(self) -> float | None:
        cur = self.account_currency()
        if cur == "USD":
            return 1.0
        if self.fx and self.clock() - self.fx[1] < 1800:
            return self.fx[0]
        rate = self.fx_fetch(cur)
        if rate:
            self.fx = (rate, self.clock())
        return rate

    def position(self, ticker: str) -> dict:
        for p in self.api.positions(ticker):
            if (p.get("instrument") or {}).get("ticker", ticker) == ticker:
                return p
        return {}

    def held_qty(self, ticker: str) -> tuple[float, float]:
        """(total shares owned, shares free to sell) for one ticker."""
        p = self.position(ticker)
        return float(p.get("quantity") or 0), float(p.get("quantityAvailableForTrading") or 0)

    # ── the alert hook ───────────────────────────────────────────────────
    def on_alert(self, al, plan: dict | None, session: str | None) -> list[str]:
        """Called just before an alert is sent. Returns lines to add to that alert."""
        if not self.enabled or not al.symbol or al.symbol == "TEST":
            return []
        try:
            if al.kind in SELL_ALL_KINDS or al.kind == "TRIM":
                rec = self.book["pos"].get(al.symbol)
                cap = float(rec.get("before") or 0) if rec else None   # yours = what you held before the bot
                if al.kind == "TRIM":
                    part = 0.75 if (plan or {}).get("t2_hit") else 0.5
                    lines = self.exit(al.symbol, part, "take profit", plan, session)
                    return lines + self.close_mine(al.symbol, 0.5, "take-profit alert", session, cap=cap)
                lines = self.exit(al.symbol, 1.0, al.kind.lower(), plan, session)
                return lines + self.close_mine(al.symbol, 1.0, f"{al.kind.lower()} alert", session, cap=cap)
            if al.kind in BUY_KINDS:
                return self.enter(al, plan, session)
        except ApiError as e:
            self.record(f"{al.symbol} error {e}")
            return [f"🤖 Trading 212 ({self.label}): error, nothing done — {short_error(e)}"]
        return []

    def signal_of(self, al) -> str | None:
        if al.call == "BUY":
            return "BUY"
        if al.kind == "ENTRY":
            return "ENTER"
        if al.call == "WATCH":
            return "WATCH"
        return None

    EARLY_KINDS = ("PARABOLIC", "RUNNER", "BLACKSWAN", "OVERNIGHT", "ENTRY", "BUY")

    def early(self, al, session: str | None) -> tuple[bool, str]:
        """The bot's own day-trade entry: (buy?, why not). Early in the move, holding above VWAP, not stretched."""
        if al.kind not in self.EARLY_KINDS:
            return False, ""
        groups = {g.lower() for g in (getattr(al, "groups", None) or [])}
        if "any" not in self.early_groups and not groups & self.early_groups:
            return False, ""                           # not a setup with a winning record: don't trade it
        said = " ".join(getattr(al, "decision", []) or []).lower()
        if "bad news" in said or "too wide" in said:
            return False, "bad news or wide spread"
        info = self.info_fn(al.symbol) if self.info_fn else None
        if not info or info.get("day_gain") is None:
            return False, ""
        g, last, vwap = info["day_gain"], info.get("last") or al.price, info.get("vwap")
        if g < self.early_min:
            return False, ""
        if g > self.early_max:
            return False, f"already +{g * 100:.0f}% today, too late to chase (max +{self.early_max * 100:.0f}%)"
        if vwap and last:
            if last < vwap * 0.99:
                return False, "below VWAP, the move is fading"
            if last > vwap * (1 + self.early_vwap):
                return False, f"{(last / vwap - 1) * 100:.0f}% over VWAP, too stretched"
        return True, ""

    SURGE_KINDS = ("PARABOLIC", "BLACKSWAN", "RUNNER")

    def surge(self, al, session: str | None) -> tuple[dict | None, str]:
        """SURGE: (plan to buy now, why not). The stock is rising very fast right now and still at its high."""
        if al.kind not in self.SURGE_KINDS:
            return None, ""
        said = " ".join(getattr(al, "decision", []) or []).lower()
        if "bad news" in said or "too wide" in said:
            return None, "bad news or wide spread"
        info = (self.info_fn(al.symbol) if self.info_fn else None) or {}
        g, g15 = info.get("day_gain"), info.get("g15")
        last, vwap, hod = info.get("last") or al.price, info.get("vwap"), info.get("hod")
        if g is None or g15 is None or not last or session not in self.limits:
            return None, ""
        if g < self.surge_min or g15 < self.surge_15m:
            return None, ""                             # not a fast mover (yet)
        if g > self.surge_max:
            return None, f"already +{g * 100:.0f}% today, past the surge limit (+{self.surge_max * 100:.0f}%)"
        if vwap and last < vwap:
            return None, "below VWAP, the surge is fading"
        if hod and last < hod * (1 - self.surge_near_high):
            return None, f"{(1 - last / hod) * 100:.0f}% off the day's high, the surge has stalled"
        stop = tick_round(last * (1 - self.surge_stop))
        return {"open": True, "entry": last, "stop": stop, "why": f"+{g * 100:.0f}% today, +{g15 * 100:.0f}% in 15 min"}, ""

    def enter(self, al, plan: dict | None, session: str | None, pulled: bool = False,
              kind: str | None = None) -> list[str]:
        sym, sig = al.symbol, (kind or ("EARLY" if pulled else self.signal_of(al)))
        pre = f"🤖 Trading 212 ({self.label}):"
        if sym in self.book["pos"]:
            return []                                   # already in it
        if sig not in self.signals and not pulled and not kind and "SURGE" in self.signals:
            sp, why = self.surge(al, session)
            if sp:
                al.price = sp["entry"]
                return self.enter(al, sp, session, kind="SURGE")
            if why and "EARLY" not in self.signals:
                return [f"{pre} no surge buy: {why}"]
        if sig not in self.signals and not pulled and not kind:
            if "EARLY" not in self.signals:
                return []
            ok, why = self.early(al, session)
            if not ok:
                return [f"{pre} no early buy: {why}"] if why else []
            info = self.info_fn(sym) or {}
            price = info.get("last") or al.price
            if not price or session not in self.limits:
                return []
            if sym not in self.book["pullback"]:
                self.book["pullback"][sym] = {"t": self.clock(), "hi": price, "lo": None, "session": session}
            return [f"{pre} early setup: not chasing the spike, buying on the first pullback that holds "
                    f"(dip {self.pb_min * 100:.0f}-{self.pb_max * 100:.0f}% from the high, then a turn up)"]
        if not plan or not plan.get("open") or not plan.get("stop"):
            return [f"{pre} no stop in the plan, not buying"]
        price = al.price or plan.get("entry")
        if not price or plan["stop"] >= price:
            return [f"{pre} stop is not below the price, not buying"]
        if session not in ("regular", "premarket", "afterhours", "overnight"):
            return [f"{pre} skipped, US market closed"]
        if session in ("premarket", "afterhours") and not self.extended:
            return [f"{pre} skipped, buys only in regular US hours (T212_EXTENDED is off)"]
        if session == "overnight" and not self.overnight:
            return [f"{pre} skipped, no overnight buys (T212_OVERNIGHT is off)"]
        if self.book["days"].get(self.today(), 0) >= self.max_trades:
            return [f"{pre} skipped, daily limit of {self.max_trades} buys reached"]
        if len(self.book["pos"]) >= self.max_open:
            return [f"{pre} skipped, already {len(self.book['pos'])} positions open (max {self.max_open})"]
        inst = self.ticker_for(sym)
        if not inst:
            return [f"{pre} {sym} isn't available on Trading 212, skipped"]
        if self.risk_fn:
            try:
                flags = self.risk_fn(sym)
            except Exception as e:  # noqa: BLE001 — a lookup problem must not block the alert
                log.warning("SEC check for %s failed: %s", sym, e)
                flags = None
            if flags:
                return [f"{pre} skipped, SEC pump-risk: " + "; ".join(flags)]
        rate = self.usd_per_unit()
        if not rate:
            return [f"{pre} couldn't get the exchange rate, not buying"]
        limit = tick_round(price * (1 + self.slip))
        budget = self.per_trade * (self.night_size if session == "overnight" else 1)
        if sig == "SURGE":
            budget *= self.surge_size
        qty = math.floor(budget * rate / limit)
        if inst.get("maxOpenQuantity"):
            qty = min(qty, int(inst["maxOpenQuantity"]))
        if qty < 1:
            return [f"{pre} {budget:.0f} {self.currency} buys less than one share, skipped"]
        ticker = inst["ticker"]
        before, _ = self.held_qty(ticker)
        rec = {"sym": sym, "ticker": ticker, "want": qty, "before": before, "qty": 0, "ts": self.clock(), "kind": sig,
               "stop": tick_round(max(plan["stop"], price * (1 - self.limits[session][1]))), "status": "pending", "id": None, "stop_id": None, "closing": 0.0,
               "unclear": 0, "session": session, "entry": price, "prices": []}
        try:
            if session == "regular":
                o = self.api.limit(ticker, qty, limit)
                how = f"limit buy {qty:,} shares, pay no more than {fp(limit)}"
            else:
                o = self.api.market(ticker, qty, extended=True)
                how = f"market buy {qty:,} shares ({session})"
            rec["id"] = o.get("id")
        except OrderUnclear as e:
            rec["status"] = "unclear"
            how = f"buy of {qty:,} shares sent, reply unclear ({e}); checking next cycle, NOT resending"
        except ApiError as e:
            self.record(f"{sym} buy refused {e}")
            return [f"{pre} buy refused — {short_error(e)}"]
        self.book["pos"][sym] = rec
        days = self.book["days"]
        days[self.today()] = days.get(self.today(), 0) + 1
        for d in [d for d in days if d != self.today()]:
            days.pop(d)
        self.record(f"{sym} {how}")
        self.journal("buy sent", sym, qty, price, session)
        tag = {"EARLY": "pullback entry: ", "SURGE": f"surge entry ({plan.get('why', 'fast mover')}): "}.get(sig, "")
        lock, trail = (self.surge_lock, self.surge_trail) if sig == "SURGE" else (self.lock_start, self.lock_trail)
        return [f"{pre} {tag}{how} (~{qty * limit / rate:,.0f} {self.currency}) · stop {fp(rec['stop'])} goes in once "
                f"filled · from +{lock * 100:.0f}% it sells on a {trail * 100:.0f}% drop from the peak"]

    def exit(self, sym: str, part: float, why: str, plan: dict | None, session: str | None) -> list[str]:
        rec = self.book["pos"].get(sym)
        if not rec:
            return []
        pre = f"🤖 Trading 212 ({self.label}):"
        if plan and plan.get("stop"):
            rec["stop"] = max(rec["stop"], tick_round(plan["stop"]))   # stop may move up, never down
        if rec["status"] != "filled":
            # not (fully) bought yet: cancel the buy; any part-fill is sold when the next check finds it
            if rec.get("id"):
                self.api.cancel(rec["id"])
            rec["closing"] = 1.0
            self.record(f"{sym} {why}: buy cancelled before fill")
            return [f"{pre} {why}: unfilled buy cancelled"]
        sold = self.sell(rec, part, session)
        if sold is None:
            return [f"{pre} {why}: couldn't sell yet (shares locked), will retry next cycle"]
        left = rec["qty"]
        msg = f"{pre} {why}: sold {sold:,.0f} shares at market"
        if left > 0:
            msg += f", {left:,.0f} left with stop {fp(rec['stop'])}"
        return [msg]

    def sell(self, rec: dict, part: float, session: str | None) -> float | None:
        """Cancel the protective stop, market-sell `part` of what the bot holds, re-protect the rest.
        Returns shares sold, or None if the shares couldn't be freed."""
        if rec.get("stop_id"):
            self.api.cancel(rec["stop_id"])
            rec["stop_id"] = None
        total, free = 0.0, 0.0
        for _ in range(4):                      # a cancelled stop takes a moment to release the shares
            total, free = self.held_qty(rec["ticker"])
            if free >= min(rec["qty"], total - rec["before"]):
                break
            time.sleep(1.5)
        mine = max(0.0, min(rec["qty"], total - rec["before"]))   # never touch shares you held before
        if mine <= 0:
            self.close(rec, "no shares left (stop may have filled)")
            return 0.0
        n = mine if part >= 1 or mine < 2 else max(1, math.floor(mine * part))
        n = min(n, free)
        if n <= 0:
            rec["closing"] = max(rec.get("closing", 0.0), part)
            return None
        try:
            self.api.market(rec["ticker"], -n, extended=session not in (None, "regular"))
        except OrderUnclear as e:
            rec["closing"] = max(rec.get("closing", 0.0), part)
            self.record(f"{rec['sym']} sell reply unclear ({e}), checking next cycle")
            return None
        rec["qty"] = mine - n
        rec["closing"] = 0.0
        self.record(f"{rec['sym']} sold {n:g}")
        self.journal("sold", rec["sym"], n, float(self.position(rec["ticker"]).get("currentPrice") or 0) or None,
                     session, entry=rec.get("entry"))
        if rec["qty"] <= 0:
            self.close(rec, "sold")
        else:
            self.protect(rec)
        return n

    def protect(self, rec: dict) -> None:
        try:
            o = self.api.stop(rec["ticker"], -rec["qty"], rec["stop"])
            rec["stop_id"] = o.get("id")
        except (ApiError, OrderUnclear) as e:
            self.record(f"{rec['sym']} stop order failed {e}")
            self.notify(f"🤖⚠️ Trading 212: couldn't place the stop for {rec['sym']} ({short_error(e)}). "
                        f"Set a stop at {fp(rec['stop'])} yourself.")

    def close(self, rec: dict, why: str) -> None:
        self.book["pos"].pop(rec["sym"], None)
        self.record(f"{rec['sym']} closed: {why}")

    # ── every scanner cycle ──────────────────────────────────────────────
    def tick(self, session: str | None) -> None:
        if self.sec_watch_on and self.filings_fn and self.classify_fn and (self.enabled or self.guard_mode != "off"):
            try:
                self.sec_watch(session)
            except Exception as e:  # noqa: BLE001 — never let the SEC side stop trading checks
                log.warning("SEC watch failed: %s", e)
        if self.guard_mode == "on" and self.close_mine_on:
            try:
                self.watch_mine(session)
            except ApiError as e:
                log.warning("Peak watch failed: %s", e)
        if self.guard_mode != "off":
            try:
                self.guard()
            except ApiError as e:
                log.warning("Portfolio guard check failed: %s", e)
        if self.enabled and self.book["pullback"]:
            try:
                self.pullbacks(session)
            except ApiError as e:
                log.warning("Pullback check failed: %s", e)
        if not self.enabled or not self.book["pos"]:
            return
        try:
            active = {o.get("id"): o for o in self.api.active_orders()}
            for sym, rec in list(self.book["pos"].items()):
                self.check(rec, active, session)
            ending = self.session_ending() if self.flat_by_close else None
            if ending:
                for rec in list(self.book["pos"].values()):
                    # regular close: sell what was bought pre-market or in the day; after-hours close: the rest
                    if (rec["status"] == "filled" and rec["qty"] > 0
                            and (ending == "afterhours" or rec.get("session") != "afterhours")):
                        sold = self.sell(rec, 1.0, ending)
                        if sold:
                            what = "after-hours close" if ending == "afterhours" else "closing time"
                            self.notify(f"🤖 Trading 212 ({self.label}): {what}, sold {sold:,.0f} {rec['sym']}")
        except ApiError as e:
            log.warning("Trading 212 check failed: %s", e)

    def session_ending(self) -> str | None:
        """'regular' or 'afterhours' in that session's last 5 minutes, else None."""
        now = self.clock()
        s = self.session_fn(now)
        return s if s in ("regular", "afterhours") and self.session_fn(now + 300) != s else None

    def check(self, rec: dict, active: dict, session: str | None) -> None:
        sym = rec["sym"]
        total, _ = self.held_qty(rec["ticker"])
        got = max(0.0, total - rec["before"])
        if rec["status"] in ("pending", "unclear"):
            still_open = rec.get("id") in active if rec.get("id") else any(
                o.get("ticker") == rec["ticker"] and o.get("side", "BUY") == "BUY" for o in active.values())
            if still_open and not rec.get("closing") and self.clock() - rec["ts"] > self.buy_timeout:
                if rec.get("id"):
                    self.api.cancel(rec["id"])
                self.record(f"{sym} buy not filled in {self.buy_timeout / 60:.0f} min, cancelled")
                still_open = False   # whatever part filled is handled below
                total, _ = self.held_qty(rec["ticker"])
                got = max(0.0, total - rec["before"])
            if still_open:
                return
            if got <= 0:
                if rec["status"] == "unclear" and rec["unclear"] < 2:
                    rec["unclear"] += 1          # give an unclear order a couple of cycles to show up
                    return
                self.close(rec, "buy not filled")
                if not rec.get("closing"):
                    self.notify(f"🤖 Trading 212 ({self.label}): buy of {sym} wasn't filled, nothing bought")
                return
            rec["status"], rec["qty"] = "filled", min(got, rec["want"]) if rec["want"] else got
            if not rec["before"]:
                avg = float(self.position(rec["ticker"]).get("averagePricePaid") or 0)
                if avg > 0:
                    rec["entry"] = avg          # the real fill price
            if rec.get("closing"):
                self.sell(rec, 1.0, session)
                self.notify(f"🤖 Trading 212 ({self.label}): {sym} part-filled after the exit signal, sold it")
                return
            self.protect(rec)
            self.journal("bought", sym, rec["qty"], rec.get("entry"), rec.get("session"))
            self.notify(f"🤖 Trading 212 ({self.label}): bought {rec['qty']:,.0f} {sym} · "
                        f"stop {fp(rec['stop'])} placed")
            return
        # filled: did the stop fire, or did you sell by hand?
        if got < rec["qty"]:
            if got <= 0:
                self.close(rec, "stop filled or sold outside the bot")
                self.notify(f"🤖 Trading 212 ({self.label}): {sym} position is gone (stop hit or sold in the app)")
                return
            rec["qty"] = got
        if self.early_exit(rec, session):
            return
        if rec.get("closing"):
            self.sell(rec, rec["closing"], session)
        elif rec.pop("fresh_stop", False):
            pass                                  # stop just moved this cycle: it's not in `active` yet
        elif not rec.get("stop_id") or rec["stop_id"] not in active:
            rec["stop_id"] = None
            self.protect(rec)

    def early_exit(self, rec: dict, session: str | None) -> bool:
        """Sell before the planned stop when the trade is losing and still heading down."""
        price = float(self.position(rec["ticker"]).get("currentPrice") or 0)
        entry = rec.get("entry") or 0
        if price <= 0 or entry <= 0:
            return False
        prices = (rec.get("prices") or []) + [price]
        rec["prices"] = prices[-(self.exit_falls + 2):]
        loss = 1 - price / entry
        exit_loss, max_loss = self.limits.get(session or "", self.limits["afterhours"])
        last = rec["prices"][-self.exit_falls:]
        falling = len(last) == self.exit_falls and all(a > b for a, b in zip(last, last[1:]))
        high = rec["high"] = max(rec.get("high") or entry, price)
        up = high / entry - 1
        surge = rec.get("kind") == "SURGE"
        lock_start, lock_trail = (self.surge_lock, self.surge_trail) if surge else (self.lock_start, self.lock_trail)
        time_stop = self.surge_time if surge else (self.time_stop if rec.get("kind") == "EARLY" else 0)
        if up >= lock_start and price <= high * (1 - lock_trail):
            why = (f"profit locked: ran +{up * 100:.0f}% to {fp(high)}, now {(1 - price / high) * 100:.0f}% off the "
                   f"peak ({(price / entry - 1) * 100:+.0f}% on the trade)")
        elif (time_stop and self.clock() - rec["ts"] >= time_stop
              and price < entry * (1 + self.time_gain) and up < lock_start):
            why = f"not working after {time_stop / 60:.0f} min ({(price / entry - 1) * 100:+.1f}%)"
        elif loss >= max_loss:
            why = f"down {loss * 100:.1f}% from {fp(entry)}"
        elif loss >= exit_loss and falling:
            why = f"down {loss * 100:.1f}% and still falling ({self.exit_falls} lower prices in a row)"
        else:
            if up >= lock_start and rec.get("stop", 0) < entry and price > entry * 1.01:
                self.raise_stop(rec, tick_round(entry * 1.002))      # a winner never turns into a loser
            return False
        sold = self.sell(rec, 1.0, session)
        if sold:
            self.notify(f"🤖 Trading 212 ({self.label}): early exit {rec['sym']}, {why}: sold {sold:,.0f} at "
                        f"about {fp(price)}")
        elif sold is None:
            self.notify(f"🤖⚠️ Trading 212: early exit on {rec['sym']} ({why}) couldn't sell yet, retrying")
        return True

    def pullbacks(self, session: str | None) -> None:
        """Watched early setups: buy the first pullback that holds VWAP and turns back up; drop the rest."""
        now = self.clock()
        for sym, w in list(self.book["pullback"].items()):
            info = (self.info_fn(sym) if self.info_fn else None) or {}
            last, vwap = info.get("last"), info.get("vwap")
            if (now - w["t"] > self.pb_wait or session != w.get("session") or sym in self.book["pos"]
                    or not last):
                self.book["pullback"].pop(sym, None)
                continue
            if last > w["hi"]:
                w["hi"], w["lo"] = last, None          # new high: the pullback starts again from here
                continue
            w["lo"] = min(w["lo"] or last, last)
            dip = 1 - w["lo"] / w["hi"]
            if dip > self.pb_max or (vwap and last < vwap * 0.97):
                self.book["pullback"].pop(sym, None)
                self.record(f"{sym} pullback failed (dip {dip * 100:.0f}%{', lost VWAP' if vwap and last < vwap * 0.97 else ''})")
                continue
            held = not vwap or w["lo"] >= vwap * 0.98
            if dip >= self.pb_min and held and last >= w["lo"] * (1 + self.pb_turn) - 1e-9 and last < w["hi"]:
                self.book["pullback"].pop(sym, None)
                stop = max(w["lo"] * 0.99, last * (1 - self.limits.get(session or "", self.limits["afterhours"])[1]))
                al = SimpleNamespace(kind="PULLBACK", symbol=sym, price=last, call="", decision=[], lines=[])
                plan = {"open": True, "stop": stop, "entry": last}
                lines = self.enter(al, plan, session, pulled=True)
                why = (f"pullback buy {sym}: dipped {dip * 100:.0f}% from {fp(w['hi'])} to {fp(w['lo'])}, held VWAP, "
                       f"turned up to {fp(last)}")
                self.notify("\n".join([f"🤖 Trading 212 ({self.label}): {why}"] + lines))

    def raise_stop(self, rec: dict, new: float) -> None:
        if new <= rec.get("stop", 0):
            return
        if rec.get("stop_id"):
            try:
                self.api.cancel(rec["stop_id"])
            except ApiError as e:
                self.record(f"{rec['sym']} stop move failed {e}")
                return
        rec["stop"], rec["stop_id"] = new, None
        for _ in range(4):                      # a cancelled stop takes a moment to release the shares
            if self.held_qty(rec["ticker"])[1] >= rec["qty"]:
                break
            time.sleep(1.5)
        self.protect(rec)
        rec["fresh_stop"] = True
        self.record(f"{rec['sym']} stop raised to {fp(new)} (breakeven)")

    # ── "what did the co-trader buy today?" ───────────────────────────────
    def trades_report(self, day=None, sym: str | None = None) -> list[str]:
        """Lines answering a Telegram question about the co-trader's trades on one UK day (default today).
        Uses Trading 212's order history (every order the API placed, from both scanners, with real
        profit/loss); falls back to this scanner's own diary when the key lacks History - Orders."""
        if not self.api:
            return ["Trading 212 isn't connected (T212_ENABLED is off)."]
        day = day or datetime.fromtimestamp(self.clock(), UK).date()
        label = "today" if day == datetime.fromtimestamp(self.clock(), UK).date() else day.strftime("%a %d %b")
        sym = sym.upper() if sym else None
        lines = [f"🤖 Co-trader {label}" + (f" · {sym}" if sym else "") + f" ({self.label})"]
        try:
            items = self.api.history_orders()
            lines += self._from_history(items, day, sym)
        except ApiError as e:
            if e.status not in (401, 403):
                raise
            lines += self._from_journal(day, sym)
            lines.append("ℹ️ Only this scanner's trades shown. For both scanners with real profit/loss, give the "
                         "Trading 212 API key the 'History - Orders' permission.")
        lines += self._open_lines(sym)
        lines.append(f"Limits: {self.book['days'].get(self.today(), 0)}/{self.max_trades} buys today on this scanner "
                     f"· £{self.per_trade:.0f} a trade · signals {','.join(sorted(self.signals)) or 'none'}")
        return lines

    def _from_history(self, items: list, day, sym: str | None) -> list[str]:
        bot, mine = {}, 0
        for it in items:
            o, f = it.get("order") or {}, it.get("fill") or {}
            if o.get("status") != "FILLED" or not f:
                continue
            try:
                when = datetime.fromisoformat(str(f.get("filledAt") or o.get("createdAt")).replace("Z", "+00:00"))
            except ValueError:
                continue
            if when.astimezone(UK).date() != day:
                continue
            name = (o.get("ticker") or (o.get("instrument") or {}).get("ticker") or "").split("_")[0]
            if sym and name != sym:
                continue
            if o.get("initiatedFrom") != "API":
                mine += 1
                continue
            b = bot.setdefault(name, {"buy": [0.0, 0.0], "sell": [0.0, 0.0], "pl": 0.0, "first": when})
            side = "buy" if o.get("side") == "BUY" else "sell"
            q, px = abs(float(f.get("quantity") or 0)), float(f.get("price") or 0)
            b[side][0] += q
            b[side][1] += q * px
            b["pl"] += float((f.get("walletImpact") or {}).get("realisedProfitLoss") or 0)
            b["first"] = min(b["first"], when)
        if not bot:
            out = ["No trades by the co-trader" + (f" in {sym}" if sym else "") + "."]
        else:
            out, total = [], 0.0
            for name, b in sorted(bot.items(), key=lambda kv: kv[1]["first"]):
                part = []
                if b["buy"][0]:
                    part.append(f"bought {b['buy'][0]:,.0f} at {fp(b['buy'][1] / b['buy'][0])}")
                if b["sell"][0]:
                    part.append(f"sold {b['sell'][0]:,.0f} at {fp(b['sell'][1] / b['sell'][0])}")
                pl = f" · {'+' if b['pl'] >= 0 else '−'}£{abs(b['pl']):.2f}" if b["sell"][0] else ""
                out.append(f"• {name} {b['first'].astimezone(UK):%H:%M}: " + ", ".join(part) + pl)
                total += b["pl"]
            n = sum(1 for b in bot.values() if b["sell"][0])
            if n:
                out.append(f"Realised: {'+' if total >= 0 else '−'}£{abs(total):.2f} on {n} closed stock(s)")
        if mine:
            out.append(f"(+ {mine} trade(s) you placed yourself, not counted)")
        return out

    def _from_journal(self, day, sym: str | None) -> list[str]:
        out = []
        for e in self.book.get("journal") or []:
            when = datetime.fromtimestamp(e["t"], UK)
            if when.date() != day or (sym and e["sym"] != sym) or e["what"] == "buy sent":
                continue
            px = f" at about {fp(e['price'])}" if e.get("price") else ""
            pl = ""
            if e["what"] == "sold" and e.get("price") and e.get("entry"):
                pl = f" ({(e['price'] / e['entry'] - 1) * 100:+.1f}%)"
            out.append(f"• {e['sym']} {when:%H:%M}: {e['what']} {e['qty']:,.0f}{px}{pl}")
        return out or ["No trades by the co-trader" + (f" in {sym}" if sym else "") + " (this scanner)."]

    def _open_lines(self, sym: str | None) -> list[str]:
        out = []
        for rec in self.book["pos"].values():
            if sym and rec["sym"] != sym:
                continue
            if rec["status"] != "filled":
                out.append(f"⏳ {rec['sym']}: buy of {rec['want']:,.0f} waiting to fill")
                continue
            price = float(self.position(rec["ticker"]).get("currentPrice") or 0)
            chg = f" now {fp(price)} ({(price / rec['entry'] - 1) * 100:+.1f}%)" if price and rec.get("entry") else ""
            out.append(f"📌 Open: {rec['sym']} {rec['qty']:,.0f} from {fp(rec.get('entry'))}{chg} · stop {fp(rec['stop'])}")
        return out

    # ── SEC watch: new filings on what you and the bot hold ──────────────
    # (tightened stop under the current price, does the bot sell its shares)
    SEC_ACTIONS = {"blackswan": (0.03, True), "dilution": (0.07, True), "bearish": (0.10, False)}

    def sec_watch(self, session: str | None) -> None:
        book = self.book
        if self.clock() - book.get("sec_ts", 0) < self.sec_every:
            return
        book["sec_ts"] = self.clock()
        held = {}                                   # symbol → ticker
        for rec in book["pos"].values():
            held[rec["sym"]] = rec["ticker"]
        if self.guard_mode != "off":
            for t in book["guard"]:
                held.setdefault(t.split("_")[0], t)
            if not book["guard"]:
                for p in self.api.positions():
                    t = (p.get("instrument") or {}).get("ticker") or ""
                    if t:
                        held.setdefault(t.split("_")[0], t)
        today = datetime.fromtimestamp(self.clock(), NY).date()
        seen = book["sec_seen"]
        for sym, ticker in held.items():
            if sym.upper() in self.guard_skip and sym not in book["pos"]:
                continue
            filings = self.filings_fn(sym)
            if not filings:
                continue
            first = sym not in seen
            done = set(seen.get(sym) or [])
            for f in filings[:15]:
                acc = f.get("acc") or f"{f.get('form')}|{f.get('date')}"
                if acc in done:
                    continue
                done.add(acc)
                try:
                    age = (today - date.fromisoformat(f.get("date") or "")).days
                except ValueError:
                    continue
                if age > (1 if first else 3):
                    continue                        # old news, already in the price
                grade = self.classify_fn(f)
                if grade:
                    self.sec_act(sym, ticker, f, grade, session)
            seen[sym] = list(done)[-40:]

    def sec_act(self, sym: str, ticker: str, f: dict, grade: tuple, session: str | None) -> None:
        kind, weight, label = grade
        what = f"{f.get('form')} filed {f.get('date')}: {label}" + (f" — {f['title']}" if f.get("title") else "")
        if kind == "bullish":
            self.notify(f"📰 SEC: {sym}, which you hold, {what}")
            return
        level = ("blackswan" if kind == "blackswan" else
                 "dilution" if weight >= 3 else "bearish")
        pct, sell_bot = self.SEC_ACTIONS[level]
        done = []
        rec = self.book["pos"].get(sym)
        if rec and self.enabled:
            if sell_bot and rec["status"] == "filled" and rec["qty"] > 0:
                sold = self.sell(rec, 1.0, session)
                done.append(f"bot sold its {sold:,.0f} shares" if sold else "bot is selling its shares")
            elif sell_bot:
                if rec.get("id"):
                    self.api.cancel(rec["id"])
                rec["closing"] = 1.0
                done.append("bot cancelled its buy")
            else:
                price = float(self.position(ticker).get("currentPrice") or 0)
                if price > 0:
                    rec["stop"] = max(rec["stop"], tick_round(price * (1 - pct)))
                    if rec.get("stop_id"):
                        self.api.cancel(rec["stop_id"])
                        rec["stop_id"] = None
                    done.append(f"bot stop tightened to {fp(rec['stop'])}")
        sold_mine = []
        if sell_bot and self.close_mine_on:
            sold_mine = self.close_mine(sym, 1.0, f"SEC {level}", session, ticker=ticker,
                                        cap=float(rec.get("before") or 0) if rec else None)
            done += sold_mine
        g = self.book["guard"].get(ticker)
        if self.guard_mode != "off" and not any("sold" in x for x in sold_mine):
            p = self.position(ticker)
            price = float(p.get("currentPrice") or 0)
            if price > 0 and (g is not None or p):
                g = self.book["guard"].setdefault(ticker, {"high": price, "stop": 0.0, "id": None, "qty": 0.0,
                                                           "warned": 0.0})
                g["floor"] = max(g.get("floor", 0), tick_round(price * (1 - pct)))
                g["stop"] = 0.0                     # force the guard to re-place it now
                self.book["guard_ts"] = 0
                done.append(f"your stop tightened to {fp(g['floor'])} ({pct * 100:.0f}% under {fp(price)})"
                            if self.guard_mode == "on" else
                            f"consider a stop around {fp(g['floor'])}")
        icon = "🚨" if level == "blackswan" else "⚠️"
        self.record(f"SEC {sym} {level}: {what}")
        self.notify(f"{icon} SEC: {sym} {what}" + ("\n→ " + " · ".join(done) if done else ""))

    # ── your own holdings: sell on alerts, bad filings, peaks and slides ─
    def mine(self, sym: str, ticker: str | None = None) -> tuple[str, float, float, float] | None:
        """(ticker, your shares the bot may sell, shares free now, price) for a stock you hold, else None.
        Leaves out shares in pies and the bot's own shares."""
        sym = sym.upper()
        for p in self.api.positions(ticker) if ticker else self.api.positions():
            t = (p.get("instrument") or {}).get("ticker") or ""
            if ticker and t != ticker or not ticker and not (t.split("_")[0].upper() == sym and t.endswith("_US_EQ")):
                continue
            rec = self.book["pos"].get(sym)
            bot = float(rec.get("qty") or 0) if rec and rec.get("status") == "filled" else 0.0
            bot_locked = bot if rec and rec.get("stop_id") else 0.0
            q = float(p.get("quantity") or 0) - float(p.get("quantityInPies") or 0) - bot
            free = float(p.get("quantityAvailableForTrading") or 0) - (bot - bot_locked)
            if q > 1e-9:
                return t, q, max(0.0, free), float(p.get("currentPrice") or 0)
        return None

    def close_mine(self, sym: str, part: float, why: str, session: str | None, ticker: str | None = None,
                   cap: float | None = None, force: bool = False) -> list[str]:
        """Market-sell `part` of YOUR shares of sym (not pie shares, not the bot's). Returns lines to show.
        force = you asked for it in Telegram, so it runs even while auto-close is paused."""
        if not ((self.close_mine_on or force) and self.api) or not sym or sym.upper() in self.guard_skip:
            return []
        pre = f"🤖 Trading 212 ({self.label}):"
        got = self.mine(sym, ticker)
        if not got:
            return []
        t, mine, _, price = got
        if cap is not None:
            mine = min(mine, cap)                     # never more than you held before the bot bought
            if mine <= 1e-9:
                return []
        if session not in ("regular", "premarket", "afterhours", "overnight"):
            return [f"{pre} {why}: US market closed, your {mine:g} {sym} NOT sold"]
        n = mine if part >= 1 else (math.floor(mine * part) if mine * part >= 1 else mine)
        rec = self.book["pos"].get(sym) or {}
        for o in self.api.active_orders():            # your / the guard's stop holds the shares: cancel it
            if (o.get("ticker") == t and float(o.get("quantity") or 0) < 0
                    and o.get("id") != rec.get("stop_id")):
                self.api.cancel(o.get("id"))
        free = 0.0
        for _ in range(4):
            got = self.mine(sym, t)
            free = got[2] if got else 0.0
            if free >= n - 1e-9:
                break
            time.sleep(1.5)
        n = min(n, free)
        if n <= 0:
            self.record(f"{sym} yours: couldn't free shares ({why})")
            return [f"{pre} {why}: couldn't sell your {sym} yet (shares tied up in another order)"]
        try:
            self.api.market(t, -n, extended=session != "regular")
        except OrderUnclear as e:
            self.record(f"{sym} yours: sell reply unclear {e}")
            return [f"{pre} {why}: sell of your {n:g} {sym} sent, reply unclear — check the app, NOT resending"]
        except ApiError as e:
            self.record(f"{sym} yours: sell refused {e}")
            return [f"{pre} {why}: selling your {sym} refused — {short_error(e)}"]
        left = mine - n
        self.journal("sold yours", sym, n, price or None, session)
        self.record(f"{sym} yours: sold {n:g} ({why})")
        g = self.book["guard"]
        if left <= 1e-9:
            g.pop(t, None)
            self.book["watch"].pop(t, None)
        elif t in g:
            g[t].update(id=None, stop=0.0)
            self.book["guard_ts"] = 0                 # guard re-protects what's left on its next check
        val = f" (~${n * price:,.0f})" if price else ""
        return [f"{pre} {why}: sold {n:g} of YOUR {sym} at market, about {fp(price)}{val}"
                + (f" · {left:g} left" if left > 1e-9 else "")]

    def watch_mine(self, session: str | None) -> None:
        """Every few minutes: sell a holding of yours whose run has peaked, or that keeps sliding."""
        if session not in ("regular", "premarket", "afterhours", "overnight"):
            return
        book = self.book
        if self.clock() - book.get("watch_ts", 0) < self.watch_every:
            return
        book["watch_ts"] = now = self.clock()
        w = book["watch"]
        bot = {r["ticker"] for r in book["pos"].values()}
        seen = set()
        for p in self.api.positions():
            t = (p.get("instrument") or {}).get("ticker") or ""
            name = t.split("_")[0]
            price = float(p.get("currentPrice") or 0)
            q = float(p.get("quantity") or 0) - float(p.get("quantityInPies") or 0)
            if not t.endswith("_US_EQ") or t in bot or name.upper() in self.guard_skip or price <= 0 or q <= 0:
                continue
            if t not in w and str(p.get("createdAt") or "")[:10] == self.today():
                continue                              # opened today (maybe a bot buy): watched from tomorrow
            seen.add(t)
            h = [x for x in (w.get(t) or []) if now - x[0] < 2 * 86400] + [[now, price]]
            w[t] = h[-700:]
            why = self.turn(h, now)
            if why:
                lines = self.close_mine(name, 1.0, why, session, ticker=t)
                if lines:
                    self.notify("\n".join(lines))
        for t in [t for t in w if t not in seen]:
            w.pop(t)

    def turn(self, h: list, now: float) -> str | None:
        """'peak passed …' or 'sliding …' from a holding's price history [[time, price], …], else None."""
        prices = [x[1] for x in h]
        price = prices[-1]
        top = max(range(len(prices)), key=lambda i: (prices[i], i))
        high = prices[top]
        low = min(prices[:top + 1])
        drop = 1 - price / high
        def falling(n):
            last = prices[-n:]
            return len(last) == n and all(a > b for a, b in zip(last, last[1:]))
        if low > 0 and high / low - 1 >= self.peak_run and drop >= self.peak_drop and falling(self.peak_falls):
            return (f"peak passed (ran +{(high / low - 1) * 100:.0f}% to {fp(high)}, now "
                    f"{drop * 100:.0f}% under it and falling)")
        if drop >= self.slide and falling(self.slide_falls) and now - h[top][0] >= self.slide_calm:
            return f"sliding with no recovery ({drop * 100:.0f}% under its high {fp(high)}, still falling)"
        return None

    # ── portfolio guard: trailing stops on your own holdings ─────────────
    def guard(self) -> None:
        book = self.book
        if self.clock() - book.get("guard_ts", 0) < self.guard_every:
            return
        book["guard_ts"] = self.clock()
        g = book["guard"]
        active = {o.get("id"): o for o in self.api.active_orders()}
        bot = {r["ticker"] for r in book["pos"].values()}
        today = self.today()
        seen, placed, raised, warned = set(), [], [], []
        for p in self.api.positions():
            inst = p.get("instrument") or {}
            t = inst.get("ticker") or ""
            name = t.split("_")[0]
            if not t or t in bot or name.upper() in self.guard_skip:
                continue
            price = float(p.get("currentPrice") or 0)
            qty = float(p.get("quantity") or 0) - float(p.get("quantityInPies") or 0)
            if price <= 0 or qty <= 0:
                continue
            opened = str(p.get("createdAt") or "")[:10]
            if t not in g and opened == today:
                continue                      # bought today (maybe by the bot): protected from tomorrow
            seen.add(t)
            rec = g.setdefault(t, {"high": price, "stop": 0.0, "id": None, "qty": 0.0, "warned": 0.0})
            rec["high"] = max(rec["high"], price)
            want = tick_round(max(rec["high"] * (1 - self.guard_pct), rec.get("floor", 0)))
            if self.guard_mode == "warn":
                if price <= want and rec.get("warned") != want:
                    rec["warned"] = want
                    warned.append(f"{name} {fp(price)} (stop level {fp(want)})")
                rec["stop"] = want
                continue
            live = rec.get("id") in active
            if live and want <= rec["stop"] * 1.02 and abs(rec["qty"] - qty) < 1e-6:
                continue                      # stop in place, not worth moving yet
            if price <= want:
                continue                      # a stop above the price would sell at once; leave the live one
            if live:
                self.api.cancel(rec["id"])
            free = 0.0
            for _ in range(3):
                _, free = self.held_qty(t)
                if free >= qty - 1e-6:
                    break
                time.sleep(1.5)
            n = min(qty, free)
            if n <= 0:
                continue                      # shares tied up in your own orders
            try:
                o = self.api.stop(t, -n, want)
            except (ApiError, OrderUnclear) as e:
                self.record(f"guard {name} stop failed {e}")
                continue
            first = not rec.get("id")
            rec.update(id=o.get("id"), stop=want, qty=n)
            (placed if first else raised).append(f"{name} {fp(want)}")
        for t in [t for t in g if t not in seen]:
            rec = g.pop(t)
            if rec.get("id") and rec["id"] not in active and self.guard_mode == "on":
                self.notify(f"🛡️ Guard: {t.split('_')[0]} sold by its stop at about {fp(rec['stop'])} "
                            f"(or sold in the app / by the co-trader)")
        pct = f"{self.guard_pct * 100:.0f}%"
        if placed:
            self.notify(f"🛡️ Guard ({self.label}): {pct} trailing stop placed on {len(placed)} holding(s): "
                        + ", ".join(placed))
        if raised:
            self.notify(f"🛡️ Guard: stop raised (price made a new high) on " + ", ".join(raised))
        if warned:
            self.notify(f"🛡️⚠️ Guard (warn only): fell through the {pct} stop level, would sell: " + ", ".join(warned))


def short_error(e: Exception) -> str:
    text = getattr(e, "text", "") or str(e)
    for key in ("clarification", "code", "message"):
        if f'"{key}"' in text:
            try:
                import json
                return str(json.loads(text).get(key))[:120]
            except ValueError:
                break
    return text[:120]


def yahoo_fx(cur: str) -> float | None:
    """US dollars per one unit of the account currency, e.g. GBP → ~1.27."""
    try:
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{cur}USD=X",
                         params={"range": "1d", "interval": "5m"}, timeout=10,
                         headers={"User-Agent": "Mozilla/5.0"})
        meta = r.json()["chart"]["result"][0]["meta"]
        rate = float(meta.get("regularMarketPrice") or 0)
        return rate if rate > 0 else None
    except Exception:  # noqa: BLE001
        return None
