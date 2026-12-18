#!/usr/bin/env python3
"""
Penny Stock Scanner & Alerter — NASDAQ + NYSE, under $1 (or any band: MIN_PRICE / MAX_PRICE, e.g. $1–$20).

UPSIDE_ONLY=on (default): only 🚀 PARABOLIC and 🦢 BLACK SWAN moves UP that are a
double-day candidate (100%+ day) or a liquid day-trade mover, each with buy zone / stop / targets and follow-up
STOP / TAKE PROFIT / SELL alerts. UPSIDE_ONLY=off restores the full set below.

Catches:
  🚀 PARABOLIC   sub-$1 stocks going vertical (accelerating price + volume surge)
  ⚡ CATALYST    fresh 8-K / 6-K / offering / merger filings and press releases
  🦢 BLACK SWAN  bankruptcy, SEC suspension, fraud, clinical hold, restatement,
                 or a statistically extreme move (default ≥4σ vs 60-day volatility)
  ⛔ HALT        trading halts (news pending, volatility pause, regulatory)
  📉 CRASH       sudden collapse on volume
  🌙 OVERNIGHT   +20% in the overnight session on real trades (WATCH only, premarket re-checks)
  📰 CONFIRMED   a mover with real news (company's own SEC filing / wire release, strong type, no share
                 sale in 30 days or reverse split in 60) → also on the day's 📋 confirmed-news list
  🚪 EXIT        a stock flagged PARABOLIC / BLACK SWAN (last 5 days) is now in a confirmed
                 downtrend with no recovery sign — consider selling / exiting

Sessions: premarket (4:00–9:30 ET), regular (9:30–16:00 ET), after-hours (16:00–20:00 ET),
overnight (21:00–04:00 ET, Nasdaq / NYSE Arca 23/5 from 6 Dec 2026: Nasdaq quotes, 🌙 WATCH only).

Data (all free, no API keys):
  Nasdaq screener (universe), Yahoo Finance (intraday + extended-hours bars),
  SEC EDGAR live filings, Nasdaq Trader halts feed, GlobeNewswire / PR Newswire,
  Yahoo per-ticker headlines.

Alerts: Telegram, Discord and/or ntfy — whichever env vars are set.

Not financial advice. Sub-$1 stocks are thin, volatile and frequently diluted.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import math
import os
import re
import statistics
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from email.utils import parsedate_to_datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import requests

from t212 import Trader
from ask_ai import Asker

NY = ZoneInfo("America/New_York")
UK = ZoneInfo("Europe/London")
log = logging.getLogger("scanner")

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
NASDAQ_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.nasdaq.com",
    "Referer": "https://www.nasdaq.com/",
}
YAHOO_HEADERS = {"User-Agent": BROWSER_UA, "Accept": "application/json,text/xml,*/*"}

# ─────────────────────────────── config ────────────────────────────────


def _env(name: str, default: str = "") -> str:
    v = os.environ.get(name, "")
    return v.strip() if v and v.strip() else default


def _envf(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _envi(name: str, default: int) -> int:
    return int(_envf(name, default))


class Config:
    def in_range(self, price: float | None) -> bool:
        return price is not None and self.min_price <= price < self.max_price

    def range_label(self) -> str:
        return (f"{fp(self.min_price)}–{fp(self.max_price)}" if self.min_price > 0
                else f"under {fp(self.max_price)}")

    def __init__(self) -> None:
        self.max_price = _envf("MAX_PRICE", 1.00)
        self.min_price = _envf("MIN_PRICE", 0.0)   # e.g. MIN_PRICE=1 MAX_PRICE=20 for a $1–$20 scanner
        self.name = _env("SCANNER_NAME", "")        # optional tag on every alert, e.g. "Under $1"
        self.exchanges = [e.strip().lower() for e in _env("EXCHANGES", "nasdaq,nyse").split(",") if e.strip()]
        self.cycle_seconds = _envi("CYCLE_SECONDS", 90)
        # parabolic gates
        self.parabolic_score = _envf("PARABOLIC_SCORE", 65)
        self.min_day_gain = _envf("MIN_DAY_GAIN", 0.15)
        self.min_15m_regular = _envf("MIN_15M_GAIN_REGULAR", 0.08)
        self.min_15m_extended = _envf("MIN_15M_GAIN_EXTENDED", 0.12)
        self.min_dv_regular = _envf("MIN_DOLLAR_VOL_15M_REGULAR", 25_000)
        self.min_dv_extended = _envf("MIN_DOLLAR_VOL_15M_EXTENDED", 10_000)
        # black swan / crash
        self.sigma = _envf("BLACK_SWAN_SIGMA", 4.0)
        # a true (Taleb) black swan is an outlier against the stock's OWN history: today's move must beat
        # its biggest daily gain of the prior ~6 months, and (upside) come out of a rising 20-day trend
        self.swan_record = _env("BLACK_SWAN_RECORD", "on").lower() != "off"
        self.swan_min_trend = _envf("BLACK_SWAN_MIN_TREND", 0.0)
        # early parabolic: the FIRST time a stock reaches +20% while at the day's high. On 60 days of real
        # 5-minute bars this caught 277 of 284 +100% days; an "each leg steeper" curve rule only showed up
        # in hindsight (caught 208, later, with more noise), so the 15-minute spike is no longer required
        self.early_gain = _envf("PARABOLIC_EARLY_GAIN", 0.20)
        self.crash_day = _envf("CRASH_DAY_DROP", -0.35)
        # a price-only black swan must hit a stock that wasn't already falling: down this much
        # over the last ~10 sessions means today's drop is the trend continuing → CRASH instead
        self.swan_prior_drop = _envf("BLACK_SWAN_MAX_PRIOR_DROP", 0.20)
        # catalysts
        self.catalyst_min_weight = _envi("CATALYST_MIN_WEIGHT", 3)
        self.catalyst_max_age_min = _envi("CATALYST_MAX_AGE_MIN", 60)
        # alert behaviour
        self.cooldown_min = _envi("ALERT_COOLDOWN_MIN", 30)
        self.realert_gain = _envf("REALERT_EXTRA_GAIN", 0.25)
        self.max_alerts_per_cycle = _envi("MAX_ALERTS_PER_CYCLE", 8)
        self.max_deep_scans = _envi("MAX_DEEP_SCANS", 40)
        self.fallback_per_cycle = _envi("FALLBACK_SCANS_PER_CYCLE", 80)
        self.heartbeat = _env("HEARTBEAT", "on").lower() != "off"
        # answer "BFLR" / "why BFLR" / "list" sent to the bot (turn on in ONE scanner only: both share the bot)
        self.commands = _env("TELEGRAM_COMMANDS", "off").lower() == "on"
        # buy / sell signals
        self.trade_signals = _env("TRADE_SIGNALS", "on").lower() != "off"
        self.max_risk_pct = _envf("MAX_RISK_PCT", 0.20)      # widest allowed entry→stop distance
        self.min_risk_pct = _envf("MIN_RISK_PCT", 0.02)
        self.target1_r = _envf("TARGET1_R", 2.0)             # targets in multiples of risk
        self.target2_r = _envf("TARGET2_R", 3.0)
        self.trail_pct = _envf("TRAIL_PCT", 0.12)            # trailing stop after target 1
        # a setup earns BUY only after this many paper trades with a clearly positive result after costs
        self.paper_min = _envi("PAPER_MIN_TRADES", 100)
        # "ENTER?" follow-up after a NO BUY: it dips, holds the skip line, then rises back over the alert price
        self.entry_alerts = _env("ENTRY_ALERTS", "on").lower() != "off"
        self.entry_min_dip = _envf("ENTRY_MIN_DIP", 0.03)
        self.entry_max_over = _envf("ENTRY_MAX_OVER", 0.03)  # further above the level than this = chasing
        self.resend_min = _envi("RESEND_MINUTES", 60)        # keep retrying a failed message this long
        self.max_spread = _envf("MAX_SPREAD", 0.05)          # skip buys with a wider bid/ask spread
        self.time_stop_min = _envi("TIME_STOP_MIN", 45)      # sell if a buy hasn't worked by then
        self.risk_amount = _envf("RISK_PER_TRADE", 0)        # $ you'd lose at the stop → share size
        # 100%+ runner potential
        self.runner_score = _envf("RUNNER_SCORE", 70)
        self.runner_alerts = _env("RUNNER_ALERTS", "on").lower() != "off"
        # exit alerts for stocks that were flagged PARABOLIC / BLACK SWAN
        # upside only (default): alert ONLY on 🚀 PARABOLIC and 🦢 BLACK SWAN moves UP, and only when the
        # stock is a double-day candidate (100%+ day) or a liquid day-trade mover. Every alert carries a buy zone,
        # stop and targets, followed by STOP / TAKE PROFIT / SELL alerts. No crash / halt / news alerts.
        self.upside_only = _env("UPSIDE_ONLY", "on").lower() != "off"
        self.dt_min_dv15_regular = _envf("DAYTRADE_MIN_DOLLAR_VOL_15M_REGULAR", 100_000)
        self.dt_min_dv15_extended = _envf("DAYTRADE_MIN_DOLLAR_VOL_15M_EXTENDED", 25_000)
        self.dt_min_rel_vol = _envf("DAYTRADE_MIN_REL_VOL", 2.0)
        # still running, not fading: price within this much of the day's high (LGHL / BENF, 24 Nov 2026,
        # were alerted 43% / 12% under a premarket peak)
        self.near_high = _envf("NEAR_HIGH_PCT", 0.10)
        self.scorecard = _env("SCORECARD", "on").lower() != "off"   # end-of-day results of every alert
        # every upside alert has its own stop + exits, so the older "exit watch" is off by default there
        self.exit_alerts = _env("EXIT_ALERTS", "off" if self.upside_only else "on").lower() != "off"
        self.exit_watch_kinds = {k.strip().upper() for k in _env("EXIT_WATCH_KINDS", "PARABOLIC,BLACKSWAN").split(",")
                                 if k.strip()}
        self.exit_watch_days = _envi("EXIT_WATCH_DAYS", 5)        # keep watching this many days after the alert
        self.exit_drawdown = _envf("EXIT_DRAWDOWN", 0.20)        # drop from the high since the alert
        self.exit_min_signals = _envi("EXIT_MIN_SIGNALS", 3)     # bearish signals needed (on top of < VWAP)
        self.max_exit_checks = _envi("MAX_EXIT_CHECKS", 25)      # extra watched stocks checked per cycle
        self.exit_min_age_min = _envi("EXIT_MIN_AGE_MIN", 10)    # let the trend confirm after the alert
        # credentials
        self.sec_ua = _env("SEC_USER_AGENT", "")
        self.telegram_token = _env("TELEGRAM_BOT_TOKEN")
        self.telegram_chat = _env("TELEGRAM_CHAT_ID")
        self.discord_webhook = _env("DISCORD_WEBHOOK_URL")
        self.ntfy_topic = _env("NTFY_TOPIC")
        self.ntfy_server = _env("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        # set by CLI
        self.forced_session: str | None = None


# ─────────────────────────────── market calendar ───────────────────────

HOLIDAYS = {
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25),
    date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26), date(2027, 5, 31),
    date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25), date(2027, 12, 24),
}
EARLY_CLOSE = {date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26)}
SESSION_LABEL = {"overnight": "Overnight", "premarket": "Premarket", "regular": "Regular hours",
                 "afterhours": "After-hours"}
# 23/5 trading: from Sunday 6 Dec 2026, Nasdaq and NYSE Arca trade overnight, 21:00–04:00 ET, with a
# maintenance pause 20:00–21:00 ET. A night session belongs to the NEXT trading day (Sunday night =
# Monday), so there is none on Friday night or on the night before a holiday. Yahoo has no overnight
# bars; the scanner reads Nasdaq's own quotes then.
OVERNIGHT_FIRST_DAY = date(2026, 12, 7)
OVERNIGHT_START, OVERNIGHT_END = dtime(21, 0), dtime(4, 0)


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in HOLIDAYS


def trading_days_back(d: date, n: int) -> date:
    """The trading day n sessions before d (Monday, n=2 → Thursday)."""
    while n > 0:
        d -= timedelta(days=1)
        if is_trading_day(d):
            n -= 1
    return d


def trade_day(ts: float) -> date:
    """The trading day a moment counts toward: from 21:00 ET it is the next calendar day (overnight)."""
    t = datetime.fromtimestamp(ts, NY)
    return t.date() + timedelta(days=1) if t.time() >= OVERNIGHT_START else t.date()


def session_at(ts: float) -> str | None:
    t = datetime.fromtimestamp(ts, NY)
    d = t.date()
    now = t.time()
    if now >= OVERNIGHT_START or now < OVERNIGHT_END:
        td = trade_day(ts)
        return "overnight" if td >= OVERNIGHT_FIRST_DAY and is_trading_day(td) else None
    if not is_trading_day(d):
        return None
    close = dtime(13, 0) if d in EARLY_CLOSE else dtime(16, 0)
    post_end = dtime(17, 0) if d in EARLY_CLOSE else dtime(20, 0)
    if dtime(4, 0) <= now < dtime(9, 30):
        return "premarket"
    if dtime(9, 30) <= now < close:
        return "regular"
    if close <= now < post_end:
        return "afterhours"
    return None


def next_session_start(ts: float, within: float = 75 * 60) -> float | None:
    """When trading resumes, if within `within` seconds (e.g. the 20:00–21:00 ET overnight pause)."""
    base = int(ts // 60) * 60
    for k in range(1, int(within // 60) + 1):
        if session_at(base + k * 60):
            return float(base + k * 60)
    return None


def session_times_uk(d: date) -> list[str]:
    """One trading day's sessions in UK time (the UK and US change clocks on different weekends)."""
    if not is_trading_day(d):
        return [f"{d:%a %d %b}: US market closed"]
    def uk(day: date, h: int, m: int = 0) -> str:
        return f"{datetime.combine(day, dtime(h, m), NY).astimezone(UK):%H:%M}"
    close, post = (13, 17) if d in EARLY_CLOSE else (16, 20)
    out = []
    if d >= OVERNIGHT_FIRST_DAY:
        out.append(f"Overnight {uk(d - timedelta(days=1), 21)}–{uk(d, 4)}")
    out += [f"Premarket {uk(d, 4)}–{uk(d, 9, 30)}", f"Regular {uk(d, 9, 30)}–{uk(d, close)}",
            f"After-hours {uk(d, close)}–{uk(d, post)}"]
    return [f"{d:%a %d %b} (UK time): " + " · ".join(out)]


# ─────────────────────────────── helpers ───────────────────────────────


def to_float(x) -> float | None:
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x) if math.isfinite(x) else None
    s = str(x).strip().replace("$", "").replace(",", "").replace("%", "")
    if s.upper() == "UNCH":
        return 0.0
    try:
        return float(s)
    except ValueError:
        return None


def fp(p: float | None) -> str:
    if p is None:
        return "?"
    return f"${p:.4f}" if p < 1 else f"${p:.3f}" if p < 10 else f"${p:.2f}"


def pct(x: float | None) -> str:
    return "?" if x is None else f"{x * 100:+.0f}%"


def human(n: float | None) -> str:
    if n is None:
        return "?"
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= div:
            return f"{n / div:.1f}{suf}"
    return f"{n:.0f}"


def clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def clock_line(ts: float) -> str:
    return (f"{datetime.fromtimestamp(ts, UK):%H:%M} UK / "
            f"{datetime.fromtimestamp(ts, NY):%H:%M} ET")


def age_str(seconds: float) -> str:
    m = max(0, int(seconds // 60))
    return f"{m}m ago" if m < 90 else f"{m // 60}h ago"


def localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


# ─────────────────────────────── HTTP ──────────────────────────────────


class Http:
    """requests wrapper with retries, back-off and per-source health counters."""

    def __init__(self) -> None:
        self.s = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=20)
        self.s.mount("https://", adapter)
        self.health: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        self._lock = threading.Lock()
        self._yahoo_primed = False

    def _mark(self, source: str, ok: bool) -> None:
        with self._lock:
            self.health[source][0 if ok else 1] += 1

    def prime_yahoo(self) -> None:
        if self._yahoo_primed:
            return
        self._yahoo_primed = True
        try:  # sets the consent cookie Yahoo expects; a 404 response is normal
            self.s.get("https://fc.yahoo.com", headers=YAHOO_HEADERS, timeout=10)
        except requests.RequestException:
            pass

    def _get(self, url, params, headers, source, timeout):
        last = ""
        for attempt in range(3):
            try:
                r = self.s.get(url, params=params, headers=headers, timeout=timeout)
            except requests.RequestException as e:
                last = type(e).__name__
                time.sleep(1 + attempt * 2)
                continue
            if r.status_code == 404:          # unknown/delisted symbol: not a source failure
                self._mark(source, True)
                return None
            if r.status_code == 429 or r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                time.sleep(2 + attempt * 3)
                continue
            if r.status_code != 200:
                last = f"HTTP {r.status_code}"
                break
            self._mark(source, True)
            return r
        self._mark(source, False)
        log.debug("GET failed %s (%s): %s", source, last, url)
        return None

    def get_json(self, url, params=None, headers=None, source="web", timeout=20):
        r = self._get(url, params, headers, source, timeout)
        if r is None:
            return None
        try:
            return r.json()
        except ValueError:
            self._mark(source, False)
            return None

    def get_text(self, url, params=None, headers=None, source="web", timeout=20):
        r = self._get(url, params, headers, source, timeout)
        return None if r is None else r.text

    def post(self, url, json_body=None, data=None, headers=None) -> bool:
        for attempt in range(3):
            try:
                r = self.s.post(url, json=json_body, data=data, headers=headers, timeout=15)
                if r.status_code == 429:
                    time.sleep(float(r.headers.get("Retry-After", 2)) + 0.5)
                    continue
                if r.status_code < 300:
                    return True
                log.warning("Alert POST failed (HTTP %s): %s", r.status_code, r.text[:200])
                return False
            except requests.RequestException as e:
                log.warning("Alert POST error: %s", e)
                time.sleep(1 + attempt)
        return False


# ─────────────────────────────── data: universe ────────────────────────

SYMBOL_RE = re.compile(r"^[A-Z]{1,5}$")
SKIP_NAME_RE = re.compile(r"\b(warrants?|units?|rights?|preferred|depositary shares? representing .*preferred|notes due)\b", re.I)


def fetch_universe(http: Http, cfg: Config) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for ex in cfg.exchanges:
        data = http.get_json(
            "https://api.nasdaq.com/api/screener/stocks",
            params={"tableonly": "true", "limit": "25", "offset": "0", "exchange": ex, "download": "true"},
            headers=NASDAQ_HEADERS, source="nasdaq", timeout=40)
        rows = (((data or {}).get("data") or {}).get("rows")) or []
        if not rows:
            log.warning("Universe: no rows for %s", ex)
        for row in rows:
            sym = (row.get("symbol") or "").strip().upper()
            name = (row.get("name") or "").strip()
            if not SYMBOL_RE.match(sym) or SKIP_NAME_RE.search(name):
                continue
            last = to_float(row.get("lastsale"))
            chg = to_float(row.get("netchange")) or 0.0
            if not last or last <= 0:
                continue
            prev = last - chg if last - chg > 0 else last
            if min(last, prev) < cfg.max_price and max(last, prev) >= cfg.min_price:
                out[sym] = {"name": name, "exchange": ex.upper(), "last": last, "prev": prev,
                            "volume": to_float(row.get("volume")) or 0, "mcap": to_float(row.get("marketCap"))}
    return out


# ─────────────────────────────── data: prices ──────────────────────────


@dataclass
class Series:
    symbol: str
    ts: list
    o: list
    h: list
    l: list
    c: list
    v: list
    prev_close: float | None


def parse_chart_result(res: dict | None, symbol: str | None = None) -> Series | None:
    if not res:
        return None
    meta = res.get("meta") or {}
    ts = res.get("timestamp") or []
    q = (((res.get("indicators") or {}).get("quote")) or [{}])[0] or {}
    c = q.get("close") or []
    n = min(len(ts), len(c))
    if n == 0:
        return None

    def col(key):
        arr = q.get(key) or []
        return arr if len(arr) >= n else [None] * n

    o, h, l, v = col("open"), col("high"), col("low"), col("volume")
    S = Series(symbol or meta.get("symbol") or "?", [], [], [], [], [], [],
               to_float(meta.get("chartPreviousClose")) or to_float(meta.get("previousClose")))
    for i in range(n):
        ci = to_float(c[i])
        if ci is None or ci <= 0:
            continue
        S.ts.append(int(ts[i]))
        S.c.append(ci)
        S.o.append(to_float(o[i]) or ci)
        S.h.append(max(to_float(h[i]) or ci, ci))
        S.l.append(min(to_float(l[i]) or ci, ci))
        S.v.append(to_float(v[i]))
    return S if S.c else None


def parse_spark(data) -> dict[str, Series]:
    """Handles both Yahoo spark response shapes (v7 nested and v8 flat)."""
    out: dict[str, Series] = {}
    if not isinstance(data, dict):
        return out
    if "spark" in data:
        for res in (data.get("spark") or {}).get("result") or []:
            sym = res.get("symbol")
            resp = (res.get("response") or [None])[0]
            s = parse_chart_result(resp, sym)
            if s and sym:
                out[sym] = s
    else:
        for sym, v in data.items():
            if isinstance(v, dict) and "close" in v and "timestamp" in v:
                res = {"meta": {"chartPreviousClose": v.get("chartPreviousClose") or v.get("previousClose")},
                       "timestamp": v.get("timestamp"), "indicators": {"quote": [{"close": v.get("close")}]}}
                s = parse_chart_result(res, sym)
                if s:
                    out[sym] = s
    return out


def fetch_spark(http: Http, symbols: list[str]) -> dict[str, Series]:
    http.prime_yahoo()
    out: dict[str, Series] = {}
    chunks = [symbols[i:i + 20] for i in range(0, len(symbols), 20)]

    def one(chunk):
        data = http.get_json("https://query1.finance.yahoo.com/v7/finance/spark",
                             params={"symbols": ",".join(chunk), "range": "1d", "interval": "5m",
                                     "includePrePost": "true"},
                             headers=YAHOO_HEADERS, source="yahoo")
        return parse_spark(data)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for res in pool.map(one, chunks):
            out.update(res)
    return out


def fetch_chart(http: Http, sym: str, interval="1m", rng="1d", prepost=True) -> Series | None:
    http.prime_yahoo()
    data = http.get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                         params={"interval": interval, "range": rng,
                                 "includePrePost": "true" if prepost else "false"},
                         headers=YAHOO_HEADERS, source="yahoo")
    res = (((data or {}).get("chart") or {}).get("result") or [None])[0]
    return parse_chart_result(res, sym)


def fetch_charts(http: Http, symbols: list[str]) -> dict[str, Series]:
    out = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for sym, s in zip(symbols, pool.map(lambda s: fetch_chart(http, s), symbols)):
            if s:
                out[sym] = s
    return out


def parse_splits(res: dict | None) -> list[dict]:
    """Yahoo split events → [{"d": "YYYY-MM-DD", "ratio": "1:35", "factor": 35.0}].
    factor = how much one old share's price is multiplied by (1:35 reverse split → ×35; 2:1 → ×0.5)."""
    out = []
    for ev in (((res or {}).get("events") or {}).get("splits") or {}).values():
        try:
            num, den = float(ev["numerator"]), float(ev["denominator"])
            d = datetime.fromtimestamp(int(ev["date"]), NY).date().isoformat()
        except (KeyError, TypeError, ValueError):
            continue
        if num > 0 and den > 0:
            out.append({"d": d, "ratio": ev.get("splitRatio") or f"{num:g}:{den:g}", "factor": den / num})
    return sorted(out, key=lambda x: x["d"])


def fetch_daily_stats(http: Http, sym: str) -> dict | None:
    http.prime_yahoo()
    data = http.get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                         params={"interval": "1d", "range": "6mo", "includePrePost": "false", "events": "split"},
                         headers=YAHOO_HEADERS, source="yahoo")
    if data is None:
        return None
    res = (((data or {}).get("chart") or {}).get("result") or [None])[0]
    splits = parse_splits(res)
    s = parse_chart_result(res, sym)
    if not s or len(s.c) < 15:
        return {"sigma": None, "avgvol": None, "splits": splits}
    today = datetime.now(NY).date()
    closes = [c for t, c in zip(s.ts, s.c) if datetime.fromtimestamp(t, NY).date() < today]  # whole days only
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0]
    rets = rets[-60:]
    vols = [v for v in s.v[:-1] if v][-60:]
    if len(rets) < 10:
        return {"sigma": None, "avgvol": None, "splits": splits}
    day_gains = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes)) if closes[i - 1] > 0]
    return {"sigma": statistics.pstdev(rets) or 0.05, "avgvol": statistics.mean(vols) if vols else 0,
            "closes": [round(x, 6) for x in closes[-10:]], "splits": splits,
            "maxg": max(day_gains[-125:]) if len(day_gains) >= 60 else None,
            "tr20": closes[-1] / closes[-21] - 1 if len(closes) >= 21 and closes[-21] > 0 else None}


def prior_trend(closes: list[float] | None) -> float | None:
    """Change over the daily closes before today (up to 10 sessions), e.g. -0.33 = already down 33%."""
    cl = [c for c in (closes or []) if c and c > 0]
    if len(cl) < 5:
        return None
    return cl[-1] / cl[0] - 1


def split_adjusted_prev(prev: float, last: float, splits: list[dict], today: str,
                        nasdaq_prev: float | None = None, nasdaq_last: float | None = None) -> tuple[float, str] | None:
    """A reverse split makes a stock look like it ran: Yahoo's intraday previous close is NOT
    split-adjusted, so a 1:35 split on a $0.10 stock shows as +3,400%. If a split took effect in the
    last few days and the apparent move matches its ratio better than "no move", re-base the previous
    close. With no split data, fall back to Nasdaq's own previous close (split-adjusted) when the two
    disagree by 2.5x or more — but only if Nasdaq's price matches the live price: its screener can lag
    a day, and a stale row must not erase a real run (WETO, 23 Nov 2026: +240% on 300M shares).
    Returns (adjusted_prev, note) or None when nothing needs fixing."""
    if prev <= 0 or last <= 0:
        return None
    move = math.log(last / prev)
    t = date.fromisoformat(today)
    for sp in reversed(splits or []):
        age = (t - date.fromisoformat(sp["d"])).days
        if 0 <= age <= 4 and sp["factor"] != 1:
            if abs(move - math.log(sp["factor"])) < abs(move):
                kind = "reverse split" if sp["factor"] > 1 else "split"
                return prev * sp["factor"], f"{sp['ratio']} {kind} on {sp['d']} — move re-based, not a real run"
            return None
    if nasdaq_prev and nasdaq_prev > 0 and nasdaq_last and abs(math.log(last / nasdaq_last)) < math.log(1.25):
        r = nasdaq_prev / prev
        if (r >= 2.5 or r <= 0.4) and abs(math.log(last / nasdaq_prev)) < abs(move):
            return nasdaq_prev, "Yahoo and Nasdaq previous close disagree (likely a split) — using Nasdaq's"
    return None


# Share sales a pump usually rides on: registrations and prospectuses (S-1/S-3/F-1/F-3/424B…) and 8-K item
# 3.02 (unregistered sale). Checked in the company's own SEC filing history, not just the live feed.
DILUTION_FORMS = ("S-1", "S-3", "F-1", "F-3", "424B", "SUPPL", "F-10")
# the company's own filing or wire release (Fintel headlines are summaries of the company's SEC filings)
WIRES = ("GlobeNewswire", "PR Newswire", "Business Wire", "ACCESS Newswire", "ACCESSWIRE", "Accesswire", "Newsfile")
CONFIRM_SOURCES = ("SEC", "SEC filing (Fintel)") + WIRES
# a 6-K / 8-K whose exhibit is one of these is a share sale too (JEM, 3 Dec 2026: "Form of Securities Purchase Agreement")
SALE_TEXT = re.compile(r"securities purchase agreement|placement agen|underwriting agreement|at[- ]the[- ]market|"
                       r"equity distribution|sales agreement|registered direct|private placement|warrant inducement|"
                       r"pricing of .{0,40}offering|public offering", re.I)
FORM_WORDS = [("424B", "share sale prospectus"), ("SUPPL", "share sale prospectus"), ("S-1", "share registration"),
              ("F-1", "share registration"), ("S-3", "shelf registration (lets it sell shares)"),
              ("F-3", "shelf registration (lets it sell shares)"), ("F-10", "share registration"),
              ("S-8", "employee share plan"), ("EFFECT", "registration effective (shares can now be sold)"),
              ("SC 13D", "5%+ stake, activist"), ("SCHEDULE 13D", "5%+ stake, activist"),
              ("SC 13G", "5%+ stake"), ("SCHEDULE 13G", "5%+ stake"), ("SC TO-T", "tender offer"),
              ("425", "merger communication"), ("DEF 14A", "shareholder meeting"), ("PRE 14A", "shareholder meeting"),
              ("25-NSE", "removal from an exchange"), ("10-Q", "quarterly report"), ("10-K", "annual report"),
              ("20-F", "annual report"), ("144", "insider plans to sell"), ("4", "insider trade")]
EX991 = re.compile(r"\b99\.1\s*[:\-–—]?\s*([A-Z][^|]{8,200}?)(?=\s+99\.2\b|\s+SIGNATURES?\b|\s+Exhibit\b|$)")
PURPOSE = re.compile(r"(?:furnishing|filing) this (?:current )?report on Form 6-K\s+(?:to|in order to)\s+"
                     r"(?:provide|furnish|report|announce)\s+([^.]{5,200})", re.I)
EX991_FILE = re.compile(r"ex[-_]?99[-_.]?0?1\b|ex991|exh?_?99_?1\b|dex991|exhibit[-_]?99[-_.]?1", re.I)
DATELINE = re.compile(r"\s(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},\s+\d{4}"
                      r"\s*(?:/|\(|--|–|—|-)")
# the city before the date: 'SINGAPORE,' 'ALBANY, NY,' 'Vancouver, British Columbia,'
CITY_TAIL = re.compile(r"(?:\s+[A-Z][A-Z.\-]+(?:\s[A-Z][A-Z.\-]+){0,2}|\s+[A-Z][a-z]+)"
                       r"(?:,\s*[A-Z][A-Za-z.]+(?:\s[A-Z][A-Za-z.]+)?)*,?\s*$")


def release_headline(text: str) -> str | None:
    """A press-release exhibit's headline: the text before its dateline ('ALBANY, NY, Dec. 3, 2026 /PRNewswire/ --')."""
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text[:200_000]))).strip()
    t = re.sub(r"^EX-99\.?1\s+\d+\s+\S+\s+", "", t)
    t = re.sub(r"^(?:PRESS RELEASE|NEWS RELEASE)(?: DATED [A-Za-z]+ \d{1,2}, \d{4})?\s*", "", t, flags=re.I)
    t = re.sub(r"^Exhibit 99\.?1\s*", "", t, flags=re.I)
    cut = re.search(r"\sExhibit 99\.?1\b", t)
    if cut and cut.start() > 10:
        t = t[:cut.start()]
    m = DATELINE.search(t[:1500])
    head = CITY_TAIL.sub("", t[:m.start()]) if m else t[:200]
    head = head.strip(" -–—:,")
    if len(head) < 12:
        return None
    if head.isupper():
        head = head.capitalize()
    return head[:160]


def form_words(form: str, items: str = "") -> str:
    f = (form or "").upper()
    if f.startswith("8-K"):
        labels = [SEC_ITEMS[i][2] for i in (items or "").split(",") if i.strip() in SEC_ITEMS]
        return ", ".join(dict.fromkeys(labels)) or "company report"
    if f.startswith("6-K"):
        return "company report"
    return next((w for k, w in FORM_WORDS if f == k or f.startswith(k + "/") or (len(k) > 2 and f.startswith(k))), f)


def fetch_filing_title(http: Http, cik: str, acc: str, doc: str, ua: str) -> str | None:
    """What a 6-K / 8-K is about: the headline of its press-release exhibit (99.1), else the exhibit's
    description or the 'to provide …' sentence in the filing itself."""
    if not (acc and doc):
        return None
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/"
    hdr = {"User-Agent": ua or "PennyScanner/1.0"}
    idx = http.get_json(base + "index.json", headers=hdr, source="sec", timeout=20)
    names = [x.get("name", "") for x in (((idx or {}).get("directory") or {}).get("item") or [])]
    ex = next((n for n in names if EX991_FILE.search(n) and n.lower().endswith((".htm", ".html", ".txt"))), None)
    if ex:
        head = release_headline(http.get_text(base + ex, headers=hdr, source="sec", timeout=20) or "")
        if head:
            return head
    t = http.get_text(base + doc, headers=hdr, source="sec", timeout=20)
    if not t:
        return None
    txt = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t[:400_000])))
    m = EX991.search(txt)
    title = m.group(1).strip() if m else None
    if not title or re.fullmatch(r"(Press release|News release)( dated [A-Za-z]+ \d{1,2}, \d{4})?\.?", title, re.I):
        m2 = PURPOSE.search(txt)
        title = m2.group(1).strip() if m2 else title
    return re.sub(r"\s+\d+$", "", title)[:160] if title else None


NAME_FILLER = {"the", "inc", "corp", "corporation", "holdings", "holding", "group", "limited", "ltd", "co", "company",
               "plc", "class", "common", "stock", "ordinary", "shares", "technologies", "technology", "international"}


def about_company(title: str, sym: str, name: str) -> bool:
    """Does a headline name the stock (ticker or the first real word of the company name)? Yahoo's ticker
    feed also carries general market stories ('Is Invesco QQQ a Buy?' under NTH, 7 Dec 2026)."""
    if re.search(rf"\b{re.escape(sym)}\b", title):
        return True
    words = [w for w in re.findall(r"[A-Za-z0-9&'.-]+", name or "") if w.lower().strip(".,") not in NAME_FILLER]
    key = words[0].strip(".,'") if words else ""
    if len(key) >= 3 and re.search(rf"\b{re.escape(key)}\b", title, re.I):
        return True
    # a renamed company still opens its own headline with a close name (Ohmyhome -> Ohmyswift, OMH, 4 Dec 2026)
    first = re.findall(r"[A-Za-z0-9]+", title)[:1]
    return len(key) >= 5 and bool(first) and first[0][:4].lower() == key[:4].lower()


def fetch_headlines(http: Http, sym: str, name: str = "") -> list[dict]:
    """The stock's own recent headlines: Yahoo's ticker feed (exact time) + Nasdaq's news by symbol
    (date only, with the publisher, so a company's own wire release can be told from coverage).
    Only headlines that name the company or ticker are kept."""
    out = []
    txt = http.get_text("https://feeds.finance.yahoo.com/rss/2.0/headline",
                        params={"s": sym, "region": "US", "lang": "en-US"}, headers={"User-Agent": BROWSER_UA}, source="news")
    for it in parse_rss(txt or ""):
        out.append({"title": it["title"], "src": "Yahoo News", "ts": it["ts"], "url": it["url"], "exact": True})
    # no "fallback": with it Nasdaq fills an empty list with general market stories
    data = http.get_json("https://api.nasdaq.com/api/news/topic/articlebysymbol",
                         params={"q": f"{sym}|stocks", "offset": "0", "limit": "8"},
                         headers=NASDAQ_HEADERS, source="nasdaq", timeout=15)
    for r in (((data or {}).get("data") or {}).get("rows") or []):
        try:
            ts = datetime.strptime(str(r.get("created", "")).strip(), "%b %d, %Y").replace(tzinfo=NY).timestamp()
        except ValueError:
            continue
        pub = str(r.get("publisher") or "Nasdaq").strip()
        src = pub if pub in WIRES else "SEC filing (Fintel)" if pub == "Fintel" else pub
        url = r.get("url") or ""
        out.append({"title": html.unescape(str(r.get("title") or "")).strip(), "src": src, "ts": ts,
                    "url": ("https://www.nasdaq.com" + url) if url.startswith("/") else url, "exact": False})
    seen: dict[str, dict] = {}
    uniq = []
    for h in sorted(out, key=lambda h: -h["ts"]):
        k = re.sub(r"\W+", "", h["title"].lower())[:60]
        if not h["title"] or (name and not about_company(h["title"], sym, name)):
            continue
        if k in seen:
            # the same story twice (Yahoo + Nasdaq): keep the exact time, but credit the company's own source
            if h["src"] in CONFIRM_SOURCES and seen[k]["src"] not in CONFIRM_SOURCES:
                seen[k]["src"] = h["src"]
            continue
        seen[k] = h
        uniq.append(h)
    return uniq


def fetch_recent_filings(http: Http, cik: str, ua: str) -> list[dict] | None:
    """[{form, date, items}] from SEC EDGAR's submissions file (newest first), or None if unreachable."""
    data = http.get_json(f"https://data.sec.gov/submissions/CIK{str(cik).zfill(10)}.json",
                         headers={"User-Agent": ua or "PennyScanner/1.0", "Accept-Encoding": "gzip, deflate"},
                         source="sec", timeout=20)
    rec = (((data or {}).get("filings") or {}).get("recent")) if isinstance(data, dict) else None
    if not rec or "form" not in rec:
        return None
    n = len(rec["form"])
    def col(k):
        v = rec.get(k) or []
        return v if len(v) >= n else [""] * n
    return [{"form": f, "date": d, "items": i, "acc": a, "doc": doc}
            for f, d, i, a, doc in zip(rec["form"], col("filingDate"), col("items"), col("accessionNumber"),
                                       col("primaryDocument"))]


def pump_flags(filings: list[dict] | None, splits: list[dict], today: date) -> list[str] | None:
    """Pump-and-dump warning signs: a share sale in the last 30 days or a reverse split in the last 60.
    None when the SEC history is unavailable (then nothing can be confirmed)."""
    if filings is None:
        return None
    flags = []
    for f in filings:
        try:
            age = (today - date.fromisoformat(f["date"])).days
        except ValueError:
            continue
        if age > 30:
            continue
        form = (f["form"] or "").upper()
        if (form.startswith(DILUTION_FORMS) or (form.startswith("8-K") and "3.02" in (f["items"] or ""))
                or SALE_TEXT.search(f.get("title") or "")):
            flags.append(f"share sale filed {f['date']} ({f['form']})")
            break
    for sp in splits or []:
        try:
            age = (today - date.fromisoformat(sp["d"])).days
        except ValueError:
            continue
        if 0 <= age <= 60 and sp.get("factor", 1) > 1:
            flags.append(f"{sp['ratio']} reverse split on {sp['d']}")
    return flags


def classify_filing(f: dict) -> tuple[str, int, str] | None:
    """(kind, weight, label) for one filing from a company's history, or None when it is routine.
    kind: blackswan | bearish | bullish | neutral. Used by the Trading 212 bot's SEC watch."""
    form = (f.get("form") or "").upper().strip()
    parts = []
    if form.startswith(DILUTION_FORMS) or SALE_TEXT.search(f.get("title") or ""):
        parts.append(("bearish", 3, "Share sale / offering (dilution)"))
    for prefix, spec in SEC_FORMS.items():
        if form.startswith(prefix):
            parts.append(spec)
    if form.startswith(("8-K", "6-K")):
        for item in re.findall(r"\d\.\d\d", f.get("items") or ""):
            if item in SEC_ITEMS:
                parts.append(SEC_ITEMS[item])
        if re.search(r"reverse (stock )?split", f.get("title") or "", re.I):
            parts.append(("bearish", 2, "Reverse split"))
    parts = [p for p in parts if p[0] != "neutral"]
    if not parts:
        return None
    return max(parts, key=lambda p: (_KIND_RANK[p[0]], p[1]))


def fetch_cik(http: Http, sym: str, ua: str) -> str | None:
    """SEC company number for any ticker, from EDGAR's company search (also finds renamed companies:
    BFLR = FingerMotion / FNGR, 7 Dec 2026). Used when the stock is outside the scanner's own list."""
    data = http.get_json("https://efts.sec.gov/LATEST/search-index", params={"keysTyped": sym},
                         headers={"User-Agent": ua or "PennyScanner/1.0"}, source="sec", timeout=15)
    for hit in (((data or {}).get("hits") or {}).get("hits") or []):
        src = hit.get("_source") or {}
        tickers = {t.strip().upper() for t in str(src.get("tickers") or "").split(",")}
        if sym.upper() in tickers or f"({sym.upper()}" in str(src.get("entity", "")).upper():
            return str(hit.get("_id") or "").lstrip("0") or None
    return None


def fetch_quote(http: Http, sym: str) -> dict | None:
    """Live quote in any session (overnight / pre / regular / after) from Nasdaq: price, % vs the last
    close, shares traded this session, last trade time, and the last regular close."""
    data = http.get_json(f"https://api.nasdaq.com/api/quote/{sym}/info",
                         params={"assetclass": "stocks"}, headers=NASDAQ_HEADERS, source="nasdaq", timeout=10)
    dd = (data or {}).get("data") or {}
    pd, sd = dd.get("primaryData") or {}, dd.get("secondaryData") or {}
    px = to_float(pd.get("lastSalePrice"))
    if not px:
        return None
    chg = to_float(pd.get("netChange"))
    close = to_float(sd.get("lastSalePrice")) if "Closed" in str(sd.get("lastTradeTimestamp") or "") else None
    base = px - chg if chg is not None and px - chg > 0 else close
    return {"name": (dd.get("companyName") or "").strip(), "exchange": dd.get("exchange") or "",
            "status": dd.get("marketStatus") or "", "price": px, "base": base,
            "pct": (px / base - 1) if base else None, "volume": to_float(pd.get("volume")),
            "ts": parse_nasdaq_time(pd.get("lastTradeTimestamp")), "close": close}


TICKER_ASK = re.compile(r"/?(?:WHY|CHECK|NEWS|WHAT)?[\s:]*\$?([A-Z]{1,5})\s*\??", re.I)
# words in a question that are never the ticker
ASK_WORDS = {"why", "check", "news", "what", "whats", "is", "are", "the", "on", "with", "about", "for", "of", "a",
             "an", "happening", "going", "moving", "up", "down", "stock", "stocks", "share", "shares", "price",
             "any", "there", "this", "that", "it", "its", "please", "pls", "can", "you", "me", "tell", "info",
             "catalyst", "today", "now", "just", "and", "or", "to", "in", "at", "how", "who", "did", "does", "do",
             "run", "running", "pump", "jump", "jumping", "spike", "spiking", "under", "over", "alert", "hi",
             "hello", "hey", "ok", "okay", "thanks", "lookup", "look", "find", "get", "show", "give", "s",
             "hows", "doing", "happened", "happen", "behind", "reason", "move", "moved", "rally"}
NOT_TICKERS = {"I", "A", "US", "UK", "ET", "AM", "PM", "OK", "CEO", "CFO", "FDA", "SEC", "AI", "IPO", "ETF", "USD",
               "NYSE", "OTC", "ATM", "EPS", "PR", "MOU", "WHY", "WHAT", "NEWS", "CHECK", "LOL", "TBH", "IMO"}


def ask_tickers(text: str) -> list[str]:
    """Ticker candidates in a free-form question, best first: $BFLR, then ALL-CAPS words, then any
    other word that isn't part of the question ('whats happening with bflr' -> BFLR)."""
    t = (text or "").strip()
    out: list[str] = []

    def add(w):
        w = w.upper().strip(".,!?:;'\"()")
        if 1 <= len(w) <= 5 and w.isalpha() and w not in out:
            out.append(w)

    for w in re.findall(r"\$([A-Za-z]{1,5})\b", t):
        add(w)
    words = re.findall(r"[A-Za-z$][A-Za-z.'$]*", t)
    for w in words:
        c = w.strip("$.'")
        if c.isupper() and c.isalpha() and c not in NOT_TICKERS:
            add(c)
    for w in words:
        c = w.strip("$.'").lower()
        if c.isalpha() and c not in ASK_WORDS and c.upper() not in NOT_TICKERS:
            add(c)
    return out[:3]


TREND_ASK = re.compile(
    r"\b(trend\w*|buy|buying|top|best|gainers?|movers?|hot|rising|risers?|up[- ]?trend\w*|climb\w*|picks?|"
    r"recommend\w*|momentum|runners?|winners?|bullish|breakouts?|ideas?|going up|moving up|heading up|"
    r"stocks? up|what.?s up today|scan|opportunit\w*)\b", re.I)
# extra words that only appear in a "what's trending?" question, never as the ticker
TREND_WORDS = {"trend", "trending", "trends", "buy", "buying", "top", "best", "gainer", "gainers", "mover", "movers",
               "hot", "rising", "riser", "risers", "uptrend", "uptrending", "climbing", "pick", "picks", "recommend",
               "recommendation", "recommendations", "momentum", "runner", "runners", "winner", "winners", "bullish",
               "breakout", "breakouts", "idea", "ideas", "heading", "should", "which", "good", "dollar", "dollars",
               "penny", "cheap", "list", "trade", "trades", "trading", "right", "scan", "opportunity",
               "opportunities", "market", "markets", "will", "might", "could", "would", "i", "we", "my", "worth",
               "between", "from", "less", "than", "more", "greater", "below", "above", "cents", "cent", "some",
               "most", "strong", "strongest", "go", "goes", "higher", "next", "tomorrow", "tonight", "premarket",
               "overnight", "after", "hours", "be", "currently", "price", "prices", "range", "uk", "us"}


EARLY_ASK = re.compile(
    r"(\b(early|doubl\w*|2x|two ?x|multi-?bagger\w*|explod\w*|moon\w*|next runners?|big runners?|potential)\b"
    r"|\d+\s*%|\bpercent\b|before (?:it|they) (?:run|go|move)\w*)", re.I)
TREND_WORDS |= {"early", "earlier", "double", "doubler", "doublers", "doubling", "multibagger", "explode", "moon",
                "percent", "very", "still", "yet", "but", "potential", "could", "something", "anything", "start",
                "starting", "began", "begin", "big", "huge", "before", "they", "them", "one", "ones", "x",
                "thing", "things", "like", "want", "need", "looking", "stuff", "maybe", "soon", "yes", "no"}


def is_early_question(text: str) -> bool:
    return bool(EARLY_ASK.search(text or ""))


def double_odds(gain: float, prev: float | None, session: str | None, data: dict | None = None) -> tuple[float, int, str] | None:
    """(share of past moves that became a +100% day, past moves, group) for a stock up `gain` now, from the
    60-day study: stocks reaching +100% / stocks reaching this step, same price band and session if 30+."""
    table = (data if data is not None else load_expected()).get("table") or {}
    steps = sorted({float(k.rsplit("|", 1)[1]) for k in table})
    step = max((x for x in steps if x <= gain + 1e-9), default=None)
    if step is None or step >= 1:
        return None
    band = "under1" if prev is not None and prev < 1 else "1to20"
    sess = "regular" if session == "regular" else "extended"
    for b, ss in ((band, sess), (band, "all"), ("all", "all")):
        n0 = (table.get(f"{b}|{ss}|{step:g}") or {}).get("n", 0)
        n1 = (table.get(f"{b}|{ss}|1") or {}).get("n")
        if n0 >= 30 and n1 is not None:
            where = {"under1": "under $1", "1to20": "$1–$20", "all": "all prices"}[b]
            return n1 / n0, n0, f"+{step * 100:.0f}%, {where}" + ("" if ss == "all" else f", {'regular hours' if ss == 'regular' else 'pre/after-hours'}")
    return None


def odds_text(o: tuple[float, int, str] | None) -> str:
    if not o:
        return "Odds of a +100% day: no study data"
    p, n, grp = o
    return f"Odds of a +100% day from here: ~1 in {max(1, round(1 / p)) if p > 0 else '50+'} ({n:,} past moves at {grp})"


def ask_range(text: str) -> tuple[float, float] | None:
    """Price range named in a question: 'under $1' -> (0, 1), '1-20' / '$1 to $20' -> (1, 20),
    'over $5' -> (5, 20), 'penny' / 'under a dollar' -> (0, 1). None = not named."""
    t = re.sub(r"\d+(?:\.\d+)?\s*(?:%|percent)|\b\d+x\b", " ", (text or "").lower().replace(",", ""))
    num = r"\$?(\d+(?:\.\d+)?)\s*(c|cents?)?"

    def val(n, c):
        return float(n) / (100 if c else 1)

    m = re.search(num + r"\s*(?:-|–|to|and)\s*" + num, t)
    if m:
        lo, hi = sorted((val(m.group(1), m.group(2)), val(m.group(3), m.group(4))))
        if hi > lo:
            return lo, hi
    m = re.search(r"(?:under|below|less than|cheaper than|<)\s*" + num, t)
    if m:
        return 0.0, val(m.group(1), m.group(2))
    m = re.search(r"(?:over|above|more than|greater than|>)\s*" + num, t)
    if m:
        lo = val(m.group(1), m.group(2))
        return lo, 20.0 if lo < 20 else lo * 5
    if re.search(r"under (?:a|one) dollar|\bpenny\b|\bsub[- ]?\$?1\b", t):
        return 0.0, 1.0
    return None


TRADES_RE = re.compile(r"\b(bought|sold|trades?|traded|trading today|positions?|p\s*&\s*l|pnl|profit|loss(es)?|"
                       r"co-?trader|the bot|my bot|t212|trading 212)\b|\bdid (you|it|we|the bot|the co-?trader) "
                       r"(buy|sell|trade)", re.I)


CLOSE_RE = re.compile(r"^/?(?:close|sell|exit|dump)\s+(half\s+)?(?:of\s+)?(?:my\s+)?\$?([A-Za-z]{1,5})(\s+half)?\s*[.!]?$",
                      re.I)
YES_RE = re.compile(r"^(yes|y|yes close|yes sell|confirm|do it)\s*[.!]?$", re.I)


BARE_TICKER_RE = re.compile(r"^/?(?:why|check|chart|what about|how about|news on|news for)?\s*\$?([A-Za-z]{1,5})\s*[?!.]?$",
                            re.I)
AUTOCLOSE_RE = re.compile(r"^/?auto[- ]?close(?:\s+(on|off))?\s*[.!]?$", re.I)
PIN_ON, PIN_OFF = "AUTO-CLOSE ON", "AUTO-CLOSE OFF"


def close_command(text: str):
    """'close FFAI' → ('FFAI', 1.0); 'sell half FFAI' / 'sell FFAI half' → ('FFAI', 0.5); else None."""
    m = CLOSE_RE.match((text or "").strip())
    if not m or m.group(2).lower() in ("all", "it", "them", "now", "out", "my"):
        return None
    return m.group(2).upper(), 0.5 if (m.group(1) or m.group(3)) else 1.0


def is_trades_question(text: str) -> bool:
    """'what did the co-trader buy today?', 'trades', 'positions', 'p&l yesterday', 'did you buy ABCD'."""
    return bool(TRADES_RE.search(text))


def trades_day(text: str, now: float):
    """The UK day a trades question is about: today, or yesterday when it says so."""
    d = datetime.fromtimestamp(now, ZoneInfo("Europe/London")).date()
    return d - timedelta(days=1) if re.search(r"\byesterday\b", text, re.I) else d


def is_trend_question(text: str) -> bool:
    return bool(TREND_ASK.search(text or ""))


def explicit_tickers(text: str) -> list[str]:
    """$BFLR, or an ALL-CAPS word in a message that isn't all capitals ('should I buy BFLR?')."""
    t = text or ""
    out = [w.upper() for w in re.findall(r"\$([A-Za-z]{1,5})\b", t)]
    if re.search(r"[a-z]", t):
        out += [w for w in re.findall(r"\b([A-Z]{2,5})\b", t) if w not in NOT_TICKERS and w not in out]
    return out[:3]


def fetch_night_prices(http: Http, symbols: list[str]) -> dict[str, float]:
    """Overnight (23/5) last prices from Nasdaq's watchlist quote, 20 symbols a call (its limit).
    Yahoo has no overnight bars. The watchlist's volume / previous close fields are the last full day's,
    so only the price is used here; fetch_night_trade confirms a move with tonight's own volume."""
    chunks = [symbols[i:i + 20] for i in range(0, len(symbols), 20)]

    def one(chunk):
        q = "&".join(f"symbol={s.lower()}%7cstocks" for s in chunk)
        data = http.get_json("https://api.nasdaq.com/api/quote/watchlist?" + q,
                             headers=NASDAQ_HEADERS, source="nasdaq", timeout=20)
        rows = (data or {}).get("data") if isinstance(data, dict) else None
        return rows if isinstance(rows, list) else []

    out: dict[str, float] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for rows in pool.map(one, chunks):
            for r in rows:
                sym, px = (r.get("symbol") or "").upper(), to_float(r.get("lastSalePrice"))
                if sym and px and px > 0:
                    out[sym] = px
    return out


def parse_nasdaq_time(text: str | None) -> float | None:
    """'Dec 6, 2026 9:14 PM ET' → epoch seconds."""
    try:
        return datetime.strptime(str(text).replace(" ET", "").strip(), "%b %d, %Y %I:%M %p").replace(tzinfo=NY).timestamp()
    except ValueError:
        return None


def fetch_night_trade(http: Http, sym: str) -> dict | None:
    """Tonight's last trade for one stock: {price, volume (shares since 21:00 ET), ts, bid, ask}."""
    data = http.get_json(f"https://api.nasdaq.com/api/quote/{sym}/info",
                         params={"assetclass": "stocks"}, headers=NASDAQ_HEADERS, source="nasdaq", timeout=10)
    pd = ((data or {}).get("data") or {}).get("primaryData") or {}
    px = to_float(pd.get("lastSalePrice"))
    if not px:
        return None
    return {"price": px, "volume": to_float(pd.get("volume")) or 0.0, "ts": parse_nasdaq_time(pd.get("lastTradeTimestamp")),
            "bid": to_float(pd.get("bidPrice")), "ask": to_float(pd.get("askPrice"))}


def fetch_bid_ask(http: Http, sym: str) -> tuple[float, float] | None:
    data = http.get_json(f"https://api.nasdaq.com/api/quote/{sym}/info",
                         params={"assetclass": "stocks"}, headers=NASDAQ_HEADERS, source="nasdaq", timeout=10)
    pd = ((data or {}).get("data") or {}).get("primaryData") or {}
    bid, ask = to_float(pd.get("bidPrice")), to_float(pd.get("askPrice"))
    if bid and ask and ask >= bid > 0:
        return bid, ask
    return None


def fetch_extended_volume(http: Http, sym: str, session: str, day: date) -> dict[int, float] | None:
    """Yahoo's 1-minute bars carry NO volume before 9:30 or after 16:00 ET (every bar reads 0), which
    left the volume checks unable to pass outside regular hours. Nasdaq's extended-trading feed lists
    the latest premarket / after-hours trades (time ET, price, shares); sum them per minute.
    Returns {minute_start_epoch: shares}, or None when the feed is unavailable."""
    if session not in ("premarket", "afterhours"):
        return None
    data = http.get_json(f"https://api.nasdaq.com/api/quote/{sym}/extended-trading",
                         params={"markettype": "pre" if session == "premarket" else "post",
                                 "assetclass": "stocks", "time": "0"},
                         headers=NASDAQ_HEADERS, source="nasdaq", timeout=10)
    rows = ((((data or {}).get("data") or {}).get("tradeDetailTable") or {}).get("rows"))
    if rows is None:
        return None
    out: dict[int, float] = defaultdict(float)
    for r in rows:
        try:
            hh, mm = (int(x) for x in str(r.get("time", "")).split(":")[:2])
            shares = float(str(r.get("shareVolume", "0")).replace(",", ""))
        except ValueError:
            continue
        out[int(datetime.combine(day, dtime(hh, mm), NY).timestamp())] += shares
    return dict(out)


def fill_volume(s: Series, vols: dict[int, float]) -> int:
    """Write per-minute volume into the bars Yahoo left empty. Returns how many bars were filled."""
    n = 0
    for i, t in enumerate(s.ts):
        if not s.v[i] and (t - t % 60) in vols:
            s.v[i] = vols[t - t % 60]
            n += 1
    return n


# ─────────────────────────────── analysis ──────────────────────────────


@dataclass
class Analysis:
    symbol: str
    last: float
    prev_close: float
    day_gain: float
    g5: float
    g15: float
    g30: float
    accel: float
    rel_vol: float | None
    dv15: float
    vwap: float | None
    hl_frac: float
    score: float
    last_ts: int
    n_bars: int
    day_vol: float = 0.0
    hod: float = 0.0
    legs: tuple = ()          # the last three 5-minute moves, oldest first


def accelerating(a: "Analysis", min_last: float = 0.02) -> bool:
    """Parabolic in the textbook sense: each 5-minute leg up is steeper than the one before."""
    if len(a.legs) != 3:
        return False
    r1, r2, r3 = a.legs
    return r1 > 0 and r1 < r2 < r3 and r3 >= min_last


def _price_at(ts, c, target, fallback):
    p = None
    for t, ci in zip(ts, c):
        if t <= target:
            p = ci
        else:
            break
    return p if p is not None else fallback


def _slope(ts, c, t0, t1):
    pts = [((t - t0) / 60.0, math.log(ci)) for t, ci in zip(ts, c) if t0 <= t <= t1]
    if len(pts) < 3:
        return None
    mx = sum(p[0] for p in pts) / len(pts)
    my = sum(p[1] for p in pts) / len(pts)
    den = sum((p[0] - mx) ** 2 for p in pts)
    if den == 0:
        return None
    return sum((p[0] - mx) * (p[1] - my) for p in pts) / den


def today_slice(s: Series) -> Series:
    day = datetime.fromtimestamp(s.ts[-1], NY).date()
    idx = [i for i, t in enumerate(s.ts) if datetime.fromtimestamp(t, NY).date() == day]
    pick = lambda arr: [arr[i] for i in idx]
    return Series(s.symbol, pick(s.ts), pick(s.o), pick(s.h), pick(s.l), pick(s.c), pick(s.v), s.prev_close)


def quick_metrics(s: Series, fallback_prev: float | None) -> tuple[float, float, float] | None:
    """(last, day_gain, 15m_gain) from any bar series (spark has 5-minute bars)."""
    t = today_slice(s)
    if not t.c:
        return None
    prev = t.prev_close or fallback_prev or t.o[0]
    last, anchor = t.c[-1], t.ts[-1]
    p15 = _price_at(t.ts, t.c, anchor - 15 * 60, t.o[0])
    return last, last / prev - 1, last / p15 - 1 if p15 else 0.0


def analyze(s: Series, fallback_prev: float | None) -> Analysis | None:
    t = today_slice(s)
    if len(t.c) < 3:
        return None
    ts, c, v = t.ts, t.c, t.v
    anchor = ts[-1]
    last = c[-1]
    prev = t.prev_close or fallback_prev or t.o[0]
    first_open = t.o[0]

    def gain(mins):
        p = _price_at(ts, c, anchor - mins * 60, first_open)
        return last / p - 1 if p else 0.0

    g5, g15, g30 = gain(5), gain(15), gain(30)
    pts = [_price_at(ts, c, anchor - m * 60, None) for m in (15, 10, 5)] + [last]
    legs = tuple(pts[i + 1] / pts[i] - 1 for i in range(3)) if all(pts) and ts[0] <= anchor - 15 * 60 else ()

    recent = _slope(ts, c, anchor - 10 * 60, anchor)
    prior = _slope(ts, c, anchor - 40 * 60, anchor - 10 * 60)
    if recent is None or recent < 0.002:   # under ~0.2%/min isn't a move worth calling acceleration
        accel = 1.0 if recent is None or recent >= 0 else 0.0
    elif prior is None:
        accel = 2.0 if recent > 0 else 0.0
    elif prior <= 0:
        accel = 4.0 if recent > 0 else 0.0
    else:
        accel = recent / prior

    cut = anchor - 15 * 60
    rec = [(ci, vi) for ti, ci, vi in zip(ts, c, v) if ti > cut]
    base = [vi for ti, vi in zip(ts, v) if ti <= cut and vi]
    rec_vols = [vi or 0 for _, vi in rec]
    dv15 = sum(ci * (vi or 0) for ci, vi in rec)
    rel_vol = None
    if len(base) >= 10 and rec_vols:
        rel_vol = (sum(rec_vols) / len(rec_vols)) / max(statistics.median(base), 1.0)

    num = sum(((hi + lo + ci) / 3) * (vi or 0) for hi, lo, ci, vi in zip(t.h, t.l, c, v))
    den = sum(vi or 0 for vi in v)
    vwap = num / den if den > 0 else None

    lows = t.l[-9:]
    hl_frac = (sum(1 for i in range(1, len(lows)) if lows[i] >= lows[i - 1]) / (len(lows) - 1)) if len(lows) > 1 else 0.0

    score = (
        clamp01((last / prev - 1) / 1.0) * 20
        + clamp01(g15 / 0.30) * 25
        + clamp01(g5 / 0.10) * 5
        + (clamp01((accel - 1) / 2.0) * 20 if accel > 1 else 0)
        + (clamp01(math.log(rel_vol) / math.log(10)) * 20 if rel_vol and rel_vol > 1 else (10 if rel_vol is None else 0))
        + 10 * hl_frac * (1.0 if vwap is None or last >= vwap else 0.5)
    )
    return Analysis(s.symbol, last, prev, last / prev - 1, g5, g15, g30, accel, rel_vol, dv15, vwap,
                    hl_frac, score, anchor, len(c), float(sum(x or 0 for x in v)), max(t.h), legs)


def runner_score(a: Analysis, u: dict, daily: dict | None, cats: list, session: str, now: float) -> tuple[float, list]:
    """How likely is this stock to extend into a 100%+ day? Built from what tends to precede big
    small-cap runners: tiny market cap (low float proxy), heavy share turnover, huge relative volume,
    a real bullish catalyst, clean trend (above VWAP, near highs) and still having room and time."""
    pts, why = 0.0, []
    mcap = u.get("mcap")
    if mcap:
        pts += 25 if mcap < 10e6 else 20 if mcap < 25e6 else 14 if mcap < 50e6 else 8 if mcap < 100e6 else 2
        why.append(f"mcap ${human(mcap)}")
    else:
        pts += 8
    shares = (mcap / u["last"]) if mcap and u.get("last") else None
    if not a.day_vol:
        # no volume at all = extended-hours volume feed down (Yahoo has none there): score volume
        # neutrally, like an unknown market cap, rather than ruling the stock out
        pts += 10 + 6
        why.append("volume unknown")
    if shares and a.day_vol:
        turn = a.day_vol / shares
        pts += 20 if turn >= 1 else 15 if turn >= 0.5 else 10 if turn >= 0.2 else 5 if turn >= 0.1 else 0
        if turn >= 0.1:
            why.append(f"{turn:.1f}x share turnover")
    avg = (daily or {}).get("avgvol")
    if avg and a.day_vol:
        rv = a.day_vol / avg
        pts += 15 if rv >= 20 else 12 if rv >= 10 else 8 if rv >= 5 else 4 if rv >= 2 else 0
        if rv >= 2:
            why.append(f"{rv:.0f}x normal volume")
    recent = [c for c in cats if now - c["ts"] < 86400]
    bull = max([c["w"] for c in recent if c["kind"] == "bullish"] or [0])
    pts += {5: 20, 4: 16, 3: 10, 2: 5}.get(bull, 0)
    if bull >= 2:
        why.append("major catalyst" if bull >= 4 else "bullish catalyst")
    if any(c["kind"] == "bearish" and c["w"] >= 3 for c in recent):
        pts -= 15
        why.append("⚠️ dilution news")
    if any(c["kind"] == "blackswan" for c in recent):
        pts -= 25
        why.append("⚠️ black-swan news")
    if a.vwap and a.last >= a.vwap:
        pts += 10 if a.hod and a.last >= a.hod * 0.9 else 5
    elif a.vwap is None and a.hod and a.last >= a.hod * 0.9:
        pts += 5   # no volume → no VWAP; holding near the high is the price-only equivalent
    if 0.20 <= a.day_gain <= 0.80:
        pts += 10
    elif a.day_gain < 0.20:
        pts += 5
    t = datetime.fromtimestamp(now, NY).time()
    if session == "premarket" or (session == "regular" and t < dtime(11, 0)):
        pts += 5
    return max(0.0, min(100.0, pts)), why


# ─────────────────────────────── buy / sell signals ────────────────────


@dataclass
class Setup:
    name: str
    entry: float
    stop: float
    t1: float
    t2: float
    risk_pct: float
    note: str


def find_buy_setup(s: Series, a: Analysis, cfg: Config) -> Setup | None:
    """Two classic small-cap momentum entries, on 1-minute bars:
       1) Pullback breakout — a strong leg up, an orderly pullback on lighter volume that holds
          above VWAP, then price breaks the high of day on a volume pick-up.
       2) VWAP reclaim — a runner dips under VWAP for several minutes, then reclaims it on volume.
    Both avoid buying straight into a vertical spike (no pullback = no setup)."""
    t = today_slice(s)
    n = len(t.c)
    if n < 15 or a.vwap is None or not cfg.in_range(a.prev_close) or a.day_gain < cfg.min_day_gain:
        return None
    H, L, C, O = t.h, t.l, t.c, t.o
    V = [x or 0 for x in t.v]
    last = C[-1]
    cur_vol = max(V[-1], V[-2] if n > 1 else 0)  # last bar is often still filling

    def build(name, entry, stop, note):
        risk = entry - stop
        if risk <= 0:
            return None
        rp = risk / entry
        if not (cfg.min_risk_pct <= rp <= cfg.max_risk_pct):
            return None
        return Setup(name, entry, stop, entry + cfg.target1_r * risk, entry + cfg.target2_r * risk, rp, note)

    # 1) pullback → high-of-day breakout
    hod_idx = max(range(n - 1), key=lambda i: H[i])
    hod = H[hod_idx]
    pb = range(hod_idx + 1, n - 1)
    if len(pb) >= 3 and last > hod and C[-2] <= hod * 1.005:
        pb_low = min(L[i] for i in pb)
        leg_low = min(L[: hod_idx + 1])
        leg = hod - leg_low
        retr = (hod - pb_low) / leg if leg > 0 else 1.0
        pb_vol = statistics.mean(V[i] for i in pb) or 1.0
        leg_vol = statistics.mean(V[max(0, hod_idx - 10): hod_idx + 1]) or 1.0
        if (0.08 <= retr <= 0.50 and pb_low >= a.vwap * 0.97 and pb_vol <= 0.8 * leg_vol
                and cur_vol >= 1.3 * pb_vol and last <= hod * 1.05):
            st = build("Pullback breakout", max(last, hod), pb_low * 0.99,
                       f"Broke HOD {fp(hod)} after a {retr * 100:.0f}% pullback held above VWAP")
            if st:
                return st

    # 2) VWAP reclaim
    if n >= 21 and C[-2] < a.vwap < last:
        prior = C[-11:-1]
        below = sum(1 for c in prior if c < a.vwap)
        # Normal volume = median of the minutes that actually traded. Thin stocks have many zero-volume
        # minutes: a plain median was then 0 and fell back to 1 share, so any trade looked like "95002x"
        # and the volume check passed on almost nothing. Too few traded minutes = no volume confirmation.
        traded = [v for v in V[-21:-1] if v > 0]
        base_vol = statistics.median(traded) if len(traded) >= 10 else None
        if (base_vol and below >= 5 and cur_vol >= 1.5 * base_vol
                and last / a.prev_close - 1 >= cfg.min_day_gain):
            dip_low = min(L[-11:-1])
            st = build("VWAP reclaim", last, dip_low * 0.99,
                       f"Reclaimed VWAP {fp(a.vwap)} on {cur_vol / base_vol:.1f}x volume after a {below}-minute dip")
            if st:
                return st
    return None


def runner_plan(s: Series, a: Analysis, cfg: Config) -> Setup | None:
    """Entry / stop / targets for a RUNNER heads-up, so it doesn't have to wait for a pullback setup.
    Stop just under the base the stock broke out of (lowest low 5–30 minutes ago), never wider than
    MAX_RISK_PCT or tighter than MIN_RISK_PCT. Targets are the usual TARGET1_R / TARGET2_R."""
    lows = today_slice(s).l
    if len(lows) < 10 or a.last <= 0:
        return None
    base = lows[-30:-4] if len(lows) >= 34 else lows[:-4]
    entry = a.last
    stop = max(min(base) * 0.99, entry * (1 - cfg.max_risk_pct))
    stop = min(stop, entry * (1 - cfg.min_risk_pct))
    risk = entry - stop
    return Setup("Runner", entry, stop, entry + cfg.target1_r * risk, entry + cfg.target2_r * risk, risk / entry,
                 "Stop sits just under the base it broke out of")


def entry_levels(a: Analysis, cfg: Config) -> tuple[float, float]:
    """(rise back above, skip if below) for a stock just called NO BUY. The skip line is VWAP, raised where
    a dip that deep would put the stop further away than MAX_RISK_PCT."""
    deepest = a.last * (1 - cfg.max_risk_pct) / 0.99
    return a.last, min(max(a.vwap or 0.0, deepest), a.last * 0.99)


def find_entry(s: Series, a: Analysis, w: dict, cfg: Config) -> tuple[str, Setup | None]:
    """Dip-and-recover entry after a NO BUY, from 1-minute bars that started after it.
    ("wait", None), ("failed", None) once the skip line is lost, or ("enter", plan)."""
    t = today_slice(s)
    i0 = next((i for i, x in enumerate(t.ts) if x > w["t"]), None)
    if i0 is None or len(t.ts) - i0 < 4:
        return "wait", None
    level, floor = w["level"], w["floor"]
    low_i = min(range(i0, len(t.ts)), key=lambda i: t.l[i])
    low = t.l[low_i]
    if low < floor:
        return "failed", None
    need = min(cfg.entry_min_dip, (1 - floor / level) / 2)   # a skip line close by allows only a small dip
    if low > level * (1 - need) or low_i == len(t.ts) - 1:
        return "wait", None
    if not level < a.last <= level * (1 + cfg.entry_max_over) or (a.vwap and a.last < a.vwap):
        return "wait", None
    vol = [x or 0 for x in t.v]
    dip = [v for v in vol[max(i0, low_i - 5): low_i + 1] if v > 0]
    if dip and max(vol[-3:]) < 1.2 * statistics.mean(dip):
        return "wait", None
    entry = a.last
    stop = min(low * 0.99, entry * (1 - cfg.min_risk_pct))
    risk = entry - stop
    if risk / entry > cfg.max_risk_pct + cfg.entry_max_over:
        return "wait", None
    return "enter", Setup("Dip entry", entry, stop, entry + cfg.target1_r * risk, entry + cfg.target2_r * risk,
                          risk / entry, f"Dipped to {fp(low)}, held above {fp(floor)}, rose back over {fp(level)}")


def fetch_day_bars(http: Http, sym: str, day: str) -> list[tuple[int, float, float, float]]:
    """(ts, high, low, close) 1-minute bars incl. pre/after-hours for one ET date (last 5 days)."""
    http.prime_yahoo()
    data = http.get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                         params={"interval": "1m", "range": "5d", "includePrePost": "true"},
                         headers=YAHOO_HEADERS, source="yahoo")
    res = (((data or {}).get("chart") or {}).get("result") or [None])[0]
    s = parse_chart_result(res, sym) if res else None
    if not s:
        return []
    return [(t, h, lo, c) for t, h, lo, c in zip(s.ts, s.h, s.l, s.c)
            if h and lo and c and datetime.fromtimestamp(t, NY).date().isoformat() == day]


def plan_outcome(plan: dict, bars: list[tuple[int, float, float, float]]) -> str:
    """What the buy plan did on real bars: the first of stop / target 1 to be touched (a bar touching
    both counts as stopped — the cautious reading), then whether target 2 followed."""
    if not plan.get("stop") or not plan.get("t1"):
        return "no plan"
    t1 = False
    for _, h, lo, _ in bars:
        if not t1:
            if lo <= plan["stop"]:
                return "Stopped out"
            if h >= plan["t1"]:
                t1 = True
        if t1 and plan.get("t2") and h >= plan["t2"]:
            return "Target 2 reached"
    return "Target 1 reached" if t1 else "Open: neither stop nor Target 1"


def early_breakout(s: Series, a: Analysis) -> bool:
    """Opened up 10-100%, then within two hours rose above both its first 15 minutes and its premarket high."""
    t = today_slice(s)
    mins = []
    for x in t.ts:
        d = datetime.fromtimestamp(x, NY)
        mins.append(d.hour * 60 + d.minute)
    op = [i for i, m in enumerate(mins) if 570 <= m < 585]
    pre = [i for i, m in enumerate(mins) if m < 570]
    if not op or not (585 <= mins[-1] < 690) or not a.vwap or a.last < a.vwap or a.prev_close <= 0:
        return False
    return 0.10 <= t.o[op[0]] / a.prev_close - 1 <= 1.0 and a.last > max(t.h[i] for i in op + pre)


def paper_result(plan: dict, bars: list[tuple[int, float, float, float]]) -> float | None:
    """Return before costs of a paper trade: buy at the first close after the alert, half out at Target 1 (stop
    then to breakeven), half the rest at Target 2, the remainder at the stop or the day's last price. A bar
    touching both stop and target counts as stopped."""
    if not plan.get("stop") or not plan.get("t1") or not plan.get("t2") or len(bars) < 2:
        return None
    entry, stop, left, got, stage = bars[0][3], plan["stop"], 1.0, 0.0, 0
    if not stop < entry < plan["t1"]:
        return None
    for _, h, lo, _c in bars[1:]:
        if lo <= stop:
            got, left = got + left * min(stop, h), 0.0
            break
        if stage == 0 and h >= plan["t1"]:
            got, left, stage, stop = got + 0.5 * plan["t1"], 0.5, 1, max(stop, entry)
        if stage == 1 and h >= plan["t2"]:
            got, left, stage, stop = got + 0.25 * plan["t2"], 0.25, 2, max(stop, plan["t1"])
    return (got + left * bars[-1][3]) / entry - 1


def check_exit(tr: dict, s: Series, a: Analysis, cfg: Config, now: float) -> tuple[str, str, bool] | None:
    """Return (kind, reason, closes_trade) for an open buy signal, updating the trade in place.
    kind: STOP | TRIM | SELL"""
    t = today_slice(s)
    since = [h for ts, h in zip(t.ts, t.h) if ts >= tr["ts"]]
    tr["high"] = max([tr.get("high", tr["entry"])] + since)
    price = a.last

    if price <= tr["stop"]:
        if tr.get("t1_hit"):
            return "SELL", f"Stop at breakeven {fp(tr['stop'])} hit — protect the gain", True
        return "STOP", f"Stop {fp(tr['stop'])} hit — setup failed, cut it", True
    if not tr.get("t2_hit") and price >= tr["t2"]:
        tr["t2_hit"] = tr["t1_hit"] = True
        tr["stop"] = max(tr["stop"], tr["t1"])
        return "TRIM", f"Target 2 {fp(tr['t2'])} hit — sell most, trail the rest (stop raised to {fp(tr['stop'])})", False
    if not tr.get("t1_hit") and price >= tr["t1"]:
        tr["t1_hit"] = True
        tr["stop"] = max(tr["stop"], tr["entry"])
        return "TRIM", f"Target 1 {fp(tr['t1'])} hit — sell part, stop moved to breakeven {fp(tr['stop'])}", False
    if tr.get("t1_hit"):
        if price <= tr["high"] * (1 - cfg.trail_pct):
            return "SELL", f"Trailing stop: down {cfg.trail_pct * 100:.0f}% from the high {fp(tr['high'])}", True
        if a.vwap and price < a.vwap:
            return "SELL", f"Lost VWAP {fp(a.vwap)} — momentum fading", True
    # blow-off / exhaustion candle
    if len(t.c) >= 10 and not tr.get("exhaust") and a.vwap:
        h, l, o, c = t.h[-1], t.l[-1], t.o[-1], t.c[-1]
        v = t.v[-1] or 0
        med = statistics.median([x or 0 for x in t.v]) or 1.0
        rng = h - l
        if rng > 0 and (h - max(o, c)) / rng >= 0.5 and v >= 3 * med and price >= a.vwap * 1.4:
            tr["exhaust"] = True
            return "TRIM", "Blow-off candle: huge volume with a long upper wick — consider taking profit", False
    if not tr.get("t1_hit") and now - tr["ts"] >= cfg.time_stop_min * 60 and price < tr["entry"]:
        return "SELL", f"Time stop: not working after {cfg.time_stop_min} min and below entry", True
    return None


# ─────────────────────────────── exit watch (parabolic / black swan) ───


def ema(values: list[float], span: int) -> list[float]:
    k = 2 / (span + 1)
    out, e = [], None
    for x in values:
        e = x if e is None else x * k + e * (1 - k)
        out.append(e)
    return out


def assess_exit(s: Series, a: Analysis, w: dict, cfg: Config, now: float,
                daily_closes: list | None = None, cats: list | None = None) -> tuple[bool, list, list]:
    """Is a stock that was flagged PARABOLIC / BLACK SWAN now in a confirmed downtrend with no
    recovery in sight?  Returns (exit, bearish_reasons, recovery_signs) and updates w["high"].

    Exit needs ALL of:
      • price below today's VWAP, and
      • at least EXIT_MIN_SIGNALS of: held under VWAP · big drop from the high since the alert ·
        lower highs + lower lows · falling 9-EMA under 20-EMA · sellers out-trading buyers ·
        under a falling 5-day average (multi-day)
      • NO recovery sign: higher low back above the 9-EMA · selling drying up while the low holds ·
        price pressing back up to VWAP · fresh strong bullish news."""
    t = today_slice(s)
    n = len(t.c)
    since = [h for ts, h in zip(t.ts, t.h) if ts >= w["t"]]
    w["high"] = max([w.get("high") or w.get("price") or 0.0] + since)
    if n < 20 or a.vwap is None:
        return False, [], ["not enough bars yet today"]
    C, H, L = t.c, t.h, t.l
    V = [x or 0 for x in t.v]
    last, vwap, peak = C[-1], a.vwap, w["high"]
    e9, e20 = ema(C, 9), ema(C, 20)
    bear, recovery = [], []

    # ── bearish evidence ──
    under = sum(1 for c in C[-20:] if c < vwap)
    if under >= 14:
        bear.append(f"below VWAP {fp(vwap)} for {under} of the last 20 bars")
    dd = 1 - last / peak if peak else 0.0
    if dd >= cfg.exit_drawdown:
        bear.append(f"down {dd * 100:.0f}% from the {fp(peak)} high since the alert")
    if n >= 30:
        hs = [max(H[i:i + 10]) for i in (n - 30, n - 20, n - 10)]
        ls = [min(L[i:i + 10]) for i in (n - 30, n - 20, n - 10)]
        if hs[0] > hs[1] > hs[2] and ls[0] > ls[1] > ls[2]:
            bear.append("lower highs and lower lows over the last 30 bars")
    if e9[-1] < e20[-1] and e9[-1] < e9[-6]:
        bear.append("9-EMA below 20-EMA and still falling")
    w30 = range(max(1, n - 30), n)
    down_v = sum(V[i] for i in w30 if C[i] < C[i - 1])
    up_v = sum(V[i] for i in w30 if C[i] > C[i - 1])
    if down_v > 0 and down_v >= 1.5 * up_v:
        bear.append(f"selling volume {down_v / up_v:.1f}x buying volume" if up_v
                    else "nearly all volume on falling bars")
    dc = [x for x in (daily_closes or []) if x]
    if len(dc) >= 6:
        sma5, sma5_prev = statistics.mean(dc[-5:]), statistics.mean(dc[-6:-1])
        if last < sma5 and sma5 < sma5_prev:
            bear.append(f"under a falling 5-day average {fp(sma5)}")

    # ── signs a recovery may be coming (any one blocks the exit alert) ──
    if last > e9[-1] and min(L[-5:]) > min(L[-10:-5]) and C[-1] > C[-6]:
        recovery.append("higher low forming, back above the 9-EMA")
    if n >= 30:
        dv_recent = sum(V[i] for i in range(n - 10, n) if C[i] < C[i - 1])
        dv_prior = sum(V[i] for i in range(n - 30, n - 10) if C[i] < C[i - 1]) / 2
        if dv_prior > 0 and dv_recent < 0.4 * dv_prior and min(L[-10:]) >= min(L[-30:-10]):
            recovery.append("selling drying up and the low is holding")
    if last >= vwap * 0.98:
        recovery.append(f"pressing back up to VWAP {fp(vwap)}")
    for c in cats or []:
        if c.get("kind") == "bullish" and c.get("w", 0) >= 4 and c.get("ts", 0) >= max(w["t"], now - 7200):
            recovery.append(f"fresh bullish news: {c.get('title', '')[:80]}")
            break

    ok = last < vwap and len(bear) >= cfg.exit_min_signals and not recovery
    return ok, bear, recovery


# ─────────────────────────────── catalysts ─────────────────────────────


@dataclass
class Catalyst:
    symbol: str
    source: str
    kind: str        # bullish | bearish | blackswan | halt | neutral
    weight: int      # 0-5
    title: str
    detail: str
    url: str
    ts: float
    key: str


HEADLINE_RULES = [
    ("blackswan", 5, "Bankruptcy", r"\bchapter (11|7)\b|\bbankruptcy\b|\breceivership\b|\binsolven"),
    ("blackswan", 5, "Regulator / fraud action", r"\bSEC (charges|suspends|halts)|trading suspension|\bfraud\b|\bindict|\bsubpoena"),
    ("blackswan", 4, "Clinical hold / FDA rejection", r"clinical hold|complete response letter|\bCRL\b|refus(e|al) to file"),
    ("blackswan", 4, "Going concern / restatement", r"going concern|\brestate(ment|s|d)?\b|non-reliance"),
    ("blackswan", 4, "Delisting decision", r"delisting determination|suspended from trading|(will be|to be) delisted|delisted from"),
    ("bullish", 5, "Buyout / merger", r"to be acquired|definitive (merger )?agreement|merger agreement|\bbuyout\b|tender offer|take[- ]private|go[- ]private"),
    ("bullish", 5, "FDA approval", r"\bFDA\b.{0,40}\b(approv|clear|grant)|\b(approv|clear)\w*\b.{0,30}\bFDA\b"),
    ("bullish", 4, "Positive trial data", r"met (its |the )?primary endpoint|positive (topline|top-line|phase|interim|pivotal)|statistically significant"),
    ("bullish", 3, "FDA designation", r"breakthrough (therapy|device)|fast track|orphan drug|priority review"),
    ("bullish", 3, "Big-name partner", r"\b(nvidia|tesla|amazon|microsoft|google|alphabet|apple|walmart|openai|spacex|pfizer|lockheed|boeing|department of (defense|energy)|pentagon)\b"),
    ("bullish", 3, "Contract / order", r"\bcontract\b|\bawarded\b|purchase order|\borders? (worth|valued|totaling)"),
    ("bullish", 2, "Partnership / licence", r"partnership|collaboration|licens(e|ing) agreement|strategic (alliance|investment)|joint venture|\bMOU\b|letter of intent"),
    ("bullish", 2, "Crypto / AI pivot", r"bitcoin|crypto|ethereum|solana|digital asset treasury|\bAI\b|artificial intelligence"),
    ("bullish", 2, "Buyback / insider buying", r"(share|stock) (buyback|repurchase)|insider (buy|purchase)"),
    ("bullish", 2, "Strong results", r"record revenue|revenue (up|increase|grew)|turns? profitable|first profitable"),
    ("bearish", 3, "Share offering (dilution)", r"public offering|registered direct|private placement|at[- ]the[- ]market|\bATM (program|offering|facility)|pricing of|warrant (inducement|exercise)|equity line"),
    ("bearish", 3, "Trial failure", r"did not meet|failed to (meet|achieve)|discontinu(e|es|ed|ing) (the )?(trial|study|development|program)"),
    ("bearish", 2, "Reverse split", r"reverse (stock |share )?split"),
    ("bearish", 2, "Listing deficiency", r"minimum bid|non-?compliance|deficiency (notice|letter)|delisting notice|nasdaq notification"),
    ("bearish", 1, "Executive exit", r"\b(CEO|CFO|chief executive|chief financial).{0,30}(resign|depart|step(s|ping)? down)"),
]
_RULES = [(k, w, lbl, re.compile(p, re.I)) for k, w, lbl, p in HEADLINE_RULES]
_KIND_RANK = {"blackswan": 3, "bearish": 2, "bullish": 1, "neutral": 0}


def classify_headline(text: str) -> tuple[str, int, str]:
    best = ("neutral", 0, "News")
    for kind, w, lbl, rx in _RULES:
        if rx.search(text) and (w, _KIND_RANK[kind]) > (best[1], _KIND_RANK[best[0]]):
            best = (kind, w, lbl)
    return best


SEC_ITEMS = {
    "1.01": ("bullish", 2, "Material agreement"), "1.02": ("bearish", 1, "Agreement terminated"),
    "1.03": ("blackswan", 5, "Bankruptcy / receivership"), "2.01": ("bullish", 2, "Acquisition / disposal completed"),
    "2.02": ("neutral", 1, "Results"), "2.04": ("blackswan", 4, "Debt default / acceleration"),
    "2.06": ("bearish", 2, "Material impairment"), "3.01": ("bearish", 2, "Delisting notice / transfer"),
    "3.02": ("bearish", 2, "Unregistered share sale (dilution)"), "3.03": ("bearish", 1, "Shareholder rights changed"),
    "4.01": ("bearish", 2, "Auditor change"), "4.02": ("blackswan", 4, "Past financials unreliable"),
    "5.01": ("bullish", 3, "Change in control"), "5.02": ("neutral", 1, "Officer / director change"),
    "5.03": ("neutral", 1, "Charter change (often reverse split)"), "5.07": ("neutral", 1, "Shareholder vote results"),
    "7.01": ("neutral", 1, "Reg FD disclosure"),
    "8.01": ("neutral", 1, "Other events"),
}
SEC_FORMS = {
    "6-K": ("neutral", 1, "Foreign issuer report"), "S-1": ("bearish", 3, "Share registration (dilution)"),
    "424B": ("bearish", 3, "Offering prospectus (dilution)"), "SC 13D": ("bullish", 2, "5%+ activist stake"),
    "SCHEDULE 13D": ("bullish", 2, "5%+ activist stake"), "425": ("bullish", 3, "Merger communication"),
    "SC TO-T": ("bullish", 4, "Tender offer"),
    "S-3": ("bearish", 3, "Shelf registration (lets it sell shares)"), "F-1": ("bearish", 3, "Share registration (dilution)"),
    "F-3": ("bearish", 3, "Shelf registration (lets it sell shares)"),
    "NT 10-K": ("bearish", 2, "Late annual report"), "NT 10-Q": ("bearish", 2, "Late quarterly report"),
    "NT 20-F": ("bearish", 2, "Late annual report"),
    "15-12": ("blackswan", 4, "Deregistration (going dark)"), "15-15": ("blackswan", 4, "Deregistration (going dark)"),
    "25-NSE": ("bearish", 3, "Exchange delisting"),
}
SEC_FEEDS = ["8-K", "6-K", "S-1", "424B", "SC 13D", "SCHEDULE 13D", "425", "SC TO-T",
             "S-3", "F-1", "F-3", "NT 10-K", "NT 10-Q", "15-12G", "15-12B", "25-NSE"]
SEC_TITLE_RE = re.compile(r"^(?P<form>.+?) - (?P<name>.+) \((?P<cik>\d{10})\) \((?P<role>[^)]+)\)\s*$")


def fetch_cik_map(http: Http, cfg: Config, universe: dict) -> dict[str, str]:
    data = http.get_json("https://www.sec.gov/files/company_tickers.json",
                         headers={"User-Agent": cfg.sec_ua or "PennyScanner/1.0"}, source="sec", timeout=30)
    out = {}
    for row in (data or {}).values() if isinstance(data, dict) else []:
        t = str(row.get("ticker", "")).upper()
        if t in universe:
            out[str(row.get("cik_str")).zfill(10)] = t
    return out


def parse_sec_atom(xml_text: str, cik_map: dict[str, str]) -> list[Catalyst]:
    out = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return out
    for entry in root:
        if localname(entry.tag) != "entry":
            continue
        f = {localname(ch.tag): ch for ch in entry}
        title = (f["title"].text or "") if "title" in f else ""
        m = SEC_TITLE_RE.match(title.strip())
        if not m:
            continue
        sym = cik_map.get(m["cik"])
        if not sym:
            continue
        form = m["form"].strip()
        summary = html.unescape((f["summary"].text or "") if "summary" in f else "")
        url = f["link"].get("href", "") if "link" in f else ""
        key = (f["id"].text or url) if "id" in f else url
        try:
            ts = datetime.fromisoformat((f["updated"].text or "").strip()).timestamp()
        except (KeyError, ValueError):
            ts = time.time()
        parts = []
        for prefix, spec in SEC_FORMS.items():
            if form.upper().startswith(prefix):
                parts.append(spec)
        for item in re.findall(r"Item (\d\.\d\d)", summary):
            if item in SEC_ITEMS:
                parts.append(SEC_ITEMS[item])
        if not parts:
            parts = [("neutral", 1, "Filing")]
        kind, weight, _ = max(parts, key=lambda p: (p[1], _KIND_RANK[p[0]]))
        labels = list(dict.fromkeys(p[2] for p in parts))
        out.append(Catalyst(sym, "SEC", kind, weight, f"{form}: {', '.join(labels[:3])}",
                            m["name"], url, ts, f"sec:{key}"))
    return out


HALT_CODES = {
    "T1": ("halt", "News pending"), "T2": ("halt", "News released"), "T3": ("halt", "News & resumption times"),
    "T5": ("halt", "Single-stock pause"), "T6": ("halt", "Extraordinary market activity"),
    "T12": ("blackswan", "Exchange requested more information"), "H4": ("blackswan", "Listing non-compliance"),
    "H9": ("blackswan", "Not current in filings"), "H10": ("blackswan", "SEC trading suspension"),
    "H11": ("blackswan", "Regulatory concern"), "LUDP": ("halt", "Volatility pause (LULD)"),
    "LUDS": ("halt", "Volatility pause (LULD straddle)"), "M": ("halt", "Volatility pause"),
    "MWC1": ("blackswan", "Market-wide circuit breaker"), "D": ("blackswan", "Delisted"),
}


def parse_halts(xml_text: str, universe: dict) -> list[Catalyst]:
    out = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return out
    for item in root.iter():
        if localname(item.tag) != "item":
            continue
        f = {localname(ch.tag): (ch.text or "").strip() for ch in item}
        sym = f.get("IssueSymbol", "").upper()
        if sym not in universe and not f.get("ReasonCode", "").startswith(("MWC",)):
            continue
        code = f.get("ReasonCode", "")
        kind, reason = HALT_CODES.get(code, ("halt", f"Halt code {code or '?'}"))
        try:
            ts = datetime.strptime(f"{f.get('HaltDate')} {f.get('HaltTime')}", "%m/%d/%Y %H:%M:%S").replace(tzinfo=NY).timestamp()
        except ValueError:
            ts = time.time()
        resume = f.get("ResumptionTradeTime") or ""
        detail = f"Halted {f.get('HaltTime', '?')} ET on {f.get('Market', '?')}"
        if f.get("PauseThresholdPrice"):
            detail += f" · pause price {f['PauseThresholdPrice']}"
        detail += f" · resumes {resume} ET" if resume else " · no resumption time yet"
        out.append(Catalyst(sym, "Halt", kind, 5 if kind == "blackswan" else 4, f"{code}: {reason}", detail,
                            "https://www.nasdaqtrader.com/trader.aspx?id=TradeHalts", ts,
                            f"halt:{sym}:{f.get('HaltDate')}:{f.get('HaltTime')}:{code}:{bool(resume)}"))
    return out


NEWS_FEEDS = [
    ("GlobeNewswire", "https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/GlobeNewswire%20-%20News%20about%20Public%20Companies"),
    ("PR Newswire", "https://www.prnewswire.com/rss/news-releases-list.rss"),
]
TICKER_IN_TEXT = re.compile(r"\b(?:NASDAQ|Nasdaq|NYSE(?:\s?American|\s?Arca|\s?MKT)?)\s*(?:CM|GM|GS)?\s*:\s*\"?([A-Z]{1,5})\b")


def parse_rss(xml_text: str) -> list[dict]:
    items = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return items
    for it in root.iter():
        if localname(it.tag) != "item":
            continue
        f = {localname(ch.tag): (ch.text or "").strip() for ch in it}
        try:
            ts = parsedate_to_datetime(f.get("pubDate", "")).timestamp()
        except (TypeError, ValueError):
            ts = time.time()
        desc = re.sub(r"<[^>]+>", " ", html.unescape(f.get("description", "")))
        items.append({"title": html.unescape(f.get("title", "")), "desc": desc, "url": f.get("link", ""),
                      "id": f.get("guid") or f.get("link") or f.get("title"), "ts": ts})
    return items


def news_catalysts(items: list[dict], source: str, universe: dict, symbol: str | None = None) -> list[Catalyst]:
    out = []
    for it in items:
        syms = {symbol} if symbol else set(TICKER_IN_TEXT.findall(it["title"] + " " + it["desc"][:600]))
        for sym in syms:
            if sym not in universe:
                continue
            kind, w, label = classify_headline(it["title"] + " " + it["desc"][:300])
            out.append(Catalyst(sym, source, kind, w, it["title"][:200], label, it["url"], it["ts"],
                                f"news:{sym}:{it['id']}"))
    return out


# ─────────────────────────────── state ─────────────────────────────────


class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.d = {"alerts": {}, "seen": {}, "catalysts": {}, "daily": {}, "universe": {}, "cik": {},
                  "rotation": 0, "notices": {}, "trades": {}, "watch": {}}
        if path.exists():
            try:
                self.d.update(json.loads(path.read_text()))
            except (ValueError, OSError):
                log.warning("State file unreadable; starting fresh")

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.d, separators=(",", ":")))
        tmp.replace(self.path)

    def prune(self, now: float, watch_days: int = 5) -> None:
        self.d["seen"] = {k: t for k, t in self.d["seen"].items() if now - t < 3 * 86400}
        self.d["alerts"] = {k: a for k, a in self.d["alerts"].items() if now - a["t"] < 86400}
        cats = {}
        for sym, lst in self.d["catalysts"].items():
            keep = [c for c in lst if now - c["ts"] < 86400]
            if keep:
                cats[sym] = keep[-5:]
        self.d["catalysts"] = cats
        today = datetime.fromtimestamp(now, NY).date().isoformat()
        self.d["daily"] = {s: v for s, v in self.d["daily"].items() if v.get("d") == today}
        self.d["trades"] = {s: t for s, t in self.d.get("trades", {}).items() if t.get("d") == today}
        self.d["entrywatch"] = {s: w for s, w in self.d.get("entrywatch", {}).items() if w.get("d") == today}
        self.d["watch"] = {s: w for s, w in self.d.get("watch", {}).items() if now - w["t"] < watch_days * 86400}
        cutoff = (datetime.fromtimestamp(now, NY).date() - timedelta(days=5)).isoformat()
        self.d["scorecard"] = {d: b for d, b in self.d.get("scorecard", {}).items() if d >= cutoff}
        self.d["confirmed"] = {d: b for d, b in self.d.get("confirmed", {}).items() if d >= cutoff}
        self.d["filings"] = {s: f for s, f in self.d.get("filings", {}).items() if f.get("d", "") >= cutoff}
        self.d["explain"] = {s: e for s, e in self.d.get("explain", {}).items() if now - e["t"] < 3600}

    def watch(self, kind: str, sym: str, price: float | None, now: float) -> None:
        """Put a PARABOLIC / BLACK SWAN stock on the exit watchlist (a new alert restarts the watch)."""
        if not price:
            return
        old = self.d.setdefault("watch", {}).get(sym)
        if old and not old.get("exited") and now - old["t"] < 86400:
            old["high"] = max(old.get("high") or 0, price)   # same day, still live: keep the original alert
            return
        self.d["watch"][sym] = {"kind": kind, "t": now, "price": price, "high": price}

    def seen(self, key: str) -> bool:
        return key in self.d["seen"]

    def mark_seen(self, key: str, now: float) -> None:
        self.d["seen"][key] = now

    def add_catalyst(self, c: Catalyst) -> None:
        self.d["catalysts"].setdefault(c.symbol, []).append(
            {"kind": c.kind, "w": c.weight, "title": c.title, "src": c.source, "url": c.url, "ts": c.ts})

    def best_catalyst(self, sym: str) -> dict | None:
        lst = self.d["catalysts"].get(sym) or []
        return max(lst, key=lambda c: (c["w"], c["ts"])) if lst else None

    def should_alert(self, kind: str, sym: str, price: float | None, now: float, cooldown_min: int,
                     realert_gain: float) -> bool:
        a = self.d["alerts"].get(f"{kind}:{sym}")
        if not a:
            return True
        if now - a["t"] >= cooldown_min * 60:
            return True
        return bool(kind in ("PARABOLIC", "OVERNIGHT") and price and a.get("price") and price >= a["price"] * (1 + realert_gain))

    def record_alert(self, kind: str, sym: str, price: float | None, now: float) -> None:
        self.d["alerts"][f"{kind}:{sym}"] = {"t": now, "price": price}

    def recently_alerted(self, now: float, within: float = 7200) -> set[str]:
        return {k.split(":", 1)[1] for k, a in self.d["alerts"].items() if now - a["t"] < within}


# ─────────────────────────────── alerts ────────────────────────────────

EMOJI = {"PARABOLIC": "🚀", "CATALYST": "⚡", "BLACKSWAN": "🦢", "HALT": "⛔", "CRASH": "📉", "INFO": "🟢", "WARN": "⚠️",
         "BUY": "✅", "TRIM": "💰", "SELL": "🔻", "STOP": "🛑", "RUNNER": "🔥", "EXIT": "🚪", "ENTRY": "👀",
         "OVERNIGHT": "🌙", "CONFIRMED": "📰", "NEWSLIST": "📋", "QUERY": "🔎", "TRENDING": "📈", "EARLY": "🌱"}
LABEL = {"PARABOLIC": "PARABOLIC", "CATALYST": "CATALYST", "BLACKSWAN": "BLACK SWAN", "HALT": "HALT",
         "CRASH": "CRASH", "INFO": "Scanner", "WARN": "Scanner warning",
         "BUY": "BUY SETUP", "TRIM": "TAKE PROFIT", "SELL": "SELL", "STOP": "STOP HIT", "RUNNER": "RUNNER WATCH",
         "EXIT": "EXIT / SELL", "ENTRY": "ENTER?", "OVERNIGHT": "OVERNIGHT MOVER",
         "CONFIRMED": "CONFIRMED NEWS", "NEWSLIST": "CONFIRMED-NEWS LIST", "QUERY": "CHECK", "TRENDING": "TRENDING UP", "EARLY": "EARLY RUNNERS"}
NTFY_TAGS = {"PARABOLIC": "rocket", "CATALYST": "zap", "BLACKSWAN": "swan", "HALT": "no_entry",
             "CRASH": "chart_with_downwards_trend", "INFO": "green_circle", "WARN": "warning",
             "BUY": "white_check_mark", "TRIM": "moneybag", "SELL": "small_red_triangle_down", "STOP": "octagonal_sign",
             "RUNNER": "fire", "EXIT": "door", "ENTRY": "eyes",
             "OVERNIGHT": "crescent_moon", "CONFIRMED": "newspaper", "NEWSLIST": "clipboard",
             "QUERY": "mag", "TRENDING": "chart_with_upwards_trend", "EARLY": "seedling"}


@dataclass
class Alert:
    kind: str
    symbol: str
    title: str
    lines: list = field(default_factory=list)
    links: list = field(default_factory=list)
    priority: int = 3
    price: float | None = None
    decision: list = field(default_factory=list)   # the three quick-decision lines shown first
    call: str = ""                                 # BUY | WATCH | NO BUY | HOLD | EXIT
    groups: list = field(default_factory=list)     # paper-trade groups this alert counts in


class Notifier:
    def __init__(self, cfg: Config, http: Http) -> None:
        self.cfg, self.http = cfg, http
        self.outbox: list = []      # Telegram messages that failed; the scanner keeps this list in its state
        self.channels = [n for n, ok in (("telegram", cfg.telegram_token and cfg.telegram_chat),
                                         ("discord", cfg.discord_webhook), ("ntfy", cfg.ntfy_topic)) if ok]
        if not self.channels:
            log.warning("No alert channel configured — alerts will only be printed to the log.")
        self.trader: Trader | None = None   # Trading 212 auto-trader, set by main() for scanning runs
        self.state: State | None = None

    def head(self, a: Alert) -> str:
        sym = f": {a.symbol}" if a.symbol else ""
        tag = f"[{self.cfg.name}] " if self.cfg.name else ""   # tells two scanners apart in one chat
        return f"{tag}{EMOJI[a.kind]} {LABEL[a.kind]}{sym}"

    def telegram(self, text: str) -> bool:
        return self.http.post(f"https://api.telegram.org/bot{self.cfg.telegram_token}/sendMessage",
                              json_body={"chat_id": self.cfg.telegram_chat, "text": text[:4000], "parse_mode": "HTML",
                                         "disable_web_page_preview": True}) is not False

    # ── auto-close switch: a pinned message in your chat, read by both scanners ──
    def pin_switch(self, on: bool) -> bool:
        text = (f"{'🟢' if on else '🔴'} {PIN_ON if on else PIN_OFF}: the co-trader "
                + ("may sell your own holdings again (peaks, slides, sell alerts, SEC)." if on else
                   "will NOT sell your own holdings automatically. Your 'close ABCD' requests and the "
                   "10% stop-losses still work.")
                + " Send 'autoclose on' / 'autoclose off' to change.")
        base = f"https://api.telegram.org/bot{self.cfg.telegram_token}"
        try:
            r = self.http.s.post(f"{base}/sendMessage", json={"chat_id": self.cfg.telegram_chat, "text": text},
                                 timeout=15)
            mid = ((r.json() or {}).get("result") or {}).get("message_id")
            if not mid:
                return False
            r = self.http.s.post(f"{base}/pinChatMessage", timeout=15, json={
                "chat_id": self.cfg.telegram_chat, "message_id": mid, "disable_notification": True})
            ok = r.status_code < 300
        except (requests.RequestException, ValueError) as e:
            log.warning("Auto-close switch not pinned: %s", e)
            return False
        if ok:
            self._switch = (time.time(), on)
        return ok

    def autoclose_switch(self, now: float) -> bool | None:
        """True / False from the pinned switch message, None when nothing is pinned. Checked every 2 min."""
        last = getattr(self, "_switch", None)
        if last and now - last[0] < 120:
            return last[1]
        if "telegram" not in self.channels:
            return None
        data = self.http.get_json(f"https://api.telegram.org/bot{self.cfg.telegram_token}/getChat",
                                  params={"chat_id": self.cfg.telegram_chat}, source="telegram", timeout=15)
        if data is None:
            return last[1] if last else None          # Telegram unreachable: keep the last known setting
        text = (((data.get("result") or {}).get("pinned_message") or {}).get("text") or "")
        val = False if PIN_OFF in text else True if PIN_ON in text else None
        if last and last[1] != val:
            log.info("Auto-close switch is now %s", {True: "ON", False: "OFF", None: "not set (on)"}[val])
        self._switch = (now, val)
        return val

    def apply_switch(self) -> None:
        tr = self.trader
        if tr is None or not hasattr(tr, "close_mine_env"):
            return
        try:
            tr.close_mine_on = tr.close_mine_env and self.autoclose_switch(time.time()) is not False
        except Exception as e:  # noqa: BLE001 — a switch problem must never stop alerts or trading
            log.warning("Auto-close switch check failed: %s", e)

    def resend(self) -> None:
        """Retry messages that failed earlier, oldest first, until they are too old to be useful."""
        if "telegram" not in self.channels:
            return
        while self.outbox:
            m = self.outbox[0]
            age = (time.time() - m["t"]) / 60
            if age > self.cfg.resend_min:
                log.warning("Giving up on a message that failed %.0f min ago", age)
            elif self.telegram(f"⏰ <b>Delayed {max(1, round(age))} min: check the price first</b>\n{m['text']}"):
                log.info("Resent a message that failed %.0f min ago", age)
                time.sleep(1.0)
            else:
                return
            self.outbox.pop(0)

    def send(self, a: Alert) -> None:
        if self.trader and self.trader.enabled and a.symbol:
            try:   # place / close the Trading 212 order first, then say what happened in this alert
                self.apply_switch()
                plan = ((self.state.d.get("trades") or {}).get(a.symbol)) if self.state else None
                a.lines.extend(self.trader.on_alert(a, plan, session_at(time.time())))
            except Exception:  # noqa: BLE001 — a trading problem must never stop the alerts
                log.exception("Trading 212 step failed for %s", a.symbol)
        log.info("ALERT %s %s — %s | %s", a.kind, a.symbol, a.title, " | ".join(a.decision + a.lines))
        if "telegram" in self.channels:
            top = "".join(f"<b>{html.escape(x)}</b>\n" for x in a.decision) + ("\n" if a.decision else "")
            text = top + f"<b>{html.escape(self.head(a))}</b> — {html.escape(a.title)}\n" + "\n".join(html.escape(x) for x in a.lines)
            if a.links:
                text += "\n" + " · ".join(f'<a href="{html.escape(u, quote=True)}">{html.escape(lbl)}</a>' for lbl, u in a.links)
            if not self.telegram(text):
                log.warning("Message for %s not sent, will retry", a.symbol or a.kind)
                self.outbox.append({"t": time.time(), "text": text})
                del self.outbox[:-50]
        if "discord" in self.channels:
            top = "".join(f"**{x}**\n" for x in a.decision) + ("\n" if a.decision else "")
            text = top + f"**{self.head(a)}** — {a.title}\n" + "\n".join(a.lines)
            if a.links:
                text += "\n" + " · ".join(f"[{lbl}](<{u}>)" for lbl, u in a.links)
            self.http.post(self.cfg.discord_webhook, json_body={"content": text[:1990]})
        if "ntfy" in self.channels:
            safe = lambda s: s.encode("latin-1", "ignore").decode("latin-1")
            title = a.decision[0] if a.decision else f"{LABEL[a.kind]}{': ' + a.symbol if a.symbol else ''} - {a.title}"
            headers = {"Title": safe(title).strip()[:200],
                       "Tags": NTFY_TAGS[a.kind], "Priority": str(max(1, min(5, a.priority)))}
            if a.links:
                headers["Click"] = a.links[0][1]
            self.http.post(f"{self.cfg.ntfy_server}/{self.cfg.ntfy_topic}",
                           data="\n".join(a.decision[1:] + a.lines).encode("utf-8"), headers=headers)
        if "telegram" in self.channels:
            time.sleep(1.0)  # Telegram allows ~1 msg/sec per chat


def links_for(sym: str, exchange: str) -> list[tuple[str, str]]:
    ex = "NYSE" if exchange.upper().startswith("NYSE") else "NASDAQ"
    return [("Chart", f"https://www.tradingview.com/chart/?symbol={ex}:{sym}"),
            ("News", f"https://finance.yahoo.com/quote/{sym}/news"),
            ("Filings", f"https://www.sec.gov/edgar/search/#/q=&entityName={sym}")]


# ─────────────────────────────── expected move left ─────────────────────
# expected_moves.json is built by study_expected.py from real 5-minute bars: for stocks already up
# +20/30/50/75/100/150/200% on the day (and within 10% of the high), how much further they really went.

_EXPECTED: dict | None = None


def load_expected(path: Path | None = None) -> dict:
    global _EXPECTED
    if _EXPECTED is None or path is not None:
        p = path or Path(__file__).with_name("expected_moves.json")
        try:
            _EXPECTED = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _EXPECTED = {}
    return _EXPECTED


def expected_stats(gain: float, prev: float | None, session: str, data: dict | None = None) -> tuple[float, dict] | None:
    """Past outcomes for a stock already up `gain` on the day: (step, stats) from the most specific
    group (price band + session) with enough cases, else a broader one. None below +20%."""
    table = (data if data is not None else load_expected()).get("table") or {}
    steps = sorted({float(k.rsplit("|", 1)[1]) for k in table})
    step = max((x for x in steps if x <= gain + 1e-9), default=None)
    if step is None:
        return None
    band = "under1" if prev is not None and prev < 1 else "1to20"
    sess = "regular" if session == "regular" else "extended"
    for b, ss in ((band, sess), (band, "all"), ("all", sess), ("all", "all")):
        st = table.get(f"{b}|{ss}|{step:g}")
        if st and st.get("n", 0) >= 30:
            return step, st
    return None


def prob_reach(dec: list[float], x: float) -> float | None:
    """Share of past moves whose further rise reached x, from the 10th…90th percentiles.
    0.0 means beyond the 90th percentile (under 10%); None means no data."""
    if len(dec) != 9:
        return None
    if x <= dec[0]:
        return 0.9
    for i in range(8):
        lo, hi = dec[i], dec[i + 1]
        if lo <= x <= hi:
            f = (x - lo) / (hi - lo) if hi > lo else 0.0
            return round(0.9 - 0.1 * (i + f), 3)
    return 0.0


# ─────────────────────────────── scanner ───────────────────────────────


ENTRY_GROUP = "rise after a dip"


class Scanner:
    def __init__(self, cfg: Config, http: Http, state: State, notifier: Notifier, clock=time.time) -> None:
        self.cfg, self.http, self.state, self.notifier, self.clock = cfg, http, state, notifier, clock
        if notifier is not None:
            notifier.outbox = state.d.setdefault("outbox", [])
        self.universe: dict[str, dict] = {}
        self.cik_map: dict[str, str] = {}
        self.last_quick: dict[str, tuple] = {}
        self.runner: dict[str, tuple[float, list]] = {}
        self.split_note: dict[str, str] = {}
        self.analysis: dict[str, Analysis] = {}
        self.breakout: dict[str, bool] = {}

    # ---- setup ----
    def load_universe(self) -> int:
        uni = fetch_universe(self.http, self.cfg)
        now = self.clock()
        if len(uni) >= 20:
            self.universe = uni
            self.state.d["universe"] = {"t": now, "rows": uni}
        else:
            cached = self.state.d.get("universe") or {}
            self.universe = cached.get("rows") or {}
            if self.universe:
                log.warning("Using cached universe from %s", age_str(now - cached.get("t", now)))
        today = datetime.fromtimestamp(now, NY).date().isoformat()
        cik = self.state.d.get("cik") or {}
        if cik.get("d") == today and cik.get("map"):
            self.cik_map = cik["map"]
        else:
            fresh = fetch_cik_map(self.http, self.cfg, self.universe) if self.universe else {}
            self.cik_map = fresh or cik.get("map") or {}
            if fresh:
                self.state.d["cik"] = {"d": today, "map": fresh}
        log.info("Universe: %d stocks %s on %s · %d mapped to SEC CIKs",
                 len(self.universe), self.cfg.range_label(), "/".join(e.upper() for e in self.cfg.exchanges), len(self.cik_map))
        return len(self.universe)

    # ---- catalysts ----
    def collect_catalysts(self) -> list[Catalyst]:
        cats: list[Catalyst] = []
        sec_headers = {"User-Agent": self.cfg.sec_ua or "PennyScanner/1.0", "Accept-Encoding": "gzip, deflate"}
        for form in SEC_FEEDS:
            txt = self.http.get_text("https://www.sec.gov/cgi-bin/browse-edgar",
                                     params={"action": "getcurrent", "type": form, "company": "", "dateb": "",
                                             "owner": "include", "start": "0", "count": "100", "output": "atom"},
                                     headers=sec_headers, source="sec")
            if txt:
                cats += parse_sec_atom(txt, self.cik_map)
            time.sleep(0.15)  # SEC fair-access: stay well under 10 req/s
        txt = self.http.get_text("https://www.nasdaqtrader.com/rss.aspx", params={"feed": "tradehalts"},
                                 headers={"User-Agent": BROWSER_UA}, source="halts")
        if txt:
            cats += parse_halts(txt, self.universe)
        for name, url in NEWS_FEEDS:
            txt = self.http.get_text(url, headers={"User-Agent": BROWSER_UA}, source="news")
            if txt:
                cats += news_catalysts(parse_rss(txt), name, self.universe)
        return cats

    def symbol_news(self, sym: str, now: float) -> Catalyst | None:
        txt = self.http.get_text("https://feeds.finance.yahoo.com/rss/2.0/headline",
                                 params={"s": sym, "region": "US", "lang": "en-US"},
                                 headers={"User-Agent": BROWSER_UA}, source="news")
        if not txt:
            return None
        cats = [c for c in news_catalysts(parse_rss(txt), "Yahoo News", self.universe, symbol=sym)
                if now - c.ts < 24 * 3600]
        for c in cats:
            if not self.state.seen(c.key):
                self.state.mark_seen(c.key, now)
                self.state.add_catalyst(c)
        return max(cats, key=lambda c: (c.weight, c.ts)) if cats else None

    def catalyst_alert(self, c: Catalyst, now: float) -> Alert | None:
        if c.kind == "halt":
            kind = "HALT"
        elif c.kind == "blackswan":
            kind = "BLACKSWAN"
        elif c.weight >= self.cfg.catalyst_min_weight:
            kind = "CATALYST"
        else:
            return None
        u = self.universe.get(c.symbol, {})
        q = self.last_quick.get(c.symbol)
        sentiment = {"bullish": "🟢 Bullish", "bearish": "🔴 Bearish (often dilution / pressure)",
                     "blackswan": "🦢 Black-swan event", "halt": "⛔ Trading halted"}.get(c.kind, "Neutral")
        lines = [f"{u.get('exchange', '')} · {u.get('name', '')}".strip(" ·"),
                 f"{sentiment} · {c.source} · {age_str(now - c.ts)}"]
        if c.detail and c.source != "SEC":
            lines.append(c.detail)
        if q:
            lines.append(f"Price {fp(q[0])} ({pct(q[1])} today, {pct(q[2])} in 15m)")
        else:
            lines.append(f"Last {fp(u.get('last'))} · prev close {fp(u.get('prev'))}")
        session = self.cfg.forced_session or session_at(now)
        lines.append(f"{SESSION_LABEL.get(session, 'Closed')} · {clock_line(now)}")
        links = ([("Source", c.url)] if c.url else []) + links_for(c.symbol, u.get("exchange", ""))[:2]
        prio = 5 if kind in ("BLACKSWAN", "HALT") else 4
        return Alert(kind, c.symbol, c.title, lines, links, prio, q[0] if q else None)

    # ---- price scan ----
    def quick_scan(self, syms: list[str]) -> dict[str, Series]:
        series = fetch_spark(self.http, syms) if syms else {}
        if syms and len(series) < max(5, 0.2 * len(syms)):
            n = self.cfg.fallback_per_cycle
            rot = self.state.d.get("rotation", 0) % max(len(syms), 1)
            batch = (syms[rot:] + syms[:rot])[:n]
            self.state.d["rotation"] = rot + n
            log.info("Batch price feed thin (%d/%d) — checking %d symbols individually", len(series), len(syms), len(batch))
            series.update(fetch_charts(self.http, batch))
        return series

    def fill_extended_volume(self, charts: dict[str, Series], session: str, now: float) -> set[str]:
        """Premarket / after-hours: add Nasdaq trade volume to Yahoo's volume-less bars.
        Returns the symbols whose extended-hours volume is known."""
        day = datetime.fromtimestamp(now, NY).date()
        syms = list(charts)
        with ThreadPoolExecutor(max_workers=6) as pool:
            res = list(pool.map(lambda sym: fetch_extended_volume(self.http, sym, session, day), syms))
        known = set()
        for sym, vols in zip(syms, res):
            if vols is not None:
                fill_volume(charts[sym], vols)
                known.add(sym)
        if syms and not known:
            log.warning("Extended-hours volume feed unavailable — judging %s moves on price only", session)
        return known

    def confirmed_catalyst(self, sym: str, now: float) -> tuple[dict | None, str]:
        """(catalyst, why) when a mover's news is real: the company's own SEC filing or wire press release,
        a strong bullish type (weight ≥3: FDA, buyout / merger, trial data, contract, big partner, control
        change), from the last 24 h, no bad news alongside, and no share sale (30 days) or reverse split
        (60 days) in its SEC history. Otherwise (None, the reason it isn't confirmed)."""
        cats = [c for c in self.state.d["catalysts"].get(sym) or [] if 0 <= now - c["ts"] < 24 * 3600]
        if any(c["kind"] in ("bearish", "blackswan") and c["w"] >= 2 for c in cats):
            return None, "bad news too"
        good = [c for c in cats if c["kind"] == "bullish" and c["w"] >= 3 and c["src"] in CONFIRM_SOURCES]
        if not good:
            return None, "no company filing / press release with real news"
        if not self.cik_for(sym):
            return None, "not in SEC's company list, so its filings can't be checked"
        td = trade_day(now)
        flags = pump_flags(self.filings_for(sym, now), self.daily_stats(sym, now).get("splits") or [], td)
        if flags is None:
            return None, "SEC filing history unavailable"
        if flags:
            return None, "pump risk: " + "; ".join(flags)
        return max(good, key=lambda c: (c["w"], c["ts"])), "ok"

    def cik_for(self, sym: str, lookup: bool = False) -> str | None:
        cik = next((k for k, v in self.cik_map.items() if v == sym), None)
        if cik or not lookup:
            return cik
        extra = self.state.d.setdefault("cik_extra", {})
        if sym not in extra:
            extra[sym] = fetch_cik(self.http, sym, self.cfg.sec_ua)
        return extra[sym]

    def filings_any(self, sym: str) -> list[dict] | None:
        """Filing history for any ticker (also ones outside the scanner's price range, e.g. your holdings)."""
        if not self.cik_for(sym, lookup=True):
            return None
        return self.filings_for(sym, time.time())

    def buy_risk(self, sym: str) -> list[str] | None:
        """Pump-and-dump warning signs before the bot buys: share sale in 30 days, reverse split in 60.
        None when the SEC history can't be read."""
        now = time.time()
        return pump_flags(self.filings_any(sym), self.daily_stats(sym, now).get("splits") or [], trade_day(now))

    def filings_for(self, sym: str, now: float) -> list[dict] | None:
        """The company's SEC filings (newest first, cached for the trading day); 6-K / 8-K from the last
        3 days carry a 'title' saying what they are about."""
        cik = self.cik_for(sym, lookup=sym in self.state.d.get("cik_extra", {}))
        if not cik:
            return None
        td = trade_day(now)
        cache = self.state.d.setdefault("filings", {})
        hit = cache.get(sym)
        if not hit or hit.get("d") != td.isoformat() or now - hit.get("t", 0) > 3600:
            fl = fetch_recent_filings(self.http, cik, self.cfg.sec_ua)
            if fl is None:
                return hit["f"] if hit else None
            old = {f.get("acc"): f.get("title") for f in (hit or {}).get("f") or [] if f.get("title")}
            hit = {"d": td.isoformat(), "t": now, "f": fl[:60]}
            cache[sym] = hit
            for f in hit["f"]:
                if f.get("acc") in old:
                    f["title"] = old[f["acc"]]
        since = trading_days_back(td, 2)
        for f in hit["f"][:12]:
            try:
                fd = date.fromisoformat(f["date"])
            except ValueError:
                continue
            if fd >= since and f["form"].upper().startswith(("6-K", "8-K")) and "title" not in f:
                f["title"] = fetch_filing_title(self.http, cik, f.get("acc", ""), f.get("doc", ""), self.cfg.sec_ua)
        return hit["f"]

    def explain(self, sym: str, now: float, name: str = "") -> dict:
        """What is behind a move: the stock's own headlines and SEC filings from the last 3 days, and any
        pump-and-dump signs. {"summary": one line for the decision, "lines": [news, filings, pump signs]}.
        Wire releases and filing summaries found here are stored as catalysts, so the confirmed list sees them."""
        cache = self.state.d.setdefault("explain", {})
        hit = cache.get(sym)
        if hit and 0 <= now - hit["t"] < 15 * 60:
            return hit
        td = trade_day(now)
        since = trading_days_back(td, 2)        # the last two sessions + today (Monday: from Thursday)
        since_ts = datetime.combine(since, dtime(0, 0), NY).timestamp()
        heads = [h for h in fetch_headlines(self.http, sym, self.universe.get(sym, {}).get("name", "") or name)
                 if since_ts <= h["ts"] <= now]
        best_good = best_bad = None
        for h in heads:
            kind, w, label = classify_headline(h["title"])
            h["kind"], h["w"] = kind, w
            c = Catalyst(sym, h["src"], kind, w, h["title"][:200], label, h["url"], h["ts"],
                         f"head:{sym}:{re.sub(r'\W+', '', h['title'].lower())[:60]}")
            if not self.state.seen(c.key):
                self.state.mark_seen(c.key, now)
                self.state.add_catalyst(c)
            if kind == "bullish" and w >= 3 and not best_good:
                best_good = h
            if kind in ("bearish", "blackswan") and w >= 2 and not best_bad:
                best_bad = h
        fl = self.filings_for(sym, now)
        recent = []
        for f in fl or []:
            try:
                fd = date.fromisoformat(f["date"])
            except ValueError:
                continue
            if fd < since:
                break
            if f["form"] in ("4", "4/A"):
                continue
            recent.append(f)
        flags = pump_flags(fl, self.daily_stats(sym, now).get("splits") or [], td)

        def when(h):
            t = datetime.fromtimestamp(h["ts"], UK)
            return f"{t:%a %d %b %H:%M} UK" if h["exact"] else f"{t:%a %d %b}"

        def fdesc(f):
            d = date.fromisoformat(f["date"])
            return f"{f['form']} {d:%d %b}: {f.get('title') or form_words(f['form'], f.get('items'))}"

        news = [f"{h['title'][:100]} ({h['src']}, {when(h)})" for h in heads[:2]]
        span = f"since {since:%a %d %b}"
        lines = [f"📰 News {span}: " + (" · ".join(news) if news else "none"),
                 f"📄 SEC filings {span}: " + (" · ".join(fdesc(f) for f in recent[:3]) if recent
                                               else "none" if fl is not None
                                               else "SEC unavailable" if not (self.cik_map or self.cik_for(sym, True))
                                               else "not checked (no SEC record)")]
        if flags is None:
            lines.append("Pump signs: SEC history unavailable")
        elif flags:
            lines.append("⚠️ Pump signs: " + "; ".join(flags))
        else:
            lines.append("✅ Pump signs: none (no share sale in 30 days, no reverse split in 60)")
        if best_bad:
            summary = f"BAD NEWS: {best_bad['title'][:80]} ({when(best_bad)})"
        elif best_good:
            summary = f"{best_good['title'][:80]} ({best_good['src']}, {when(best_good)})"
        elif heads:
            summary = f"{heads[0]['title'][:80]} ({when(heads[0])})"
        elif recent:
            summary = fdesc(recent[0])[:100]
        else:
            summary = f"none found in news or SEC filings since {since:%a %d %b}"
        if flags:
            summary += f" · ⚠️ {flags[0]}"
        hit = {"t": now, "summary": summary, "lines": lines}
        cache[sym] = hit
        return hit

    def attach_explain(self, al: Alert, now: float) -> None:
        """Put 'what is behind it' into an upside alert and name the catalyst in its decision line."""
        ex = self.explain(al.symbol, now)
        al.lines = [ln for ln in al.lines if not ln.startswith("No catalyst found")]
        at = len(al.lines) - 1 if al.lines and " UK / " in al.lines[-1] else len(al.lines)
        al.lines[at:at] = ex["lines"]
        if len(al.decision) >= 2 and not al.decision[1].startswith("Catalyst: none"):
            return
        if len(al.decision) >= 2:
            rest = al.decision[1].split(" · Up-trend left", 1)
            al.decision[1] = f"Catalyst: {ex['summary']}" + (" · Up-trend left" + rest[1] if len(rest) > 1 else "")

    def confirmed_news(self, session: str, now: float) -> list[Alert]:
        """📰 one alert per stock per trading day when a mover's catalyst is confirmed; the stock joins
        today's 📋 confirmed-news list. WATCH only, like everything else until it is proven on paper."""
        td = trade_day(now).isoformat()
        book = self.state.d.setdefault("confirmed", {}).setdefault(td, {})
        out = []
        tag = f" [{self.cfg.name}]" if self.cfg.name else ""
        for sym, (px, gain) in sorted(getattr(self, "movers", {}).items(), key=lambda x: -x[1][1]):
            if sym in book:
                book[sym].update({"last": px, "gain": gain})
                continue
            if self.cik_for(sym):
                self.explain(sym, now)           # pulls the stock's own headlines + filings in first
            cat, why = self.confirmed_catalyst(sym, now)
            if not cat:
                log.info("%s %s: not on the confirmed-news list (%s)", sym, pct(gain), why)
                continue
            u = self.universe.get(sym, {})
            book[sym] = {"t": now, "price": px, "gain": gain, "last": px, "title": cat["title"],
                         "src": cat["src"], "url": cat.get("url", ""), "news_ts": cat["ts"], "session": session}
            own = "filing" if cat["src"] == "SEC" else "press release"
            lines = [f"{SESSION_LABEL.get(session, session)} · {u.get('exchange', '')} · {u.get('name', '')}",
                     f"Price {fp(px)} ({pct(gain)} vs the last close)",
                     f"News: {cat['title']}",
                     f"Source: {cat['src']}, the company's own {own}, {age_str(now - cat['ts'])}",
                     "Checked: no share sale in 30 days, no reverse split in 60 days, no bad news today",
                     clock_line(now)]
            links = ([("News", cat["url"])] if cat.get("url") else []) + links_for(sym, u.get("exchange", ""))[:2]
            al = Alert("CONFIRMED", sym, f"{pct(gain)} to {fp(px)}, real news", lines, links, 5, px)
            al.call = "WATCH"
            al.decision = [f"👀 WATCH: {sym} at {fp(px)}, confirmed news, not proven{tag}",
                           f"Catalyst: {cat['title'][:90]} ({age_str(now - cat['ts'])}) · added to today's list",
                           "Enter: follow the stock's main alert for stop and targets"]
            out.append(al)
        return out

    def news_list(self, now: float) -> Alert:
        td = trade_day(now)
        book = self.state.d.get("confirmed", {}).get(td.isoformat(), {})
        rows = sorted(book.items(), key=lambda x: -x[1]["t"])
        lines = [f"{td:%a %d %b} · {len(rows)} stock{'s' if len(rows) != 1 else ''} with real, checked news"]
        for sym, r in rows:
            lines.append(f"• {sym} {pct(r['gain'])} at {fp(r['last'])} (listed at {fp(r['price'])}, "
                         f"{datetime.fromtimestamp(r['t'], UK):%H:%M} UK) · {r['title'][:70]} [{r['src']}]")
        lines.append(clock_line(now))
        return Alert("NEWSLIST", "", "today", lines, [], 3)

    def catalyst_verdict(self, sym: str, now: float, name: str = "") -> tuple[str, dict]:
        """(one-line verdict, explain() result): REAL NEWS / BAD NEWS / PUMP SIGNS / NO NEWS / NOT CONFIRMED."""
        self.cik_for(sym, lookup=True)
        ex = self.explain(sym, now, name)
        cat, _ = self.confirmed_catalyst(sym, now)
        flag_line = next((ln for ln in ex["lines"] if "Pump signs" in ln), "")
        if cat:
            verdict = f"✅ REAL NEWS: {cat['title'][:90]}"
        elif ex["summary"].startswith("BAD NEWS"):
            verdict = "❌ " + ex["summary"]
        elif flag_line.startswith("⚠️"):
            verdict = "⚠️ PUMP SIGNS: " + flag_line.split(": ", 1)[1][:90]
        elif ex["summary"].startswith("none found"):
            verdict = "❓ NO NEWS FOUND: momentum or a pump, size carefully"
        else:
            verdict = "❓ NEWS, NOT CONFIRMED: " + ("weak or promotional news" if "Pump signs: none" in flag_line
                                                  else "not the company's own strong news")
        return verdict, ex

    def range_universe(self, lo: float, hi: float, now: float) -> dict[str, dict]:
        """Every Nasdaq / NYSE stock priced lo–hi. The scanner's own list when the range sits inside it,
        else a fresh Nasdaq screener pull, kept for 6 hours."""
        if self.cfg.min_price <= lo and hi <= self.cfg.max_price and self.universe:
            src = self.universe
        else:
            cache = getattr(self, "_range_uni", {})
            self._range_uni = cache
            hit = cache.get((lo, hi))
            if hit and now - hit[0] < 6 * 3600:
                src = hit[1]
            else:
                src = fetch_universe(self.http, SimpleNamespace(exchanges=self.cfg.exchanges, min_price=lo,
                                                                max_price=hi))
                if src:
                    cache[(lo, hi)] = (now, src)
        return {s: u for s, u in src.items() if lo <= (u.get("prev") or u.get("last") or 0) < hi}

    def trending_report(self, lo: float, hi: float, now: float, top: int = 5, early: bool = False) -> Alert:
        """📈 'What's trending up?': the strongest up-trends right now among stocks priced lo–hi.
        Trending = up 5%+ on the day, still rising over the last 30 minutes, above VWAP, within 10% of the
        day's high, real dollar volume, split guard passed; ranked by momentum score, bad news / pump signs
        last. Each with its catalyst verdict and a stop / target if entered. WATCH only: no entry rule has
        a proven paper record yet, so this never says BUY.
        early=True: 🌱 'could go 100%+ but still early': up +20% to +50% (the study: going earlier than +20%
        only adds noise), at or near the day's high and still rising, ranked by the 100%+ day score, each
        with the real odds of a +100% day from that stage."""
        session = self.cfg.forced_session or session_at(now)
        kind = "EARLY" if early else "TRENDING"
        g_lo, g_hi = (0.20, 0.50) if early else (0.05, 99.0)
        label = f"${lo:g}–${hi:g}" if lo > 0 else f"under ${hi:g}"
        uni = self.range_universe(lo, hi, now)
        if not uni:
            return Alert(kind, "", label, ["Stock list unavailable from Nasdaq just now, try again shortly",
                                                 clock_line(now)], [], 2)
        rows = []          # (rank key, sym, price, gain, lines)
        if session == "overnight":
            td = trade_day(now)
            start = datetime.combine(td - timedelta(days=1), OVERNIGHT_START, NY).timestamp()
            prices = fetch_night_prices(self.http, sorted(uni))
            cands = sorted(((px / uni[s]["last"] - 1, s, px) for s, px in prices.items()
                            if uni.get(s, {}).get("last")), reverse=True)
            for gain, sym, px in [c for c in cands if c[0] <= g_hi + 0.2][:12]:
                if gain < g_lo:
                    break
                tr = fetch_night_trade(self.http, sym)
                if not tr or not tr["ts"] or tr["ts"] < start:
                    continue
                px, close = tr["price"], uni[sym]["last"]
                fix = split_adjusted_prev(close, px, self.daily_stats(sym, now).get("splits") or [], td.isoformat())
                close = fix[0] if fix else close
                gain, dv = px / close - 1, tr["volume"] * px
                if not g_lo <= gain <= g_hi or dv < self.cfg.min_dv_extended:
                    continue
                lines = [f"{pct(gain)} vs the {fp(close)} close · ${human(dv)} traded tonight",
                         "Overnight: thin, limit orders only · premarket re-check from 04:00 ET"]
                if early:
                    lines.insert(1, odds_text(double_odds(gain, close, session)) + " · no overnight history yet")
                rows.append((gain, sym, px, gain, lines))
        else:
            quick = fetch_spark(self.http, sorted(uni))
            stale = 30 * 60 if session else 4 * 86400     # market closed: the last session's moves
            q = {}
            for sym, s in quick.items():
                if not self.cfg.forced_session and now - s.ts[-1] > stale:
                    continue
                m = quick_metrics(s, uni[sym].get("prev"))
                if m and g_lo * 0.75 <= m[1] <= g_hi * 1.3:
                    q[sym] = m
            deep = sorted(q, key=lambda s: -(q[s][1] + 2 * max(q[s][2], 0)))[:25]
            charts = fetch_charts(self.http, deep)
            ext = session != "regular"
            known = (set() if not session else
                     self.fill_extended_volume(charts, session, now) if ext and charts else set(charts))
            min_dv = (self.cfg.min_dv_extended if ext else self.cfg.min_dv_regular) * 4
            for sym in deep:
                s, u = charts.get(sym), uni[sym]
                if not s or (not self.cfg.forced_session and now - s.ts[-1] > stale):
                    continue
                a = analyze(s, u.get("prev"))
                if not a:
                    continue
                if a.day_gain >= 0.15:
                    fix = split_adjusted_prev(a.prev_close, a.last, self.daily_stats(sym, now).get("splits") or [],
                                              datetime.fromtimestamp(now, NY).date().isoformat(),
                                              u.get("prev"), u.get("last"))
                    if fix:
                        s.prev_close = fix[0]
                        a = analyze(s, u.get("prev"))
                        if not a:
                            continue
                dv = a.day_vol * a.last
                off_high = a.last / a.hod - 1 if a.hod else 0.0
                if (not g_lo <= a.day_gain <= g_hi or a.g30 < 0 or (a.vwap is not None and a.last < a.vwap)
                        or off_high < -self.cfg.near_high or (sym in known and dv < min_dv)
                        or (early and (a.g15 < 0 or off_high < -0.05))):
                    continue
                bits = [f"{pct(a.day_gain)} today", f"{pct(a.g30)} last 30 min",
                        "above VWAP" if a.vwap else None,
                        "at the day's high" if off_high > -0.01 else f"{pct(off_high)} off the high",
                        f"${human(dv)} traded" if sym in known else "volume unknown"]
                lines = [" · ".join(b for b in bits if b)]
                plan = runner_plan(s, a, self.cfg)
                if plan:
                    lines.append(f"If you enter: stop {fp(plan.stop)} ({pct(-plan.risk_pct)}) · "
                                 f"target 1 {fp(plan.t1)} ({pct(plan.t1 / plan.entry - 1)})")
                rank = a.score + 10 * min(a.day_gain, 1.0)
                if early:
                    sc_, why = runner_score(a, u, self.daily_stats(sym, now),
                                            self.state.d["catalysts"].get(sym, []), session or "regular", now)
                    rank = sc_
                    lines.insert(1, odds_text(double_odds(a.day_gain, a.prev_close, session)))
                    lines.insert(2, f"100%+ day score {sc_:.0f}/100" + (f": {', '.join(why[:4])}" if why else ""))
                rows.append((rank, sym, a.last, a.day_gain, lines))
        rows.sort(key=lambda r: -r[0])
        picked = []
        for _, sym, px, gain, lines in rows[: top + 3]:
            try:
                verdict, _ = self.catalyst_verdict(sym, now, uni[sym].get("name", ""))
            except Exception:
                log.exception("Catalyst check failed for %s", sym)
                verdict = "❓ catalyst check failed"
            bad = 2 if verdict.startswith(("❌", "⚠️")) else 0 if verdict.startswith("✅") else 1
            picked.append((bad, sym, px, gain, lines, verdict))
        picked.sort(key=lambda r: r[0])                   # real news first, bad news / pump signs last
        picked = picked[:top]
        name = SESSION_LABEL.get(session, session) if session else "Market closed: the last session's moves"
        out = [f"{name} · {len(uni):,} stocks {label} checked"]
        for i, (bad, sym, px, gain, lines, verdict) in enumerate(picked, 1):
            out.append("")
            out.append(f"{i}. {sym} {fp(px)} ({pct(gain)}) · {uni[sym].get('name', '')[:40]}")
            out += ["   " + ln for ln in lines] + ["   " + verdict]
        if not picked:
            out.append("Nothing early right now (+20% to +50%, at its high, still rising, above VWAP)" if early else
                       "Nothing is trending up cleanly right now (up 5%+, still rising, above VWAP, near its high)")
        if early:
            base = double_odds(0.2, 0.5 if hi <= 1 else 5, session)
            out += ["", "Why +20%: going in earlier only added noise in the study, it did not catch more runners"
                    + (f" · at +20% ~1 in {round(1 / base[0])} became a +100% day" if base and base[0] else "")]
        out += ["", "Ask a ticker (e.g. BFLR) for the full check", clock_line(now)]
        al = Alert(kind, "", label, out, [], 3)
        al.call = "WATCH"
        good = [p[1] for p in picked if p[0] < 2]
        what = "early, could run 100%+" if early else "trending up now"
        al.decision = [f"👀 WATCH: {len(picked)} {what}, {label}" + (f" · best {', '.join(good[:3])}" if good else ""),
                       "No BUY: no entry rule has a proven paper record yet · ✅ real news ranks highest"]
        return al

    def why_report(self, sym: str, now: float) -> Alert:
        """🔎 A quick check on any stock, alert or not: live price and move, its own news and SEC filings,
        pump-and-dump signs, and a one-line verdict."""
        sym = sym.upper()
        q = fetch_quote(self.http, sym)
        if not q:
            return Alert("QUERY", sym, "not found", [f"No live quote for {sym} on Nasdaq / NYSE", clock_line(now)], [], 3)
        verdict, ex = self.catalyst_verdict(sym, now, q["name"])
        t = datetime.fromtimestamp(q["ts"], NY) if q["ts"] else None
        dv = q["volume"] * q["price"] if q["volume"] else None
        lines = [f"{q['status']} · {q['exchange']}",
                 f"Price {fp(q['price'])} ({pct(q['pct'])} vs the last close {fp(q['base'])})"
                 + (f" · {human(q['volume'])} shares (${human(dv)}) this session" if q["volume"] else "")
                 + (f" · last trade {t:%a %H:%M} ET" if t else "")]
        lines += ex["lines"]
        lines.append(clock_line(now))
        u = {"exchange": q["exchange"].split("-")[0]}
        al = Alert("QUERY", sym, f"{q['name'][:60]}", lines, links_for(sym, u["exchange"])[:2], 3, q["price"])
        al.decision = [f"{verdict} · {sym} {pct(q['pct'])} at {fp(q['price'])}", f"Catalyst: {ex['summary']}"]
        return al

    def trade_info(self, sym: str) -> dict | None:
        """What the co-trader's EARLY rule needs: today's move, last price, VWAP, last 15-min move."""
        a = self.analysis.get(sym)
        if a is None or time.time() - a.last_ts > 150:          # stale: fetch a fresh chart for this one stock
            try:
                s = fetch_charts(self.http, [sym]).get(sym)
                fresh = analyze(s, self.universe.get(sym, {}).get("prev")) if s else None
                if fresh:
                    a = self.analysis[sym] = fresh
            except Exception as e:  # noqa: BLE001 — a failed refresh just uses what we had
                log.warning("refresh %s failed: %s", sym, e)
        return None if not a else {"day_gain": a.day_gain, "last": a.last, "vwap": a.vwap, "g15": a.g15,
                                 "hod": a.hod}

    # ── plain-English questions, answered by Claude with the scanner's own tools ──
    @property
    def asker(self) -> Asker:
        if getattr(self, "_asker", None) is None:
            self._asker = Asker(state=self.state.d, tools={
                "stock_check": self._ai_stock, "movers": self._ai_movers,
                "my_portfolio": self._ai_portfolio, "co_trader": self._ai_trades})
        return self._asker

    @staticmethod
    def _alert_text(a: "Alert") -> str:
        return "\n".join([f"{a.symbol} {a.title}".strip()] + a.decision + a.lines)

    def _ai_stock(self, symbol: str) -> str:
        return self._alert_text(self.why_report(str(symbol).strip().lstrip("$").upper(), time.time()))

    def _ai_movers(self, price_range: str = "both", early: bool = False) -> str:
        ranges = {"under_1": [(0.0, 1.0)], "1_to_20": [(1.0, 20.0)]}.get(price_range, [(0.0, 1.0), (1.0, 20.0)])
        if not self.universe:
            self.load_universe()
        return "\n\n".join(self._alert_text(self.trending_report(lo, hi, time.time(), early=bool(early)))
                            for lo, hi in ranges)

    def _ai_portfolio(self) -> str:
        tr = self.notifier.trader
        if not (tr and tr.api):
            return "Trading 212 isn't connected."
        keep = ("quantity", "quantityInPies", "averagePricePaid", "currentPrice", "createdAt", "walletImpact", "ppl")
        pos = [{"ticker": (p.get("instrument") or {}).get("ticker"), "name": (p.get("instrument") or {}).get("name"),
                **{k: p[k] for k in keep if k in p}} for p in tr.api.positions()]
        return json.dumps({"account": tr.api.summary(), "holdings": pos,
                           "auto_close_on": bool(tr.close_mine_on)}, default=str)

    def _ai_trades(self, day: str = "today", symbol: str | None = None) -> str:
        tr = self.notifier.trader
        if not (tr and tr.api):
            return "Trading 212 isn't connected."
        when = trades_day(f"trades {day or 'today'}", time.time())
        return "\n".join(tr.trades_report(when, (symbol or "").upper() or None))

    def ai_answer(self, text: str) -> "Alert":
        try:   # 'typing…' while Claude works
            self.http.post(f"https://api.telegram.org/bot{self.cfg.telegram_token}/sendChatAction",
                           json_body={"chat_id": self.cfg.telegram_chat, "action": "typing"})
        except Exception:  # noqa: BLE001
            pass
        answer = self.asker.ask(text)
        return Alert("QUERY", "", "🤖 answer", [x for x in answer.split("\n")] or ["(no answer)"], [], 2)

    def autoclose_command(self, text: str) -> "Alert":
        """'autoclose off' pauses the co-trader selling your own holdings (both scanners), 'autoclose on'
        resumes it, 'autoclose' says which it is."""
        tr, n = self.notifier.trader, self.notifier
        want = (AUTOCLOSE_RE.match(text).group(1) or "").lower()
        if not tr.close_mine_env:
            return Alert("QUERY", "", "auto-close", ["Selling your holdings is switched off in GitHub "
                                                    "(T212_CLOSE_MINE=off), so there is nothing to pause."], [], 2)
        if want:
            if not n.pin_switch(want == "on"):
                return Alert("QUERY", "", "auto-close", ["Couldn't change the switch (Telegram didn't take the pin). "
                                                        "Try again in a minute."], [], 2)
            n.apply_switch()
            return Alert("QUERY", "", f"auto-close {want.upper()}", [
                ("Resumed: the co-trader may sell your holdings again on peaks, slides, sell alerts and bad "
                 "SEC filings." if want == "on" else
                 "Paused: the co-trader won't sell your holdings by itself. It still buys and sells its own "
                 "trades, your 10% stop-losses stay, and 'close ABCD' still works."),
                "Both scanners pick this up within 2 minutes. The switch is pinned at the top of this chat."], [], 2)
        on = n.autoclose_switch(time.time()) is not False
        return Alert("QUERY", "", f"auto-close is {'ON' if on else 'OFF'}",
                     ["Send 'autoclose off' to pause selling your holdings, 'autoclose on' to resume."], [], 2)

    def close_by_hand(self, text: str, now: float) -> "Alert":
        """'close FFAI' asks first; 'yes' within 5 minutes sells your shares (and the bot's) at market."""
        tr = self.notifier.trader
        cmd = close_command(text)
        if cmd:
            sym, part = cmd
            if not tr.close_mine_env:
                return Alert("QUERY", sym, "close", ["Selling your holdings is switched off (T212_CLOSE_MINE=off)."], [], 2)
            got = tr.mine(sym)
            bot = (tr.book["pos"].get(sym) or {}).get("qty") or 0
            if not got and not bot:
                return Alert("QUERY", sym, "close", [f"You don't hold {sym} outside pies on Trading 212."], [], 2)
            qty = (got[1] if got else 0) * (0.5 if part < 1 else 1) + bot * part
            px = f" (~${qty * got[3]:,.0f} at {fp(got[3])})" if got and got[3] else ""
            self.state.d["close_ask"] = {"sym": sym, "part": part, "t": now}
            return Alert("QUERY", sym, "confirm sell", [
                f"Sell {'half of ' if part < 1 else ''}your {sym}: about {qty:g} shares at market{px}?",
                "Reply YES within 5 minutes to sell. Anything else cancels."], [], 2)
        ask = self.state.d.pop("close_ask", None)
        if not ask or now - ask["t"] > 300:
            return Alert("QUERY", "", "nothing to confirm", ["No sell waiting for a YES (they expire after 5 min)."], [], 2)
        sym, part, session = ask["sym"], ask["part"], session_at(now)
        lines = []
        if tr.enabled:
            lines += tr.exit(sym, part, "your request", (self.state.d.get("trades") or {}).get(sym), session)
        lines += tr.close_mine(sym, part, "your request", session, force=True)
        return Alert("QUERY", sym, "sold on request", lines or [f"Nothing of {sym} to sell."], [], 2)

    def poll_commands(self, now: float) -> int:
        """Answer messages sent to the bot from YOUR chat only: a ticker ('BFLR', 'why BFLR', '$BFLR?'),
        a general question ('what's trending up?', 'top movers under $1', 'what to buy 1-20'), 'list'
        (today's confirmed-news list) or 'help'. Returns how many were answered."""
        if not (self.cfg.commands and self.cfg.telegram_token and self.cfg.telegram_chat):
            return 0
        off = self.state.d.get("tg_offset", 0)
        data = self.http.get_json(f"https://api.telegram.org/bot{self.cfg.telegram_token}/getUpdates",
                                  params={"offset": off, "timeout": 0, "allowed_updates": '["message"]'},
                                  source="telegram", timeout=15)
        done = 0
        for upd in (data or {}).get("result") or []:
            self.state.d["tg_offset"] = max(self.state.d.get("tg_offset", 0), int(upd.get("update_id", 0)) + 1)
            msg = upd.get("message") or {}
            if str((msg.get("chat") or {}).get("id")) != str(self.cfg.telegram_chat):
                continue                                   # never answer anyone else
            text = (msg.get("text") or "").strip()
            late = now - float(msg.get("date") or now)
            if late > 3600:
                continue                                   # old chat history: don't answer hours later
            note = [f"(asked {age_str(late)}, answered now)"] if late > 300 else []
            word = text.lower().lstrip("/")
            if not (close_command(text) or YES_RE.match(text)):
                self.state.d.pop("close_ask", None)       # any other message cancels a sell waiting for YES
            try:
                if word in ("list", "news", "today"):
                    al = self.news_list(now)
                elif word in ("help", "start", ""):
                    al = Alert("QUERY", "", "how to ask", [
                        "Ask anything in plain English: is FFAI worth holding? · why is the market down today? · "
                        "how is my portfolio doing? · what's the news on Tesla?",
                        "Send a ticker to check it: BFLR · why BFLR · $BFLR?",
                        "You get: price + move (any session), its own news, SEC filings, pump signs, a verdict",
                        "Ask what's trending: what's trending up? · top movers under $1 · what to buy 1-20",
                        "You get: the strongest up-trends right now, catalyst verdict, stop + target if entered",
                        "Early runners: could go 100% but still early? · early movers under $1 · next doubler 1-20",
                        "list = today's confirmed-news list",
                        "Co-trader: what did you buy today? · trades · positions · p&l yesterday · did you buy BFLR",
                        "Sell one of your holdings now: close FFAI · sell half FFAI (asks you to reply YES)",
                        "Pause / resume the co-trader selling your holdings by itself: autoclose off · autoclose on",
                        clock_line(now)], [], 2)
                elif AUTOCLOSE_RE.match(text) and self.notifier.trader:
                    al = self.autoclose_command(text)
                elif (close_command(text) or YES_RE.match(text)) and self.notifier.trader and self.notifier.trader.api:
                    al = self.close_by_hand(text, now)
                elif is_trades_question(text) and self.notifier.trader and self.notifier.trader.api:
                    tick = (explicit_tickers(text) or [None])[0]
                    al = Alert("QUERY", "", "co-trader trades",
                               self.notifier.trader.trades_report(trades_day(text, now), tick), [], 2)
                elif self.asker.on and not BARE_TICKER_RE.match(text):
                    al = self.ai_answer(text)               # any question in plain English
                else:
                    al = None
                    cands = explicit_tickers(text)
                    if not cands and (is_trend_question(text) or is_early_question(text)):
                        # a general question: try leftover words as tickers ('should i buy bflr'), else the list
                        cands = [c for c in ask_tickers(text) if c.lower() not in TREND_WORDS]
                        for cand in cands:
                            rep_ = self.why_report(cand, now)
                            if rep_.title != "not found":
                                al = rep_
                                break
                        if al is None:
                            rng = ask_range(text)
                            ranges = [rng] if rng else [(0.0, 1.0), (1.0, 20.0)]
                            early = is_early_question(text)
                            reps = [self.trending_report(lo, hi, now, early=early) for lo, hi in ranges]
                            for r in reps[:-1]:
                                r.lines = note + r.lines
                                self.notifier.send(r)
                            al = reps[-1]
                    for cand in ([] if al else ask_tickers(text)):   # first word that is a real, quoted stock
                        rep_ = self.why_report(cand, now)
                        if rep_.title != "not found":
                            al = rep_
                            break
                    if al is None and self.asker.on:
                        al = self.ai_answer(text)           # not a stock after all ('hi', 'spy?'): ask Claude
                    if al is None:
                        al = Alert("QUERY", "", "no ticker found", [
                            f"Got: '{text[:60]}'",
                            "Send the ticker, e.g. BFLR (or: why BFLR · what's happening with BFLR)",
                            "Plain-English questions need the AI switched on (ANTHROPIC_API_KEY in GitHub)."], [], 2)
            except Exception:                              # one bad lookup must not stop the scan
                log.exception("Command %r failed", text)
                al = Alert("QUERY", "", "lookup failed", [f"Couldn't check '{text[:40]}' just now, try again"], [], 2)
            al.lines = note + al.lines
            self.notifier.send(al)
            done += 1
            if done >= 5:
                break
        return done

    def wait(self, seconds: float) -> None:
        """Sleep between cycles, answering your questions every ~10 s meanwhile."""
        end = time.time() + max(0.0, seconds)
        while True:
            if self.cfg.commands:
                try:
                    if self.poll_commands(time.time()):
                        self.state.save()
                except Exception:
                    log.exception("Telegram command check failed")
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(10.0, left) if self.cfg.commands else left)

    def night_scan(self, now: float) -> list[Alert]:
        """Overnight (23/5, 21:00–04:00 ET): every stock's Nasdaq price against the last regular close.
        A +20% move (the rule that caught 13 of 14 extended-hours runners) is confirmed with a real trade
        tonight and real dollar volume, passed through the split guard, and sent as 🌙 WATCH only: there
        is no overnight track record yet, so it never says BUY."""
        td = trade_day(now)
        start = datetime.combine(td - timedelta(days=1), OVERNIGHT_START, NY).timestamp()
        night = self.state.d.setdefault("night", {})
        if night.get("d") != td.isoformat():
            night.clear()
            night.update({"d": td.isoformat(), "hi": {}})
        prices = fetch_night_prices(self.http, sorted(self.universe))
        if self.universe and not prices:
            log.warning("Overnight prices unavailable from Nasdaq this cycle")
        self.last_quick, cands = {}, []
        for sym, px in prices.items():
            close = (self.universe.get(sym) or {}).get("last")
            if not close:
                continue
            gain = px / close - 1
            night["hi"][sym] = max(night["hi"].get(sym, 0.0), px)
            self.last_quick[sym] = (px, gain, 0.0)
            if gain >= self.cfg.early_gain and self.cfg.in_range(close):
                cands.append(sym)
        cands.sort(key=lambda s: -self.last_quick[s][1])
        alerts = []
        uk_open = f"{datetime.combine(td, dtime(4, 0), NY).astimezone(UK):%H:%M}"
        tag = f" [{self.cfg.name}]" if self.cfg.name else ""
        for sym in cands[: self.cfg.max_deep_scans]:
            u = self.universe.get(sym, {})
            tr = fetch_night_trade(self.http, sym)
            if not tr or not tr["ts"] or tr["ts"] < start:
                log.info("%s overnight skipped: no trade since 21:00 ET (stale quote)", sym)
                continue
            px, close = tr["price"], u["last"]
            fix = split_adjusted_prev(close, px, self.daily_stats(sym, now).get("splits") or [], td.isoformat())
            if fix:
                log.info("%s overnight: %s", sym, fix[1])
                close = fix[0]
                self.split_note[sym] = fix[1]
            gain = px / close - 1
            dv = tr["volume"] * px
            hi = max(night["hi"].get(sym, 0.0), px)
            if gain < self.cfg.early_gain:
                continue
            if dv < self.cfg.min_dv_extended:
                log.info("%s overnight skipped: %s on only $%s traded tonight", sym, pct(gain), human(dv))
                continue
            self.movers[sym] = (px, gain)
            if px < hi * (1 - self.cfg.near_high):
                log.info("%s overnight skipped: fading, %s below tonight's high %s", sym, pct(px / hi - 1), fp(hi))
                continue
            cats = [c for c in self.state.d["catalysts"].get(sym, []) if now - c["ts"] < 24 * 3600]
            good = [c for c in cats if c["kind"] == "bullish"]
            if gain >= 1.5 and not good:
                # an unexplained 2.5x overnight is more often a reverse split the data hasn't caught up with
                log.info("%s overnight skipped: %s with no news (possible split not yet in the data)", sym, pct(gain))
                continue
            if not self.state.should_alert("OVERNIGHT", sym, px, now, self.cfg.cooldown_min, self.cfg.realert_gain):
                continue
            self.last_quick[sym] = (px, gain, 0.0)
            text, bad = self.catalyst_text(sym, now)
            cat = self.state.best_catalyst(sym)
            last_t = datetime.fromtimestamp(tr["ts"], NY)
            lines = [f"Overnight (Nasdaq / NYSE Arca 23/5) · {u.get('exchange', '')} · {u.get('name', '')}",
                     f"Price {fp(px)} ({pct(gain)} vs the {fp(close)} close) · tonight's high {fp(hi)}",
                     f"Tonight's volume {human(tr['volume'])} shares · ${human(dv)} · last trade {last_t:%H:%M} ET",
                     "No catalyst found — momentum / possible pump, size carefully",
                     "Overnight: thin liquidity, use limit orders only",
                     clock_line(now)]
            if self.split_note.get(sym):
                lines.insert(1, "⚠️ " + self.split_note.pop(sym))
            al = Alert("OVERNIGHT", sym, f"{pct(gain)} to {fp(px)} overnight", lines,
                       links_for(sym, u.get("exchange", "")), 5 if good and max(c["w"] for c in good) >= 4 else 4, px)
            al.call = "NO BUY" if bad else "WATCH"
            al.decision = [f"{'❌ NO BUY' if bad else '👀 WATCH'}: {sym} at {fp(px)}, overnight move, not proven{tag}",
                           f"Catalyst: {text} · Up-trend left: unknown (no overnight history yet)",
                           f"Enter: not overnight · the premarket scan re-checks it from {uk_open} UK (04:00 ET)"]
            alerts.append(al)
        return alerts

    def cycle(self) -> list[Alert]:
        now = self.clock()
        session = self.cfg.forced_session or session_at(now)
        ext = session != "regular"
        alerts: list[Alert] = []
        self.runner = {}
        self.split_note = {}
        self.movers: dict[str, tuple[float, float]] = {}
        self.state.prune(now, self.cfg.exit_watch_days)

        # 1) catalysts first — they explain moves and can arrive before the move
        new_cats: list[Catalyst] = []
        for c in self.collect_catalysts():
            if self.state.seen(c.key):
                continue
            self.state.mark_seen(c.key, now)
            self.state.add_catalyst(c)
            fresh = now - c.ts <= self.cfg.catalyst_max_age_min * 60
            ongoing_halt = c.source == "Halt" and "no resumption" in c.detail and \
                datetime.fromtimestamp(c.ts, NY).date() == datetime.fromtimestamp(now, NY).date()
            if fresh or ongoing_halt:
                new_cats.append(c)

        if session == "overnight":
            # 23/5: Yahoo has no overnight bars, so read Nasdaq's quotes instead
            return self.dispatch(self.night_scan(now), new_cats, session, now)

        # 2) cheap scan of every sub-$1 stock
        syms = sorted(self.universe)
        quick = self.quick_scan(syms)
        stale_limit = 30 * 60
        self.last_quick = {}
        for sym, s in quick.items():
            if not self.cfg.forced_session and now - s.ts[-1] > stale_limit:
                continue
            m = quick_metrics(s, self.universe.get(sym, {}).get("prev"))
            if m:
                self.last_quick[sym] = m

        # 3) pick movers for a deep 1-minute look
        min15 = self.cfg.min_15m_extended if ext else self.cfg.min_15m_regular
        hot = {sym for sym, (_, day, g15) in self.last_quick.items()
               if day >= self.cfg.min_day_gain * 0.66 or g15 >= min15 * 0.75 or day <= self.cfg.crash_day}
        hot |= {s for s, lst in self.state.d["catalysts"].items() if any(now - c["ts"] < 7200 for c in lst)}
        hot |= self.state.recently_alerted(now) & set(self.universe)
        open_trades = self.state.d.setdefault("trades", {})
        hot |= {s for s, tr in open_trades.items() if tr.get("open")}
        waiting = self.state.d.setdefault("entrywatch", {})
        hot |= set(waiting)
        def heat(s):
            q = self.last_quick.get(s, (0, 0, 0))
            base = max(abs(q[1]), abs(q[2]) * 3)
            mc = self.universe.get(s, {}).get("mcap") or 1e9
            bull = any(c["kind"] == "bullish" and c["w"] >= 3 for c in self.state.d["catalysts"].get(s, []))
            return base * (1.5 if mc < 25e6 else 1.2 if mc < 50e6 else 1.0) * (1.3 if bull else 1.0)
        ranked = sorted(hot, key=lambda s: (not (open_trades.get(s, {}).get("open") or s in waiting), -heat(s)))
        deep = ranked[: self.cfg.max_deep_scans]
        charts = fetch_charts(self.http, deep)
        vol_known = self.fill_extended_volume(charts, session, now) if ext else set(charts)

        for sym in deep:
            s = charts.get(sym)
            if not s or (not self.cfg.forced_session and now - s.ts[-1] > stale_limit):
                continue
            u = self.universe.get(sym, {})
            a = analyze(s, u.get("prev"))
            if not a:
                continue
            if abs(a.day_gain) >= 0.15:
                # a big move: rule out a reverse (or forward) split before believing it
                fix = split_adjusted_prev(a.prev_close, a.last, self.daily_stats(sym, now).get("splits") or [],
                                          datetime.fromtimestamp(now, NY).date().isoformat(),
                                          u.get("prev"), u.get("last"))
                if fix:
                    log.info("%s: %s (prev %s → %s)", sym, fix[1], fp(a.prev_close), fp(fix[0]))
                    s.prev_close = fix[0]
                    self.split_note[sym] = fix[1]
                    a = analyze(s, u.get("prev"))
                    if not a:
                        continue
            self.last_quick[sym] = (a.last, a.day_gain, a.g15)
            self.analysis[sym] = a
            if a.day_gain >= self.cfg.min_day_gain and self.cfg.in_range(a.prev_close) and (
                    a.dv15 >= (self.cfg.min_dv_extended if ext else self.cfg.min_dv_regular) or sym not in vol_known):
                self.movers[sym] = (a.last, a.day_gain)
            self.breakout[sym] = early_breakout(s, a)
            mindv = self.cfg.min_dv_extended if ext else self.cfg.min_dv_regular
            if sym not in vol_known:
                mindv = 0.0  # extended-hours volume feed down: judge on price rather than go blind
            self.runner[sym] = (0.0, [])
            if a.day_gain >= 0.15:
                daily = self.daily_stats(sym, now)
                self.runner[sym] = runner_score(a, u, daily, self.state.d["catalysts"].get(sym, []), session, now)
                ra = None if self.cfg.upside_only else self.runner_alert(sym, s, a, session, now, mindv)
                if ra:
                    alerts.append(ra)
            if self.cfg.trade_signals:
                # upside-only: manage the plans already sent (stop / take profit / sell), no separate BUY alerts
                ta = self.trade_signal(sym, s, a, session, now, mindv, open_new=not self.cfg.upside_only)
                if ta:
                    alerts.append(ta)
                ea = self.entry_alert(sym, s, a, session, now, mindv) if sym in waiting and not ta else None
                if ea:
                    alerts.append(ea)
                    continue
            above_vwap = a.vwap is None or a.last >= a.vwap
            parabolic = (self.cfg.in_range(a.prev_close) and a.day_gain >= self.cfg.min_day_gain
                         and a.g15 >= min15 and a.dv15 >= mindv and a.score >= self.cfg.parabolic_score
                         and above_vwap)
            big = a.day_gain >= self.cfg.min_day_gain or a.day_gain <= self.cfg.crash_day
            z = self.zscore(sym, a, now) if big else None
            # upside black swan (Taleb: an outlier beyond the stock's regular range): >= BLACK_SWAN_SIGMA vs
            # 60-day volatility AND bigger than any daily gain of the prior ~6 months, out of a rising
            # 20-day trend (not a bounce in a collapse), holding above VWAP near the high
            up_swan = (self.cfg.upside_only and z is not None and z >= self.cfg.sigma
                       and self.cfg.in_range(a.prev_close) and a.day_gain >= self.cfg.min_day_gain
                       and a.dv15 >= mindv and above_vwap and self.swan_context(sym, a, now)[0])
            # parabolic, early: first time at +20% while at the day's high (no 15-minute spike needed)
            early = (self.cfg.upside_only and not parabolic and self.cfg.in_range(a.prev_close)
                     and a.day_gain >= self.cfg.early_gain and a.dv15 >= mindv and above_vwap
                     and (not a.hod or a.last >= a.hod * 0.97))
            parabolic = parabolic or early
            # a double-day candidate climbing steadily (no 15-minute spike) still counts as parabolic
            if (self.cfg.upside_only and not parabolic and a.day_gain >= 0.20 and above_vwap
                    and a.dv15 >= mindv and self.cfg.in_range(a.prev_close)
                    and self.runner.get(sym, (0.0, []))[0] >= self.cfg.runner_score):
                parabolic = True
            crash = (not self.cfg.upside_only and a.day_gain <= self.cfg.crash_day and a.g15 <= -0.10
                     and a.dv15 >= mindv / 2)
            if not (parabolic or up_swan or crash):
                continue
            if (parabolic or up_swan) and self.cfg.upside_only and a.hod and a.last < a.hod * (1 - self.cfg.near_high):
                log.info("%s skipped: fading, %s below the day's high %s", sym, pct(a.last / a.hod - 1), fp(a.hod))
                continue
            if parabolic or up_swan:
                kind = "BLACKSWAN" if up_swan else "PARABOLIC"
                grade = self.upside_grade(sym, a, ext, sym in vol_known) if self.cfg.upside_only else None
                if self.cfg.upside_only and not grade:
                    log.info("%s %s skipped: neither a double-day candidate nor a liquid day-trade mover", sym, kind)
                    continue
                if self.state.should_alert(kind, sym, a.last, now, self.cfg.cooldown_min, self.cfg.realert_gain):
                    alerts.append(self.parabolic_alert(sym, a, z, session, now, kind=kind, grade=grade, s=s,
                                                       early=early and not up_swan))
            elif crash:
                trend = prior_trend(self.daily_stats(sym, now).get("closes"))
                falling = trend is not None and trend <= -self.cfg.swan_prior_drop
                kind = "BLACKSWAN" if z is not None and z <= -self.cfg.sigma and not falling else "CRASH"
                if self.state.should_alert(kind, sym, a.last, now, self.cfg.cooldown_min, self.cfg.realert_gain):
                    alerts.append(self.crash_alert(kind, sym, a, z, session, now, trend if falling else None))

        # 3b) exit watch: stocks flagged PARABOLIC / BLACK SWAN in the last few days
        if self.cfg.exit_alerts:
            alerts += self.exit_watch(charts, session, now)

        return self.dispatch(alerts, new_cats, session, now)

    def dispatch(self, alerts: list[Alert], new_cats: list[Catalyst], session: str, now: float) -> list[Alert]:
        """Steps 4-6, shared by the day and overnight scans: catalyst exits, decision lines, rank, send."""
        open_trades = self.state.d.setdefault("trades", {})
        # 4) catalyst alerts (built now so they carry the live price). A plain catalyst for a
        #    stock that is already going parabolic this cycle is folded into that alert.
        running = {a.symbol for a in alerts if a.kind == "PARABOLIC"}
        for c in new_cats:
            tr = self.state.d.get("trades", {}).get(c.symbol)
            if tr and tr.get("open") and (c.kind == "blackswan" or (c.kind == "bearish" and c.weight >= 3)):
                tr["open"] = False
                q = self.last_quick.get(c.symbol)
                px = q[0] if q else None
                alerts.append(self.exit_alert("SELL", c.symbol, tr, px, f"Bad news after your buy: {c.title}",
                                              session, now))
            a = None if self.cfg.upside_only else self.catalyst_alert(c, now)
            if a and not (a.kind == "CATALYST" and c.symbol in running):
                alerts.append(a)

        # 5) a plain RUNNER heads-up is redundant when the same stock already has a parabolic alert this
        #    cycle — unless it carries a buy plan that is now being tracked (keep the stop in front of you)
        para = {a.symbol for a in alerts if a.kind == "PARABOLIC"}
        planned = {s for s, tr in open_trades.items() if tr.get("open") and tr.get("setup") == "Runner"
                   and tr.get("ts") == now}
        alerts = [a for a in alerts if not (a.kind == "RUNNER" and a.symbol in para and a.symbol not in planned)]

        # 5b) the three quick-decision lines at the top of each alert
        upside = [a for a in alerts if a.symbol and a.kind in ("PARABOLIC", "BLACKSWAN", "OVERNIGHT", "RUNNER",
                                                                "ENTRY", "BUY")]
        for a in upside:
            try:
                self.explain(a.symbol, now)     # first, so the decision below sees the stock's own news
            except Exception:                   # explaining must never stop an alert
                log.exception("%s: could not look up news / filings", a.symbol)
        for a in alerts:
            self.decide(a, session, now)
        for a in upside:
            if a.symbol in self.state.d.get("explain", {}):
                self.attach_explain(a, now)

        # 5c) the separate list: movers whose catalyst is real and confirmed (not a pump)
        alerts += self.confirmed_news(session, now)

        # 6) rank, enrich with bid/ask, send
        alerts.sort(key=lambda x: (-x.priority, -self.runner.get(x.symbol, (0.0, []))[0]))
        out, overflow = [], []
        for a in alerts:
            (out if len(out) < self.cfg.max_alerts_per_cycle else overflow).append(a)
        for a in out + overflow:
            if a.symbol in self.split_note:
                a.lines.insert(1, "⚠️ " + self.split_note[a.symbol])
        for a in out + overflow:
            self.score_record(a, now)
        for a in out:
            if a.symbol and a.kind in ("PARABOLIC", "CRASH", "BLACKSWAN", "HALT", "CATALYST", "EXIT", "OVERNIGHT"):
                ba = fetch_bid_ask(self.http, a.symbol)
                if ba:
                    bid, ask = ba
                    spread = (ask - bid) / ((ask + bid) / 2)
                    a.lines.insert(2, f"Bid/ask {fp(bid)} / {fp(ask)} · spread {spread * 100:.1f}%"
                                      + (" ⚠️ wide" if spread > 0.05 else ""))
            self.notifier.send(a)
            if a.kind in ("PARABOLIC", "CRASH", "BLACKSWAN", "OVERNIGHT"):
                self.state.record_alert(a.kind, a.symbol, a.price, now)
            self.add_to_watch(a, now)
        if any(a.kind == "CONFIRMED" for a in alerts):
            self.notifier.send(self.news_list(now))
        if self.cfg.scorecard:
            for day in self.scorecard_due(session, now):
                try:
                    self.notifier.send(self.build_scorecard(day, now))
                except Exception:  # a scorecard must never break the scan
                    log.exception("Scorecard %s failed", day)
                self.state.d["scorecard"][day]["sent"] = True
        if overflow:
            self.notifier.send(Alert("INFO", "", f"{len(overflow)} more signals this cycle",
                                     [", ".join(f"{EMOJI[a.kind]} {a.symbol}" for a in overflow)], [], 2))
            for a in overflow:
                if a.kind in ("PARABOLIC", "CRASH", "BLACKSWAN", "OVERNIGHT"):
                    self.state.record_alert(a.kind, a.symbol, a.price, now)
                self.add_to_watch(a, now)
        return out + overflow

    # ---- quick decision ----
    def catalyst_text(self, sym: str, now: float) -> tuple[str, bool]:
        """(short catalyst text, is there serious bad news in the last 24 h)."""
        cats = [c for c in self.state.d["catalysts"].get(sym) or [] if now - c["ts"] < 24 * 3600]
        bad = [c for c in cats if c["kind"] == "blackswan" or (c["kind"] == "bearish" and c["w"] >= 3)]
        good = [c for c in cats if c["kind"] == "bullish"]
        pick = max(bad or good or cats, key=lambda c: (c["w"], c["ts"]), default=None)
        if not pick:
            return "none found", False
        title = pick["title"] if len(pick["title"]) <= 90 else pick["title"][:89].rstrip() + "…"
        if bad:
            return f"BAD NEWS: {title} ({age_str(now - pick['ts'])})", True
        return (title if good else f"none clear (latest news: {title})") + f" ({age_str(now - pick['ts'])})", False

    def decide(self, al: Alert, session: str, now: float) -> None:
        """Fill the three lines a reader acts on: (1) BUY / WATCH / NO BUY / EXIT, (2) catalyst + up-trend
        left, (3) when to enter or exit. A 59-day study (Dec 2026, costs included) found no rule that makes
        money, so a calm rise or an under-$1 early breakout is only WATCH; BUY needs a proven paper record."""
        sym = al.symbol
        tag = f" [{self.cfg.name}]" if self.cfg.name else ""
        tr = self.state.d.get("trades", {}).get(sym) or {}
        if al.kind in ("STOP", "SELL", "TRIM", "EXIT"):
            text, _ = self.catalyst_text(sym, now)
            al.call = "EXIT"
            own = " (if you own it)" if tr.get("nobuy") else ""
            px = fp(al.price) if al.price else "market price"
            if al.kind == "TRIM":
                a = self.analysis.get(sym)
                got = expected_stats(a.day_gain, a.prev_close, session) if a else None
                left = f"about {pct(got[1]['med'])}" if got else "unknown"
                part = "MOST" if tr.get("t2_hit") else "HALF"
                al.decision = [f"💰 EXIT {part}{own}: {sym} at {px}{tag}",
                               f"Catalyst: {text} · Up-trend left: {left}",
                               f"Exit: sell {part.lower()} now · sell the rest if it falls to {fp(tr.get('stop'))}"]
            else:
                al.decision = [f"🚪 EXIT ALL{own}: {sym} at {px}{tag}",
                               f"Catalyst: {text} · Up-trend left: none expected, the plan is over",
                               "Exit: sell all now · enter again only on a new ENTER? or BUY"]
            return
        if al.kind not in ("PARABOLIC", "BLACKSWAN", "BUY", "RUNNER", "ENTRY"):
            return
        a = self.analysis.get(sym)
        if not a or (al.kind == "BLACKSWAN" and a.day_gain <= 0):
            return
        text, bad = self.catalyst_text(sym, now)
        got = expected_stats(max(a.day_gain, 0.20), a.prev_close, session)   # +15–20% uses the +20% group
        st = got[1] if got else None
        line2 = f"Catalyst: {text} · Up-trend left: " + (
            f"about {pct(st['med'])} (best 1 in 4: {pct(st['p75'])} or more)" if st else "unknown")
        fresh = tr.get("ts") == now
        wide = any("too wide" in x for x in al.lines)
        calm = (session == "regular" and 0.20 <= a.day_gain < 0.40 and a.g15 < 0.04
                and bool(a.vwap) and 0 <= a.last / a.vwap - 1 < 0.08)
        brk = session == "regular" and a.prev_close < 1 and self.breakout.get(sym, False)
        al.groups = ((["calm rise"] if calm else []) + (["early breakout"] if brk else [])
                     + [f"news: {self.news_type(sym, now)}"])
        if al.kind == "ENTRY":
            al.groups = [ENTRY_GROUP]      # practice-traded on its own, never mixed with other groups
            earned = self.proven(ENTRY_GROUP)
            al.call, al.priority = ("BUY", 5) if earned else ("WATCH", 4)
            tr["call"], tr["nobuy"] = al.call, not earned
            al.decision = [(f"✅ BUY: {sym} at {fp(al.price)}, {ENTRY_GROUP}{tag}" if earned
                            else f"👀 ENTER? {sym} at {fp(al.price)}, {ENTRY_GROUP}, not proven{tag}"), line2,
                           f"Enter: {'now' if earned else 'your choice'}, pay no more than {fp(al.price * 1.01)}"
                           f" · Exit: stop {fp(tr['stop'])}, sell half at {fp(tr['t1'])}, most of the rest at {fp(tr['t2'])}"]
            return
        if tr.get("open") and not fresh and not tr.get("nobuy"):
            al.call = "HOLD"
            al.decision = [f"⏸ NO BUY (hold if you own it): {sym} at {fp(a.last)}{tag}", line2,
                           f"Exit: sell if it falls to {fp(tr['stop'])}"
                           + ("" if tr.get("t2_hit") else f" · sell most at {fp(tr['t2'])}" if tr.get("t1_hit")
                              else f" · sell half at {fp(tr['t1'])}")]
            return
        planned = fresh and tr.get("open")
        proven = next((g for g in al.groups if self.proven(g)), None)
        why = when = ""
        if bad:
            call, why, when = "NO BUY", "bad news", "Enter: don't, while this news stands"
        elif wide:
            call, why, when = "NO BUY", "gap between buy and sell price too wide", "Enter: not yet, wait for ENTER? or WATCH"
        elif not planned:
            call, why, when = "NO BUY", "no safe stop yet", "Enter: not yet, wait for ENTER? or WATCH"
        elif proven:
            call = "BUY"
        elif calm or brk:
            call = "WATCH"
        else:
            call = "NO BUY"
            why = "rising too fast" if a.g15 >= 0.04 or (a.vwap and a.last >= a.vwap * 1.08) else "not a calm rise"
            when = "Enter: not yet, wait for ENTER? or WATCH"
        rank = {"NO BUY": 0, "WATCH": 1, "BUY": 2}
        al.call = call
        if planned:
            tr["call"], tr["nobuy"] = call, call != "BUY"
            old = tr.pop("prev", None)
            # anyone who bought earlier keeps the exits they first saw, unless this is a better call
            if old and rank[call] <= rank.get(old.get("call"), 0):
                self.state.d["trades"][sym] = tr = old
        al.priority = {"BUY": 5, "WATCH": 4, "NO BUY": min(al.priority, 3)}[call]
        if call != "BUY":
            al.lines = [x.replace("Buy zone ~", "If you buy: entry ~") for x in al.lines]
        exits = (f" · Exit: stop {fp(tr['stop'])}, sell half at {fp(tr['t1'])}, most of the rest at {fp(tr['t2'])}"
                 if tr.get("stop") and not tr.get("t1_hit") else "")
        if call == "NO BUY":
            waiting = self.state.d.setdefault("entrywatch", {})
            if bad:
                waiting.pop(sym, None)
            elif tr.get("open") and tr.get("call") == "WATCH":
                when = (f"If you entered earlier: stop {fp(tr['stop'])}"
                        + (f", sell half at {fp(tr['t1'])}" if not tr.get("t1_hit") else "") + " · don't enter now")
            elif self.cfg.entry_alerts and self.cfg.upside_only and self.cfg.trade_signals:
                level, floor = entry_levels(a, self.cfg)
                waiting[sym] = {"d": datetime.fromtimestamp(now, NY).date().isoformat(), "t": now,
                                "level": level, "floor": floor}
                when = (f"Enter: not yet. Wait for a dip, then a rise back above {fp(level)}; skip if below {fp(floor)}."
                        " I'll send ENTER? if it happens")
            al.decision = [f"❌ NO BUY: {sym} at {fp(a.last)}, {why}{tag}", line2, when]
        elif call == "WATCH":
            al.decision = [f"👀 WATCH: {sym} at {fp(a.last)}, {'calm rise' if calm else 'early breakout'}, not proven{tag}",
                           line2, f"Enter: your choice, pay no more than {fp(a.last * 1.01)}" + exits]
        else:
            al.decision = [f"✅ BUY: {sym} at {fp(a.last)}, {proven}{tag}", line2,
                           f"Enter: now, pay no more than {fp(a.last * 1.01)}" + exits]

    def news_type(self, sym: str, now: float) -> str:
        cats = [c for c in self.state.d["catalysts"].get(sym) or []
                if c["kind"] == "bullish" and now - c["ts"] < 24 * 3600]
        if not cats:
            return "none"
        lbl = classify_headline(max(cats, key=lambda c: (c["w"], c["ts"]))["title"])
        return lbl[2] if lbl[0] == "bullish" else "other good news"

    def proven(self, group: str) -> bool:
        """Has this group clearly made money on paper after costs? Many groups are checked at once, so the
        bar is high: enough trades and an average at least 2.5 standard errors above zero."""
        p = (self.state.d.get("paper") or {}).get(group)
        if not p or p["n"] < max(2, self.cfg.paper_min):
            return False
        mean = p["sum"] / p["n"]
        var = max(0.0, p["sq"] / p["n"] - mean ** 2) * p["n"] / (p["n"] - 1)
        return mean > 0 and mean >= 2.5 * math.sqrt(var / p["n"])

    def paper_add(self, book: dict, rec: dict, after: list) -> None:
        """Paper-trade one alert, counting each stock once a day per group."""
        ret = paper_result(rec.get("plan") or {}, after)
        if ret is None:
            return
        cost = (0.03 if (rec["price"] or 0) < 1 else 0.015) + (0 if session_at(rec["t"]) == "regular" else 0.01)
        done = book.setdefault("papered", [])
        for g in rec.get("groups") or []:
            if f"{rec['sym']}|{g}" in done:
                continue
            done.append(f"{rec['sym']}|{g}")
            p = self.state.d.setdefault("paper", {}).setdefault(g, {"n": 0, "sum": 0.0, "sq": 0.0})
            p["n"] += 1
            p["sum"] += ret - cost
            p["sq"] += (ret - cost) ** 2

    # ---- scorecard ----
    def score_record(self, a: Alert, now: float) -> None:
        """Remember each PARABOLIC / BLACK SWAN alert (with its plan) and every STOP / TAKE PROFIT / SELL
        that followed, so the end-of-day scorecard can show what really happened."""
        if not (self.cfg.scorecard and a.symbol):
            return
        day = datetime.fromtimestamp(now, NY).date().isoformat()
        book = self.state.d.setdefault("scorecard", {}).setdefault(day, {"sent": False, "alerts": []})
        if a.kind in ("PARABOLIC", "BLACKSWAN", "ENTRY"):
            tr = self.state.d.get("trades", {}).get(a.symbol) or {}
            grade = next((ln.split(":", 1)[0].split(" ", 1)[-1] for ln in a.lines
                          if ln.startswith(("🔥 Double-day candidate", "⚡ Day trade"))), "")
            q = self.last_quick.get(a.symbol)
            prev = q[0] / (1 + q[1]) if q and q[1] > -1 else self.universe.get(a.symbol, {}).get("prev")
            book["alerts"].append({"sym": a.symbol, "kind": a.kind, "t": now, "price": a.price, "grade": grade,
                                   "prev": prev,
                                   "plan": {k: tr[k] for k in ("entry", "stop", "t1", "t2") if k in tr}
                                   if tr.get("open") or tr.get("ts") == now else {},
                                   "call": a.call, "groups": a.groups if a.call in ("BUY", "WATCH", "NO BUY") else [],
                                   "exits": []})
        elif a.kind in ("STOP", "TRIM", "SELL"):
            for rec in reversed(book["alerts"]):
                if rec["sym"] == a.symbol:
                    rec["exits"].append({"t": now, "kind": a.kind, "price": a.price, "why": a.lines[0] if a.lines else ""})
                    break

    def scorecard_due(self, session: str | None, now: float) -> list[str]:
        """Days whose scorecard should go out now: today once after-hours is nearly over (19:40 ET),
        or any earlier day that was missed."""
        t = datetime.fromtimestamp(now, NY)
        today = t.date().isoformat()
        due = []
        for day, book in sorted(self.state.d.get("scorecard", {}).items()):
            if book.get("sent") or not book.get("alerts"):
                continue
            if day < today or (session == "afterhours" and t.time() >= dtime(19, 40)):
                due.append(day)
        return due

    def build_scorecard(self, day: str, now: float) -> Alert:
        book = self.state.d["scorecard"][day]
        lines, n, t1n, stopn, big, best = [], 0, 0, 0, 0, []
        calls: dict[str, list[int]] = {}
        for rec in book["alerts"]:
            n += 1
            sym, price = rec["sym"], rec["price"] or 0
            bars = fetch_day_bars(self.http, sym, day)
            after = [(ts, h, lo, c) for ts, h, lo, c in bars if ts >= rec["t"] - 60]
            when = datetime.fromtimestamp(rec["t"], NY).strftime("%H:%M ET")
            head = f"{EMOJI.get(rec['kind'], '')} {sym} {when} @ {fp(price)}" + (f" ({rec['grade']})" if rec["grade"] else "")
            if rec.get("call"):
                head += f" [{rec['call']}]"
            if not after or price <= 0:
                lines.append(head + " → no price data")
                continue
            hi = max(h for _, h, _, _ in after)
            close = after[-1][3]
            best.append(hi / price - 1)
            outcome = plan_outcome(rec.get("plan") or {}, after)
            self.paper_add(book, rec, [b for b in after if b[0] >= rec["t"]])   # first minute after the alert
            if rec.get("call") in ("BUY", "WATCH", "NO BUY"):
                c3 = calls.setdefault(rec["call"], [0, 0, 0])
                c3[0] += 1
                c3[1] += outcome.startswith("Target")
                c3[2] += outcome.startswith("Stopped")
            if outcome.startswith("Target"):
                t1n += 1
            elif outcome.startswith("Stopped"):
                stopn += 1
            day_hi = max(h for _, h, _, _ in bars)
            prev = rec.get("prev") or None
            if prev and day_hi >= 2 * prev:
                big += 1
            lines.append(f"{head} → best {fp(hi)} ({pct(hi / price - 1)}), close {fp(close)} ({pct(close / price - 1)}) · {outcome}")
            for ex in rec["exits"]:
                lines.append(f"   {EMOJI.get(ex['kind'], '')} {LABEL.get(ex['kind'], ex['kind'])} "
                             f"{datetime.fromtimestamp(ex['t'], NY):%H:%M} @ {fp(ex['price'])} — {ex['why']}")
            if rec.get("plan") and not rec["exits"]:
                lines.append("   no exit alert was sent")
        summary = (f"{n} alerts · reached Target 1: {t1n} · stopped out: {stopn} · ran 100%+ on the day: {big}"
                   + (f" · avg best move {pct(sum(best) / len(best))}" if best else ""))
        verdicts = [f"{k} calls: {c3[0]} · reached Target 1: {c3[1]} · stopped out: {c3[2]}"
                    for k, c3 in sorted(calls.items())]
        paper = self.state.d.get("paper") or {}
        verdicts += [f"Paper trades so far, {g}: {p['n']}, average {pct(p['sum'] / p['n'])} after costs"
                     + (" (earned BUY)" if self.proven(g) else "")
                     for g, p in sorted(paper.items(), key=lambda kv: (kv[0] != ENTRY_GROUP, -kv[1]["n"]))[:6]]
        return Alert("INFO", "", f"scorecard {day}", [summary] + verdicts + lines + [clock_line(now)], [], 3)

    # ---- exit watch ----
    def add_to_watch(self, a: Alert, now: float) -> None:
        if not (self.cfg.exit_alerts and a.symbol and a.kind in self.cfg.exit_watch_kinds):
            return
        q = self.last_quick.get(a.symbol)
        price = a.price or (q[0] if q else None) or self.universe.get(a.symbol, {}).get("last")
        self.state.watch(a.kind, a.symbol, price, now)

    def exit_watch(self, charts: dict, session: str, now: float) -> list[Alert]:
        """Send one 🚪 EXIT alert per watched stock once its downtrend is confirmed and no
        recovery is in sight. Re-arms if the stock later recovers above VWAP."""
        watch = self.state.d.setdefault("watch", {})
        trades = self.state.d.get("trades", {})
        syms = [s for s in watch if s in self.universe and not trades.get(s, {}).get("open")]
        if not syms:
            return []
        # live (not yet exited) first, then least recently checked
        syms.sort(key=lambda s: (bool(watch[s].get("exited")), watch[s].get("checked", 0)))
        extra = [s for s in syms if s not in charts][: self.cfg.max_exit_checks]
        got = dict(charts)
        if extra:
            got.update(fetch_charts(self.http, extra))
        out = []
        for sym in syms:
            s = got.get(sym)
            if not s or (not self.cfg.forced_session and now - s.ts[-1] > 30 * 60):
                continue
            u = self.universe.get(sym, {})
            a = analyze(s, u.get("prev"))
            if not a:
                continue
            w = watch[sym]
            w["checked"] = now
            daily = self.daily_stats(sym, now)
            ok, bear, rec = assess_exit(s, a, w, self.cfg, now, daily.get("closes"),
                                        self.state.d["catalysts"].get(sym, []))
            if w.get("exited"):
                if a.vwap and a.last > a.vwap and rec and now - w["exited"] >= self.cfg.cooldown_min * 60:
                    w["exited"] = None      # recovered: watch for the next breakdown
                continue
            if ok and now - w["t"] >= self.cfg.exit_min_age_min * 60:
                w["exited"] = now
                out.append(self.exit_watch_alert(sym, w, a, bear, session, now))
        return out

    def exit_watch_alert(self, sym: str, w: dict, a: Analysis, bear: list, session: str, now: float) -> Alert:
        u = self.universe.get(sym, {})
        move = a.last / w["price"] - 1 if w.get("price") else None
        lines = [f"{SESSION_LABEL.get(session, session)} · {u.get('exchange', '')} · {u.get('name', '')}",
                 "Downtrend confirmed and no sign of a recovery: consider selling / exiting if you hold it",
                 f"Flagged {EMOJI.get(w['kind'], '')} {LABEL.get(w['kind'], w['kind'])} {age_str(now - w['t'])} "
                 f"at {fp(w['price'])} → now {fp(a.last)} ({pct(move)}) · high since {fp(w.get('high'))}",
                 f"Today {pct(a.day_gain)} · VWAP {fp(a.vwap)}",
                 "Why: " + "; ".join(bear),
                 "Recovery check: no higher low, no VWAP reclaim, selling not drying up, no fresh good news"]
        if session != "regular":
            lines.append("Extended hours: thin liquidity, use limit orders")
        lines.append(clock_line(now))
        return Alert("EXIT", sym, f"{pct(move)} since alert, now {fp(a.last)}", lines,
                     links_for(sym, u.get("exchange", "")), 5, a.last)

    def trade_signal(self, sym: str, s: Series, a: Analysis, session: str, now: float, mindv: float,
                     open_new: bool = True) -> Alert | None:
        trades = self.state.d.setdefault("trades", {})
        tr = trades.get(sym)
        if tr and tr.get("open"):
            res = check_exit(tr, s, a, self.cfg, now)
            if not res:
                return None
            kind, reason, closes = res
            if closes:
                tr["open"] = False
            return self.exit_alert(kind, sym, tr, a.last, reason, session, now)
        if not open_new:
            return None
        if tr and now - tr.get("closed_ts", tr["ts"]) < self.cfg.cooldown_min * 60:
            return None  # one fresh setup per stock per cooldown window
        if a.dv15 < mindv:
            return None
        setup = find_buy_setup(s, a, self.cfg)
        if not setup:
            return None
        ba = fetch_bid_ask(self.http, sym)
        spread = None
        if ba:
            bid, ask = ba
            spread = (ask - bid) / ((ask + bid) / 2)
            if spread > self.cfg.max_spread:
                log.info("Skipping %s buy setup: spread %.1f%% too wide", sym, spread * 100)
                return None
        today = datetime.fromtimestamp(now, NY).date().isoformat()
        trades[sym] = {"d": today, "ts": now, "open": True, "setup": setup.name, "entry": setup.entry,
                       "stop": setup.stop, "t1": setup.t1, "t2": setup.t2, "high": setup.entry}
        u = self.universe.get(sym, {})
        cat = self.state.best_catalyst(sym)
        gain = lambda x: (x / setup.entry - 1)
        lines = [f"{SESSION_LABEL.get(session, session)} · {u.get('exchange', '')} · {u.get('name', '')}",
                 f"Buy zone ~{fp(setup.entry)} · Stop {fp(setup.stop)} ({pct(-setup.risk_pct)})",
                 f"Target 1 {fp(setup.t1)} ({pct(gain(setup.t1))}) · Target 2 {fp(setup.t2)} ({pct(gain(setup.t2))})"]
        if self.cfg.risk_amount > 0:
            shares = int(self.cfg.risk_amount / (setup.entry - setup.stop))
            lines.append(f"Size to risk ${self.cfg.risk_amount:,.0f}: ~{shares:,} shares (~${shares * setup.entry:,.0f})")
        rl = self.runner_line(sym)
        if rl:
            lines.insert(1, rl)
            lines.append("High runner potential: consider holding part with the trailing stop instead of selling all at target 2")
        lines.append(setup.note)
        lines.append(f"Day {pct(a.day_gain)} · VWAP {fp(a.vwap)} · 15m $ volume {human(a.dv15)}"
                     + (f" · spread {spread * 100:.1f}%" if spread is not None else " · spread unknown"))
        lines.append(f"Catalyst: {cat['title']} ({cat['src']})" if cat else "No catalyst found — momentum only, higher risk")
        if session != "regular":
            lines.append("Extended hours: use limit orders only")
        lines.append(f"I'll send TAKE PROFIT / SELL alerts for this · {clock_line(now)}")
        return Alert("BUY", sym, f"{setup.name} at {fp(setup.entry)}", lines, links_for(sym, u.get("exchange", "")),
                     5, setup.entry)

    def entry_alert(self, sym: str, s: Series, a: Analysis, session: str, now: float, mindv: float) -> Alert | None:
        """👀 ENTER?: a stock called NO BUY earlier today has now dipped and recovered."""
        waiting = self.state.d["entrywatch"]
        trades = self.state.d.setdefault("trades", {})
        tr = trades.get(sym) or {}
        if not self.cfg.entry_alerts or (tr.get("open") and tr.get("call") in ("WATCH", "BUY")):
            waiting.pop(sym, None)
            return None
        verdict, plan = find_entry(s, a, waiting[sym], self.cfg)
        if verdict == "failed":
            log.info("%s entry watch over: fell below %s", sym, fp(waiting.pop(sym)["floor"]))
            return None
        if not plan or a.dv15 < mindv or self.catalyst_text(sym, now)[1]:
            return None
        ba = fetch_bid_ask(self.http, sym)
        spread = (ba[1] - ba[0]) / ((ba[1] + ba[0]) / 2) if ba else None
        if spread is not None and spread > self.cfg.max_spread:
            log.info("%s entry held back: spread %.1f%% too wide", sym, spread * 100)
            return None
        waiting.pop(sym)
        trades[sym] = {"d": datetime.fromtimestamp(now, NY).date().isoformat(), "ts": now, "open": True,
                       "setup": plan.name, "entry": plan.entry, "stop": plan.stop, "t1": plan.t1, "t2": plan.t2,
                       "high": plan.entry, "nobuy": True, "call": "WATCH"}
        u = self.universe.get(sym, {})
        lines = [f"{SESSION_LABEL.get(session, session)} · {u.get('exchange', '')} · {u.get('name', '')}", plan.note,
                 f"Day {pct(a.day_gain)} · VWAP {fp(a.vwap)} · 15m $ volume {human(a.dv15)} · spread "
                 + (f"{spread * 100:.1f}%" if spread is not None else "unknown"),
                 f"Stop is {pct(-plan.risk_pct)} away"]
        if self.cfg.risk_amount > 0:
            shares = int(self.cfg.risk_amount / (plan.entry - plan.stop))
            lines.append(f"Size to risk ${self.cfg.risk_amount:,.0f}: ~{shares:,} shares (~${shares * plan.entry:,.0f})")
        if session != "regular":
            lines.append("Extended hours: use limit orders only")
        lines.append(clock_line(now))
        return Alert("ENTRY", sym, f"{plan.note.lower()}", lines, links_for(sym, u.get("exchange", "")), 4, plan.entry)

    def exit_alert(self, kind: str, sym: str, tr: dict, price: float | None, reason: str, session: str,
                   now: float) -> Alert:
        if not tr.get("open"):
            tr["closed_ts"] = now
        u = self.universe.get(sym, {})
        move = (price / tr["entry"] - 1) if price else None
        lines = [reason,
                 f"Signal: {tr['setup']} buy at {fp(tr['entry'])} {age_str(now - tr['ts'])} → now {fp(price)} ({pct(move)})",
                 f"High since buy {fp(tr.get('high'))} · " + ("signal closed" if not tr.get("open") else
                                                               f"still tracking · stop {fp(tr['stop'])}"),
                 f"{SESSION_LABEL.get(session, session)} · {clock_line(now)}"]
        return Alert(kind, sym, f"{pct(move)} at {fp(price)}", lines, links_for(sym, u.get("exchange", ""))[:1],
                     5 if kind in ("STOP", "SELL") else 4, price)

    def daily_stats(self, sym: str, now: float) -> dict:
        today = datetime.fromtimestamp(now, NY).date().isoformat()
        st = self.state.d["daily"].get(sym)
        if not st or st.get("d") != today or "maxg" not in st:
            stats = fetch_daily_stats(self.http, sym)
            st = {"d": today, **(stats or {"sigma": None, "avgvol": None, "splits": []})}
            self.state.d["daily"][sym] = st
        return st

    def runner_line(self, sym: str) -> str | None:
        sc, why = self.runner.get(sym, (0.0, []))
        if sc < self.cfg.runner_score:
            return None
        return f"🔥 100%+ runner potential {sc:.0f}/100" + (f" — {', '.join(why[:4])}" if why else "")

    def runner_alert(self, sym: str, s: Series, a: Analysis, session: str, now: float, mindv: float) -> Alert | None:
        if not self.cfg.runner_alerts:
            return None
        sc, why = self.runner.get(sym, (0.0, []))
        if (sc < self.cfg.runner_score or not (0.20 <= a.day_gain < 1.0) or a.dv15 < mindv
                or (a.vwap and a.last < a.vwap) or not self.cfg.in_range(a.prev_close)):
            return None
        if not self.state.should_alert("RUNNER", sym, a.last, now, 24 * 60, 10.0):
            return None
        self.state.record_alert("RUNNER", sym, a.last, now)
        u = self.universe.get(sym, {})
        lines = [f"{SESSION_LABEL.get(session, session)} · {u.get('exchange', '')} · {u.get('name', '')}",
                 f"Price {fp(a.last)} ({pct(a.day_gain)} today · {pct(a.g15)} in 15m) · VWAP {fp(a.vwap)}",
                 f"Runner score {sc:.0f}/100: " + (", ".join(why) if why else "momentum + volume")]
        lines += self.runner_buy_plan(sym, s, a, now)
        lines += self.expected_lines(sym, a, session)
        if session != "regular":
            lines.append("Extended hours: thin liquidity, use limit orders only")
        lines.append(clock_line(now))
        return Alert("RUNNER", sym, f"{pct(a.day_gain)} so far, could run 100%+", lines,
                     links_for(sym, u.get("exchange", "")), 5, a.last)

    def runner_buy_plan(self, sym: str, s: Series, a: Analysis, now: float, plan: Setup | None = None) -> list[str]:
        """Give a RUNNER alert its own buy zone + stop + targets and track it like any buy signal,
        so STOP / TAKE PROFIT / SELL alerts follow in every session."""
        trades = self.state.d.setdefault("trades", {})
        tr = trades.get(sym)
        if not self.cfg.trade_signals or (tr and tr.get("open")
                                             and not (tr.get("nobuy") and self.cfg.upside_only)):
            return []
        plan = plan or runner_plan(s, a, self.cfg)
        if not plan:
            return ["Watch only: not enough bars yet for a stop — wait for a BUY SETUP"]
        ba = fetch_bid_ask(self.http, sym)
        spread = (ba[1] - ba[0]) / ((ba[1] + ba[0]) / 2) if ba else None
        old = {k: v for k, v in tr.items() if k != "prev"} if tr and tr.get("open") else None
        trades[sym] = {"d": datetime.fromtimestamp(now, NY).date().isoformat(), "ts": now, "open": True,
                       "setup": plan.name, "entry": plan.entry, "stop": plan.stop, "t1": plan.t1, "t2": plan.t2,
                       "high": plan.entry}
        if old:
            trades[sym]["prev"] = old    # an earlier NO BUY plan: kept unless this one becomes a BUY
        if spread is not None and spread > self.cfg.max_spread:
            return [f"Watch only: bid/ask spread {spread * 100:.1f}% is too wide for a buy plan"]
        gain = lambda x: x / plan.entry - 1
        out = [f"Buy zone ~{fp(plan.entry)} · Stop {fp(plan.stop)} ({pct(-plan.risk_pct)}) — {plan.note.lower()}",
               f"Target 1 {fp(plan.t1)} ({pct(gain(plan.t1))}) · Target 2 {fp(plan.t2)} ({pct(gain(plan.t2))})"
               " · then trail the rest"]
        if self.cfg.risk_amount > 0:
            shares = int(self.cfg.risk_amount / (plan.entry - plan.stop))
            out.append(f"Size to risk ${self.cfg.risk_amount:,.0f}: ~{shares:,} shares (~${shares * plan.entry:,.0f})")
        out.append("Spread " + (f"{spread * 100:.1f}%" if spread is not None else "unknown")
                   + " · I'll send STOP / TAKE PROFIT / SELL alerts for this")
        return out

    def expected_lines(self, sym: str, a: Analysis, session: str) -> list[str]:
        """How much further stocks already this far up really went (real past data), checked against
        the stop / Target 1, so a late entry near the peak is flagged."""
        got = expected_stats(a.day_gain, a.prev_close, session)
        if not got:
            return []
        step, st = got
        lines = [f"📊 Expected left (up {pct(a.day_gain)} now; {st['n']} past moves from +{step * 100:.0f}%): "
                 f"typical {pct(st['med'])} more, best quarter {pct(st['p75'])}+ · {st['hit20'] * 100:.0f}% went "
                 f"another +20% · {st['below'] * 100:.0f}% closed the day below the alert price"]
        tr = self.state.d.get("trades", {}).get(sym) or {}
        entry, stop, t1 = tr.get("entry"), tr.get("stop"), tr.get("t1")
        risk = (1 - stop / entry) if tr.get("open") and entry and stop and entry > stop else None
        if tr.get("open") and t1 and a.last > 0 and t1 > a.last:
            need = t1 / a.last - 1
            p = prob_reach(st.get("dec") or [], need)
            if p is not None:
                lines.append(f"Target 1 ({pct(need)} from here) was reached by "
                             + (f"~{p * 100:.0f}%" if p > 0 else "under 10%") + " of them")
        if risk is not None and st["med"] < risk:
            lines.append(f"⚠️ Late entry: the typical move left ({pct(st['med'])}) is smaller than the stop "
                         f"({pct(-risk)}). Likely near the peak: wait for a pullback or skip")
        elif st["med"] < 0.10:
            lines.append(f"⚠️ Late entry: typically only {pct(st['med'])} left from here. Likely near the peak")
        return lines

    def swan_context(self, sym: str, a: Analysis, now: float) -> tuple[bool, str]:
        """(is it a true upside black swan, why): a record move for this stock out of a rising trend."""
        st = self.daily_stats(sym, now)
        maxg, tr20 = st.get("maxg"), st.get("tr20")
        if self.cfg.swan_record and (maxg is None or a.day_gain <= maxg):
            return False, ""
        if tr20 is None or tr20 < self.cfg.swan_min_trend:
            return False, ""
        return True, (f"Record move: {pct(a.day_gain)} beats its biggest day of the last 6 months ({pct(maxg)})"
                      if maxg is not None else "") + f" · 20-day trend {pct(tr20)}"

    def zscore(self, sym: str, a: Analysis, now: float) -> float | None:
        st = self.daily_stats(sym, now)
        if not st.get("sigma") or a.last <= 0 or a.prev_close <= 0:
            return None
        return math.log(a.last / a.prev_close) / st["sigma"]

    def upside_grade(self, sym: str, a: Analysis, ext: bool, vol_known: bool) -> tuple[str, str] | None:
        """Is this up-move worth an alert? ("Double-day candidate", why) when the 100%+ day score is high
        (not a multibagger: that is 2x+ from the buy price, usually over months),
        ("Day trade", why) when it is liquid and in play (dollar volume, relative volume, tight
        spread, holding above VWAP), else None."""
        sc, why = self.runner.get(sym, (0.0, []))
        if sc >= self.cfg.runner_score:
            return "Double-day candidate", f"100%+ day potential {sc:.0f}/100" + (f" - {', '.join(why[:4])}" if why else "")
        min_dv = self.cfg.dt_min_dv15_extended if ext else self.cfg.dt_min_dv15_regular
        if vol_known and a.dv15 < min_dv:
            return None
        if a.rel_vol is not None and a.rel_vol < self.cfg.dt_min_rel_vol:
            return None
        if a.vwap is not None and a.last < a.vwap:
            return None
        ba = fetch_bid_ask(self.http, sym)
        spread = (ba[1] - ba[0]) / ((ba[1] + ba[0]) / 2) if ba else None
        if spread is not None and spread > self.cfg.max_spread:
            return None
        bits = [f"15m $ volume {human(a.dv15)}" if vol_known else "volume feed down",
                f"{a.rel_vol:.1f}x rel vol" if a.rel_vol else None,
                f"spread {spread * 100:.1f}%" if spread is not None else None,
                "above VWAP" if a.vwap else None]
        return "Day trade", "high momentum - " + ", ".join(b for b in bits if b)

    def upside_plan_lines(self, sym: str, s: Series, a: Analysis, now: float) -> list[str]:
        """Buy zone / stop / targets for a PARABOLIC or BLACK SWAN alert (tracked for STOP / TAKE PROFIT /
        SELL alerts), or the plan already running for this stock."""
        tr = self.state.d.get("trades", {}).get(sym)
        if tr and tr.get("open") and not tr.get("nobuy"):
            return [f"Already tracking: buy ~{fp(tr['entry'])} · stop {fp(tr['stop'])} · "
                    f"targets {fp(tr['t1'])} / {fp(tr['t2'])}" + (" (target 1 hit)" if tr.get("t1_hit") else "")]
        setup = find_buy_setup(s, a, self.cfg)   # a clean pullback / VWAP entry beats buying the spike
        return self.runner_buy_plan(sym, s, a, now, setup)

    def parabolic_alert(self, sym: str, a: Analysis, z: float | None, session: str, now: float,
                        kind: str = "PARABOLIC", grade: tuple[str, str] | None = None,
                        s: Series | None = None, early: bool = False) -> Alert:
        u = self.universe.get(sym, {})
        cat = self.state.best_catalyst(sym)
        if not cat:
            c = self.symbol_news(sym, now)
            cat = self.state.best_catalyst(sym) if c else None
        lines = [f"{SESSION_LABEL.get(session, session)} · {u.get('exchange', '')} · {u.get('name', '')}",
                 f"Price {fp(a.last)}  ({pct(a.day_gain)} today · {pct(a.g15)} in 15m · {pct(a.g5)} in 5m)",
                 f"Prev close {fp(a.prev_close)} · VWAP {fp(a.vwap)} · score {a.score:.0f}/100",
                 f"15m $ volume {human(a.dv15)} · rel vol {('%.1fx' % a.rel_vol) if a.rel_vol else 'n/a'} · accel {a.accel:.1f}x"]
        if kind == "BLACKSWAN":
            why = self.swan_context(sym, a, now)[1]
            lines.append(f"🦢 {z:+.1f}σ vs its 60-day volatility" + (f" · {why.lstrip(' ·')}" if why else ""))
        elif z is not None and abs(z) >= self.cfg.sigma:
            lines.append(f"{z:+.1f}σ move vs its 60-day volatility")
        if early:
            lines.append(f"📈 Early: at {pct(a.day_gain)} and at the day's high"
                         + (" · accelerating, 5-min legs " + " → ".join(pct(x) for x in a.legs)
                            if accelerating(a) else ""))
        if grade:
            lines.insert(1, f"{'🔥' if grade[0] == 'Double-day candidate' else '⚡'} {grade[0]}: {grade[1]}")
        else:
            rl = self.runner_line(sym)
            if rl:
                lines.insert(1, rl)
        if self.cfg.upside_only and s is not None and self.cfg.trade_signals:
            if a.vwap and a.last >= a.vwap * 1.3:
                lines.append(f"Extended {pct(a.last / a.vwap - 1)} above VWAP: small size; a dip toward VWAP is a safer entry")
            lines += self.upside_plan_lines(sym, s, a, now)
            lines += self.expected_lines(sym, a, session)
            if session != "regular":
                lines.append("Extended hours: thin liquidity, use limit orders only")
        elif self.cfg.trade_signals and a.vwap and a.last >= a.vwap * 1.3:
            lines.append(f"Extended {pct(a.last / a.vwap - 1)} above VWAP — don't chase; wait for a BUY SETUP alert")
        if cat:
            lines.append(f"Catalyst: {cat['title']} ({cat['src']}, {age_str(now - cat['ts'])})")
        else:
            lines.append("No catalyst found — momentum / possible pump, size carefully")
        lines.append(clock_line(now))
        prio = 5 if (cat and cat["w"] >= 4) or (z and z >= self.cfg.sigma) else 4
        return Alert(kind, sym, f"{pct(a.day_gain)} to {fp(a.last)}", lines, links_for(sym, u.get("exchange", "")),
                     prio, a.last)

    def crash_alert(self, kind: str, sym: str, a: Analysis, z: float | None, session: str, now: float,
                    prior: float | None = None) -> Alert:
        u = self.universe.get(sym, {})
        cat = self.state.best_catalyst(sym) or (self.symbol_news(sym, now) and self.state.best_catalyst(sym))
        lines = [f"{SESSION_LABEL.get(session, session)} · {u.get('exchange', '')} · {u.get('name', '')}",
                 f"Price {fp(a.last)}  ({pct(a.day_gain)} today · {pct(a.g15)} in 15m)",
                 f"15m $ volume {human(a.dv15)}" + (f" · {z:+.1f}σ move" if z is not None else "")]
        if prior is not None:
            lines.append(f"Continuing downtrend: already {pct(prior)} over the last 10 sessions — not a black swan")
        if cat:
            lines.append(f"Likely cause: {cat['title']} ({cat['src']})")
        lines.append(clock_line(now))
        return Alert(kind, sym, f"{pct(a.day_gain)} to {fp(a.last)}", lines, links_for(sym, u.get("exchange", "")), 5, a.last)

    # ---- housekeeping ----
    def health_line(self) -> str:
        parts = []
        for src in ("nasdaq", "yahoo", "sec", "halts", "news"):
            ok, bad = self.http.health.get(src, [0, 0])
            parts.append(f"{src} {'✓' if ok and ok >= bad else ('✗' if bad else '–')}")
        return " · ".join(parts)

    def notices(self, session: str, now: float) -> None:
        today = datetime.fromtimestamp(now, NY).date().isoformat()
        nt = self.state.d.setdefault("notices", {})
        if self.cfg.heartbeat and nt.get("heartbeat") != f"{today}:{session}":
            nt["heartbeat"] = f"{today}:{session}"
            self.notifier.send(Alert("INFO", "", f"online — {SESSION_LABEL.get(session, session)}",
                                     [f"Watching {len(self.universe)} stocks {self.cfg.range_label()} on "
                                      f"{'/'.join(e.upper() for e in self.cfg.exchanges)}",
                                      f"Sources: {self.health_line()}", clock_line(now)], [], 2))
        for src, what in (("yahoo", "Price data (Yahoo) — parabolic/crash alerts are paused"),
                          ("sec", "SEC filings — set SEC_USER_AGENT to 'Your Name your@email'"),
                          ("nasdaq", "Nasdaq stock list — using the cached list if there is one")):
            ok, bad = self.http.health.get(src, [0, 0])
            if bad and not ok and nt.get(f"warn:{src}") != today:
                nt[f"warn:{src}"] = today
                self.notifier.send(Alert("WARN", "", f"{src} unreachable", [what, clock_line(now)], [], 3))


# ─────────────────────────────── main ──────────────────────────────────


def resolve_telegram_chat(cfg: Config, http: Http, state_path: Path) -> None:
    """If TELEGRAM_CHAT_ID isn't set, find it from the latest message sent to the bot
    and remember it in the state file (Telegram only keeps unread messages for 24h)."""
    if not cfg.telegram_token or cfg.telegram_chat:
        return
    saved = {}
    if state_path.exists():
        try:
            saved = json.loads(state_path.read_text())
        except (ValueError, OSError):
            saved = {}
    if saved.get("telegram_chat"):
        cfg.telegram_chat = str(saved["telegram_chat"])
        return
    data = http.get_json(f"https://api.telegram.org/bot{cfg.telegram_token}/getUpdates", source="telegram")
    if data is None:
        log.warning("Telegram rejected the bot token — check TELEGRAM_BOT_TOKEN (use the latest from @BotFather).")
        return
    for upd in reversed(data.get("result") or []):
        for key in ("message", "edited_message", "my_chat_member", "channel_post"):
            chat = (upd.get(key) or {}).get("chat") or {}
            if chat.get("id"):
                cfg.telegram_chat = str(chat["id"])
                saved["telegram_chat"] = cfg.telegram_chat
                state_path.write_text(json.dumps(saved, separators=(",", ":")))
                log.info("Found your Telegram chat ID: %s (optionally save it as the TELEGRAM_CHAT_ID secret)",
                         cfg.telegram_chat)
                return
    log.warning("No chat ID yet: open your bot in Telegram, send it any message, then run again.")



def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Sub-$1 parabolic / catalyst / black-swan scanner")
    ap.add_argument("--duration", type=int, default=560, help="seconds to keep scanning (default 560)")
    ap.add_argument("--once", action="store_true", help="run a single cycle")
    ap.add_argument("--session", choices=["overnight", "premarket", "regular", "afterhours"],
                    help="force a session (testing outside market hours)")
    ap.add_argument("--state", default="state.json")
    ap.add_argument("--test-alert", action="store_true", help="send a sample alert to every channel and exit")
    ap.add_argument("--why", metavar="TICKER", help="quick check on one stock: price, news, filings, pump signs")
    ap.add_argument("--trending", metavar="QUESTION", nargs="?", const="what's trending up?",
                    help="what is trending up now, e.g. --trending 'under $1' (default: under $1 and $1-$20)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")

    cfg = Config()
    cfg.forced_session = args.session
    http = Http()
    resolve_telegram_chat(cfg, http, Path(args.state))
    notifier = Notifier(cfg, http)

    if args.test_alert:
        now = time.time()
        tag = f" [{cfg.name}]" if cfg.name else ""
        notifier.send(Alert("PARABOLIC", "TEST", "+25% to $0.6000 (sample)", [
            "THIS IS A TEST: made-up stock and prices, do not trade", clock_line(now)],
            [("Chart", "https://www.tradingview.com/")], 3, decision=[
                f"👀 WATCH: TEST at $0.6000, calm rise, not proven{tag}",
                "Catalyst: FDA approval, sample (6m ago) · Up-trend left: about +6% (best 1 in 4: +17% or more)",
                "Enter: your choice, pay no more than $0.6060 · Exit: stop $0.5600, sell half at $0.6800, "
                "most of the rest at $0.7200"]))
        notifier.send(Alert("STOP", "TEST", "-7% at $0.5600 (sample)", [
            "THIS IS A TEST: made-up stock and prices, do not trade", clock_line(now)], [], 3, decision=[
                f"🚪 EXIT ALL (if you own it): TEST at $0.5600{tag}",
                "Catalyst: FDA approval, sample (2h ago) · Up-trend left: none expected, the plan is over",
                "Exit: sell all now · enter again only on a new ENTER? or BUY"]))
        td = trade_day(now)
        while not is_trading_day(td):
            td += timedelta(days=1)
        session = session_at(now)
        notifier.send(Alert("INFO", "", "test: market clock (UK)", [
            f"Now: {SESSION_LABEL.get(session, 'US market closed')} · {clock_line(now)}",
            *session_times_uk(td),
            "Overnight = Nasdaq / NYSE Arca 23/5 trading (from 6 Dec 2026); pause 20:00–21:00 ET",
            "UK and US clocks change on different weekends: times above follow both"], [], 2))
        print("Test alert sent to:", ", ".join(notifier.channels) or "log only (no channels configured)")
        return 0 if notifier.channels else 1

    if args.why:
        scanner = Scanner(cfg, http, State(Path(args.state)), notifier)
        al = scanner.why_report(args.why, time.time())
        print("\n".join([f"{EMOJI[al.kind]} {al.symbol} — {al.title}"] + al.decision + al.lines))
        if notifier.channels:
            notifier.send(al)
        return 0

    if args.trending:
        scanner = Scanner(cfg, http, State(Path(args.state)), notifier)
        scanner.load_universe()
        rng = ask_range(args.trending)
        for lo, hi in ([rng] if rng else [(0.0, 1.0), (1.0, 20.0)]):
            al = scanner.trending_report(lo, hi, time.time(), early=is_early_question(args.trending))
            print("\n".join([f"{EMOJI[al.kind]} {LABEL[al.kind]} — {al.title}"] + al.decision + al.lines) + "\n")
            if notifier.channels:
                notifier.send(al)
        return 0

    if args.session is None and session_at(time.time()) is None:
        nxt = next_session_start(time.time(), within=15 * 60)
        if nxt is None:
            log.info("US market closed (%s) — nothing to do.", clock_line(time.time()))
            return 0
        log.info("Trading resumes at %s — waiting", clock_line(nxt))
        time.sleep(max(5, nxt - time.time()))
    if not cfg.sec_ua:
        log.warning("SEC_USER_AGENT not set — SEC may refuse filing requests.")

    state = State(Path(args.state))
    scanner = Scanner(cfg, http, state, notifier)
    notifier.state = state
    notifier.trader = Trader(state=state.d, notify=lambda text: notifier.send(Alert("INFO", "", text, [], [], 4)),
                             session_fn=session_at, filings_fn=scanner.filings_any, risk_fn=scanner.buy_risk,
                             classify_fn=classify_filing, info_fn=scanner.trade_info)
    if not scanner.load_universe():
        log.error("No stock universe available (Nasdaq screener unreachable and no cache).")
        state.save()
        scanner.notices(args.session or session_at(time.time()) or "regular", time.time())
        state.save()
        return 2

    end = time.time() + args.duration
    last_session, loaded = None, time.time()
    while True:
        started = time.time()
        session = args.session or session_at(started)
        if session is None:
            nxt = next_session_start(started)
            if nxt is None or nxt >= end or args.once:
                log.info("Session ended.")
                break
            log.info("Trading pause — waiting until %s", clock_line(nxt))
            notifier.resend()
            state.save()
            scanner.wait(max(5, nxt - time.time()))
            continue
        try:
            notifier.resend()
            if started - loaded > 3600:          # long runs: keep the stock list and prices fresh
                loaded = started
                scanner.load_universe()
            alerts = scanner.cycle()
            notifier.apply_switch()               # 'autoclose off' pinned in Telegram pauses selling your shares
            notifier.trader.tick(session)         # fills, stops, closing time, portfolio guard
            log.info("Cycle done in %.0fs · %d alerts · %s", time.time() - started, len(alerts), scanner.health_line())
        except Exception:  # keep the loop alive; one bad response shouldn't kill the run
            log.exception("Cycle failed")
        if session != last_session:
            scanner.notices(session, time.time())
            last_session = session
        state.save()
        if args.once or time.time() + cfg.cycle_seconds > end:
            break
        scanner.wait(max(5, cfg.cycle_seconds - (time.time() - started)))
    notifier.resend()
    state.save()
    return 0


if __name__ == "__main__":
    sys.exit(main())
