"""Offline tests: simulated market data, no network needed.  Run:  python -m unittest -v"""
import math
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os  # noqa: E402
os.environ.setdefault("UPSIDE_ONLY", "off")  # most tests cover the full alert set; TestUpsideOnly turns it on
import scanner as S  # noqa: E402

NY = S.NY


def et(y, mo, d, h, mi, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=NY).timestamp()


NOW = et(2026, 11, 9, 8, 30)  # Monday premarket


def chart_json(sym, prev, bars):
    ts, o, h, l, c, v = zip(*bars)
    return {"chart": {"result": [{"meta": {"symbol": sym, "chartPreviousClose": prev},
                                  "timestamp": list(ts),
                                  "indicators": {"quote": [{"open": list(o), "high": list(h), "low": list(l),
                                                            "close": list(c), "volume": list(v)}]}}], "error": None}}


def parabolic_bars():
    """Flat around $0.42 from 04:00, then goes vertical 07:50→08:30 to ~$0.95 on huge volume."""
    bars, t = [], et(2026, 11, 9, 4, 0)
    price = 0.42
    while t <= NOW:
        mins_into_run = (t - et(2026, 11, 9, 7, 50)) / 60
        if mins_into_run < 0:
            p, vol = 0.42 + 0.002 * math.sin(t / 600), 3_000
        else:
            p, vol = 0.42 * math.exp(0.0005 * mins_into_run ** 2 + 0.002 * mins_into_run), 60_000 + 6_000 * mins_into_run
        bars.append((int(t), price, max(price, p) * 1.003, min(price, p) * 0.998, p, vol))
        price = p
        t += 60
    return bars


def flat_bars(level=0.55):
    bars, t = [], et(2026, 11, 9, 4, 0)
    while t <= NOW:
        p = level * (1 + 0.003 * math.sin(t / 300))
        bars.append((int(t), p, p * 1.002, p * 0.998, p, 2_000))
        t += 60
    return bars


def crash_bars():
    bars, t = [], et(2026, 11, 9, 4, 0)
    price = 0.80
    while t <= NOW:
        m = (t - et(2026, 11, 9, 8, 5)) / 60
        p = 0.80 if m < 0 else max(0.80 * (1 - 0.025 * m), 0.30)
        bars.append((int(t), price, max(p, price), min(p, price), p, 4_000 if m < 0 else 150_000))
        price = p
        t += 60
    return bars


UNIVERSE = {"data": {"rows": [
    {"symbol": "ROKT", "name": "Rocket Bio Inc. Common Stock", "lastsale": "$0.40", "netchange": "-0.01", "pctchange": "-2%", "volume": "1,200,000", "marketCap": "6,000,000"},
    {"symbol": "FLAT", "name": "Flatline Corp Common Stock", "lastsale": "$0.55", "netchange": "UNCH", "pctchange": "0%", "volume": "300,000"},
    {"symbol": "DOWN", "name": "Downhill Holdings Common Stock", "lastsale": "$0.80", "netchange": "0.02", "pctchange": "2%", "volume": "900,000"},
    {"symbol": "BIGC", "name": "Big Cap Co Common Stock", "lastsale": "$45.10", "netchange": "0.5", "pctchange": "1%", "volume": "9,000,000"},
    {"symbol": "ROKTW", "name": "Rocket Bio Inc. Warrants", "lastsale": "$0.02", "netchange": "0", "pctchange": "0%", "volume": "100"},
] + [{"symbol": f"Z{chr(65 + i // 26)}{chr(65 + i % 26)}", "name": f"Filler {i} Inc", "lastsale": "$0.50",
      "netchange": "0", "pctchange": "0%", "volume": "1000"} for i in range(30)]}}

SEC_ATOM = """<?xml version="1.0" encoding="ISO-8859-1" ?>
<feed xmlns="http://www.w3.org/2005/Atom">
<title>Latest Filings</title>
<entry>
<title>8-K - Rocket Bio Inc. (0001111111) (Filer)</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/Archives/edgar/data/1111111/000111111126000001-index.htm"/>
<summary type="html"> &lt;b&gt;Filed:&lt;/b&gt; 2026-11-09 &lt;b&gt;AccNo:&lt;/b&gt; 0001111111-26-000001 &lt;b&gt;Size:&lt;/b&gt; 300 KB&lt;br&gt;Item 1.01: Entry into a Material Definitive Agreement&lt;br&gt;Item 5.01: Changes in Control of Registrant</summary>
<updated>2026-11-09T08:10:00-05:00</updated>
<id>urn:tag:sec.gov,2008:accession-number=0001111111-26-000001</id>
</entry>
<entry>
<title>8-K - Downhill Holdings (0002222222) (Filer)</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/Archives/edgar/data/2222222/x-index.htm"/>
<summary type="html"> &lt;b&gt;Filed:&lt;/b&gt; 2026-11-09 &lt;br&gt;Item 1.03: Bankruptcy or Receivership</summary>
<updated>2026-11-09T08:00:00-05:00</updated>
<id>urn:tag:sec.gov,2008:accession-number=0002222222-26-000009</id>
</entry>
<entry>
<title>8-K - Big Cap Co (0003333333) (Filer)</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/x"/>
<summary type="html">Item 8.01: Other Events</summary>
<updated>2026-11-09T08:00:00-05:00</updated>
<id>urn:tag:sec.gov,2008:accession-number=0003333333-26-000001</id>
</entry>
</feed>"""

HALTS_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:ndaq="http://www.nasdaqtrader.com/"><channel><title>NASDAQTrader.com</title>
<item><title>FLAT</title>
<ndaq:HaltDate>11/09/2026</ndaq:HaltDate><ndaq:HaltTime>08:20:00</ndaq:HaltTime>
<ndaq:IssueSymbol>FLAT</ndaq:IssueSymbol><ndaq:IssueName>Flatline Corp</ndaq:IssueName>
<ndaq:Market>NASDAQ</ndaq:Market><ndaq:ReasonCode>T1</ndaq:ReasonCode>
<ndaq:PauseThresholdPrice></ndaq:PauseThresholdPrice><ndaq:ResumptionDate></ndaq:ResumptionDate>
<ndaq:ResumptionQuoteTime></ndaq:ResumptionQuoteTime><ndaq:ResumptionTradeTime></ndaq:ResumptionTradeTime>
</item>
<item><title>BIGC</title>
<ndaq:HaltDate>11/09/2026</ndaq:HaltDate><ndaq:HaltTime>08:21:00</ndaq:HaltTime>
<ndaq:IssueSymbol>BIGC</ndaq:IssueSymbol><ndaq:Market>NYSE</ndaq:Market><ndaq:ReasonCode>LUDP</ndaq:ReasonCode>
</item>
</channel></rss>"""

NEWS_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>wire</title>
<item><title>Rocket Bio Announces FDA Approval of RB-101 for Rare Disease</title>
<link>https://example.com/rokt-fda</link><guid>gnw-1</guid>
<description>BOSTON, Nov. 09, 2026 -- Rocket Bio Inc. (NASDAQ: ROKT) today announced the U.S. FDA has approved...</description>
<pubDate>Mon, 09 Nov 2026 13:15:00 GMT</pubDate></item>
<item><title>Flatline Corp Announces Pricing of $3 Million Registered Direct Offering</title>
<link>https://example.com/flat-offering</link><guid>gnw-2</guid>
<description>Flatline Corp (Nasdaq: FLAT) announced pricing of a registered direct offering</description>
<pubDate>Mon, 09 Nov 2026 13:05:00 GMT</pubDate></item>
<item><title>Big Cap Co beats earnings</title><link>https://example.com/b</link><guid>gnw-3</guid>
<description>(NYSE: BIGC) record revenue</description><pubDate>Mon, 09 Nov 2026 13:00:00 GMT</pubDate></item>
</channel></rss>"""

CIK_JSON = {"0": {"cik_str": 1111111, "ticker": "ROKT", "title": "Rocket Bio"},
            "1": {"cik_str": 2222222, "ticker": "DOWN", "title": "Downhill"},
            "2": {"cik_str": 3333333, "ticker": "BIGC", "title": "Big Cap"}}


def daily_json(sym, base):
    t0 = et(2026, 8, 1, 16, 0)
    bars = []
    for i in range(70):
        p = base * (1 + 0.03 * math.sin(i))
        bars.append((int(t0 + i * 86400), p, p, p, p, 500_000))
    return chart_json(sym, base, bars)


class FakeHttp(S.Http):
    """Routes URLs to fixtures and captures outgoing alerts."""

    def __init__(self, spark_works=True):
        super().__init__()
        self.sent = []
        self.spark_works = spark_works
        self.charts = {"ROKT": chart_json("ROKT", 0.40, parabolic_bars()),
                       "FLAT": chart_json("FLAT", 0.55, flat_bars()),
                       "DOWN": chart_json("DOWN", 0.80, crash_bars())}

    def prime_yahoo(self):
        pass

    def get_json(self, url, params=None, headers=None, source="web", timeout=20):
        self._mark(source, True)
        if "screener/stocks" in url:
            return UNIVERSE if params["exchange"] == "nasdaq" else {"data": {"rows": []}}
        if "company_tickers" in url:
            return CIK_JSON
        if "/v7/finance/spark" in url:
            if not self.spark_works:
                self.health[source] = [0, 1]
                return {"finance": {"error": {"code": "Unauthorized"}}}
            res = []
            for sym in params["symbols"].split(","):
                cj = self.charts.get(sym)
                if cj:
                    r = cj["chart"]["result"][0]
                    # spark only has 5-minute closes
                    ts = r["timestamp"][::5]
                    cl = r["indicators"]["quote"][0]["close"][::5]
                    res.append({"symbol": sym, "response": [{"meta": r["meta"], "timestamp": ts,
                                                             "indicators": {"quote": [{"close": cl}]}}]})
            return {"spark": {"result": res, "error": None}}
        if "/v8/finance/chart/" in url:
            sym = url.rsplit("/", 1)[-1]
            if params.get("interval") == "1d":
                return daily_json(sym, {"ROKT": 0.4, "DOWN": 0.8}.get(sym, 0.5))
            return self.charts.get(sym)
        if "/api/quote/" in url:
            return {"data": {"primaryData": {"bidPrice": "$0.9400", "askPrice": "$0.9550"}}}
        return None

    def get_text(self, url, params=None, headers=None, source="web", timeout=20):
        self._mark(source, True)
        if "browse-edgar" in url:
            return SEC_ATOM if params["type"] == "8-K" else '<feed xmlns="http://www.w3.org/2005/Atom"></feed>'
        if "nasdaqtrader" in url:
            return HALTS_RSS
        if "globenewswire" in url:
            return NEWS_RSS
        if "prnewswire" in url or "feeds.finance.yahoo" in url:
            return '<rss><channel></channel></rss>'
        return None

    def post(self, url, json_body=None, data=None, headers=None):
        self.sent.append((url, json_body, data, headers))
        return True


def make_scanner(http=None, tmp=None, clock=NOW):
    cfg = S.Config()
    cfg.telegram_token, cfg.telegram_chat = "T", "C"
    cfg.discord_webhook = "https://discord.example/hook"
    cfg.ntfy_topic = "topic"
    http = http or FakeHttp()
    st = S.State(Path(tmp) / "state.json")
    n = S.Notifier(cfg, http)
    S.time.sleep = lambda *_: None  # speed: no Telegram pacing / SEC pacing in tests
    sc = S.Scanner(cfg, http, st, n, clock=lambda: clock)
    return sc, http, st


class TestCalendar(unittest.TestCase):
    def test_sessions_winter(self):
        self.assertEqual(S.session_at(et(2026, 11, 9, 3, 59)), None)
        self.assertEqual(S.session_at(et(2026, 11, 9, 4, 0)), "premarket")
        self.assertEqual(S.session_at(et(2026, 11, 9, 9, 30)), "regular")
        self.assertEqual(S.session_at(et(2026, 11, 9, 16, 0)), "afterhours")
        self.assertEqual(S.session_at(et(2026, 11, 9, 20, 0)), None)

    def test_weekend_holiday_earlyclose(self):
        self.assertIsNone(S.session_at(et(2026, 11, 14, 10, 0)))       # Saturday
        self.assertIsNone(S.session_at(et(2026, 11, 26, 10, 0)))       # Thanksgiving
        self.assertEqual(S.session_at(et(2026, 11, 27, 13, 30)), "afterhours")  # early close
        self.assertIsNone(S.session_at(et(2026, 11, 27, 17, 30)))

    def test_summer_time(self):
        # 08:00 UTC in July = 04:00 EDT premarket open
        ts = datetime(2027, 7, 13, 8, 0, tzinfo=S.timezone.utc).timestamp()
        self.assertEqual(S.session_at(ts), "premarket")


class TestParsing(unittest.TestCase):
    def test_universe_filters(self):
        http = FakeHttp()
        uni = S.fetch_universe(http, S.Config())
        self.assertIn("ROKT", uni)
        self.assertNotIn("BIGC", uni)       # over $1
        self.assertNotIn("ROKTW", uni)      # warrant
        self.assertAlmostEqual(uni["ROKT"]["prev"], 0.41)
        self.assertAlmostEqual(uni["FLAT"]["prev"], 0.55)

    def test_spark_shapes(self):
        v7 = {"spark": {"result": [{"symbol": "AAA", "response": [{"meta": {"chartPreviousClose": 0.5},
              "timestamp": [1, 2], "indicators": {"quote": [{"close": [0.5, None]}]}}]}]}}
        v8 = {"BBB": {"symbol": "BBB", "timestamp": [1, 2], "close": [0.3, 0.33], "chartPreviousClose": 0.3}}
        self.assertEqual(S.parse_spark(v7)["AAA"].c, [0.5])
        self.assertEqual(S.parse_spark(v8)["BBB"].c, [0.3, 0.33])
        self.assertEqual(S.parse_spark({"finance": {"error": {}}}), {})

    def test_sec(self):
        cats = S.parse_sec_atom(SEC_ATOM, {"0001111111": "ROKT", "0002222222": "DOWN"})
        by = {c.symbol: c for c in cats}
        self.assertEqual(by["ROKT"].kind, "bullish")
        self.assertEqual(by["ROKT"].weight, 3)
        self.assertIn("Change in control", by["ROKT"].title)
        self.assertEqual(by["DOWN"].kind, "blackswan")
        self.assertNotIn("BIGC", by)

    def test_halts(self):
        cats = S.parse_halts(HALTS_RSS, {"FLAT": {}})
        self.assertEqual(len(cats), 1)
        self.assertEqual(cats[0].title, "T1: News pending")
        self.assertIn("no resumption", cats[0].detail)

    def test_headlines(self):
        self.assertEqual(S.classify_headline("XYZ files voluntary Chapter 11 petitions")[0], "blackswan")
        self.assertEqual(S.classify_headline("Company receives FDA approval for drug")[:2], ("bullish", 5))
        self.assertEqual(S.classify_headline("Announces pricing of $5M registered direct offering")[0], "bearish")
        self.assertEqual(S.classify_headline("FDA issues Complete Response Letter")[0], "blackswan")
        self.assertEqual(S.classify_headline("Company to host webcast")[0], "neutral")
        items = S.parse_rss(NEWS_RSS)
        cats = S.news_catalysts(items, "GNW", {"ROKT": {}, "FLAT": {}})
        self.assertEqual({c.symbol for c in cats}, {"ROKT", "FLAT"})


class TestAnalysis(unittest.TestCase):
    def test_parabolic_scores_high(self):
        s = S.parse_chart_result(chart_json("ROKT", 0.40, parabolic_bars())["chart"]["result"][0])
        a = S.analyze(s, 0.40)
        self.assertGreater(a.day_gain, 0.9)
        self.assertGreater(a.g15, 0.15)
        self.assertGreater(a.accel, 1.2)
        self.assertGreater(a.rel_vol, 5)
        self.assertGreaterEqual(a.score, 75)

    def test_flat_scores_low(self):
        s = S.parse_chart_result(chart_json("FLAT", 0.55, flat_bars())["chart"]["result"][0])
        a = S.analyze(s, 0.55)
        self.assertLess(a.score, 30)

    def test_cooldown(self):
        with tempfile.TemporaryDirectory() as d:
            st = S.State(Path(d) / "s.json")
            self.assertTrue(st.should_alert("PARABOLIC", "X", 0.5, 1000, 30, 0.25))
            st.record_alert("PARABOLIC", "X", 0.5, 1000)
            self.assertFalse(st.should_alert("PARABOLIC", "X", 0.55, 1300, 30, 0.25))
            self.assertTrue(st.should_alert("PARABOLIC", "X", 0.65, 1300, 30, 0.25))   # new leg up
            self.assertTrue(st.should_alert("PARABOLIC", "X", 0.5, 1000 + 1801, 30, 0.25))


class TestEndToEnd(unittest.TestCase):
    def run_cycle(self, http=None):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(http, d)
            self.assertGreater(sc.load_universe(), 20)
            alerts = sc.cycle()
            st.save()
            again = sc.cycle()          # same data again: nothing should repeat
            return alerts, again, http, sc

    def test_full_cycle(self):
        alerts, again, http, sc = self.run_cycle()
        got = {(a.kind, a.symbol) for a in alerts}
        self.assertIn(("PARABOLIC", "ROKT"), got)
        self.assertIn(("BLACKSWAN", "DOWN"), got)          # 8-K item 1.03 bankruptcy
        self.assertIn(("HALT", "FLAT"), got)               # T1 news pending
        self.assertIn(("CATALYST", "FLAT"), got)           # registered direct offering
        self.assertNotIn(("CATALYST", "ROKT"), got)        # folded into the parabolic alert
        self.assertNotIn("BIGC", {a.symbol for a in alerts})
        self.assertTrue(any(k in ("CRASH", "BLACKSWAN") and s == "DOWN" for k, s in got))
        rokt = next(a for a in alerts if a.kind == "PARABOLIC")
        text = "\n".join(rokt.lines)
        self.assertIn("Catalyst:", text)
        self.assertIn("Bid/ask", text)
        self.assertEqual(again, [])
        # each alert went to all three channels
        urls = [u for u, *_ in http.sent]
        self.assertTrue(any("api.telegram.org" in u for u in urls))
        self.assertTrue(any("discord" in u for u in urls))
        self.assertTrue(any("ntfy.sh/topic" in u for u in urls))
        for u, body, data, headers in http.sent:
            if headers:  # ntfy headers must be latin-1 encodable
                for v in headers.values():
                    v.encode("latin-1")
        print("\n--- sample alerts ---")
        for a in alerts:
            print(f"{S.EMOJI[a.kind]} {S.LABEL[a.kind]}: {a.symbol} — {a.title}")
            for line in a.lines:
                print("   ", line)

    def test_fallback_when_batch_feed_blocked(self):
        alerts, _, _, _ = self.run_cycle(FakeHttp(spark_works=False))
        self.assertIn(("PARABOLIC", "ROKT"), {(a.kind, a.symbol) for a in alerts})

    def test_heartbeat_and_warning(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(None, d)
            sc.load_universe()
            sc.http.health["yahoo"] = [0, 5]
            sc.notices("premarket", NOW)
            titles = [h.get("Title", "") for _, _, _, h in http.sent if h]
            self.assertTrue(any("online" in t for t in titles))
            self.assertTrue(any("yahoo unreachable" in t for t in titles))
            n = len(http.sent)
            sc.notices("premarket", NOW)       # not repeated the same day/session
            self.assertEqual(len(http.sent), n)


class TestTelegramChatDiscovery(unittest.TestCase):
    def test_finds_and_remembers_chat_id(self):
        class TG(FakeHttp):
            calls = 0

            def get_json(self, url, params=None, headers=None, source="web", timeout=20):
                if "getUpdates" in url:
                    TG.calls += 1
                    return {"ok": True, "result": [{"update_id": 1, "message": {"chat": {"id": 7123456789}, "text": "hi"}}]}
                return super().get_json(url, params, headers, source, timeout)

        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            cfg = S.Config()
            cfg.telegram_token, cfg.telegram_chat = "T", ""
            S.resolve_telegram_chat(cfg, TG(), p)
            self.assertEqual(cfg.telegram_chat, "7123456789")
            st = S.State(p)                      # scanner state keeps it
            st.save()
            cfg2 = S.Config()
            cfg2.telegram_token, cfg2.telegram_chat = "T", ""
            S.resolve_telegram_chat(cfg2, TG(), p)
            self.assertEqual(cfg2.telegram_chat, "7123456789")
            self.assertEqual(TG.calls, 1)        # second time read from saved state


if __name__ == "__main__":
    unittest.main()


# ───────────────────────── buy / sell signals ─────────────────────────

def flag_bars(break_out=True):
    """$0.40 → run to $0.80 (07:30–07:55), orderly pullback to ~$0.70 on light volume, then breakout."""
    bars, t = [], et(2026, 11, 9, 4, 0)
    end = et(2026, 11, 9, 8, 11)
    prev = 0.42
    while t <= end:
        m = (t - et(2026, 11, 9, 7, 30)) / 60
        if m < 0:
            p, v = 0.42, 3_000
        elif m <= 25:
            p, v = 0.42 + (0.80 - 0.42) * (m / 25), 120_000
        elif m <= 40:
            p, v = 0.80 - 0.10 * ((m - 25) / 15), 30_000          # pullback to 0.70
        else:
            p, v = (0.83 if break_out else 0.705), (150_000 if break_out else 20_000)
        h = max(prev, p) * 1.002
        lo = min(prev, p) * 0.998
        bars.append((int(t), prev, h, lo, p, v))
        prev = p
        t += 60
    return bars


def series_from(bars, prev=0.40, sym="FLAG"):
    return S.parse_chart_result(chart_json(sym, prev, bars)["chart"]["result"][0])


class TestTradeSignals(unittest.TestCase):
    def setUp(self):
        self.cfg = S.Config()

    def test_pullback_breakout_buy(self):
        s = series_from(flag_bars())
        a = S.analyze(s, 0.40)
        st = S.find_buy_setup(s, a, self.cfg)
        self.assertIsNotNone(st)
        self.assertEqual(st.name, "Pullback breakout")
        self.assertAlmostEqual(st.entry, 0.83, places=3)
        self.assertLess(st.stop, 0.70)
        self.assertGreater(st.t1, st.entry)
        self.assertGreater(st.t2, st.t1)

    def test_no_buy_without_breakout(self):
        s = series_from(flag_bars(break_out=False))
        self.assertIsNone(S.find_buy_setup(s, S.analyze(s, 0.40), self.cfg))

    def test_no_buy_into_vertical_spike(self):
        s = series_from(parabolic_bars(), sym="ROKT")
        self.assertIsNone(S.find_buy_setup(s, S.analyze(s, 0.40), self.cfg))

    def _reclaim_bars(self, quiet):
        """Run-up to 0.70, a 12-minute dip under VWAP, then a reclaim bar. quiet=True: most minutes trade nothing."""
        t, prev, bars = S.datetime(2026, 11, 9, 9, 0, tzinfo=S.NY).timestamp(), 0.40, []
        path = [0.40 + 0.3 * i / 14 for i in range(15)] + [0.66, 0.62, 0.60, 0.58] + [0.52] * 12 + [0.64]
        for i, p in enumerate(path):
            if i < 15: v = 80_000
            elif i == len(path) - 1: v = 95_000
            else: v = (0 if i % 4 else 900) if quiet else 20_000
            bars.append((int(t), prev, max(prev, p) * 1.002, min(prev, p) * 0.998, p, v)); prev = p; t += 60
        return bars

    def test_vwap_reclaim_volume_ratio_is_real(self):
        s = series_from(self._reclaim_bars(quiet=False))
        st = S.find_buy_setup(s, S.analyze(s, 0.40), self.cfg)
        self.assertIsNotNone(st); self.assertEqual(st.name, "VWAP reclaim")
        ratio = float(S.re.search(r"on ([0-9.]+)x volume", st.note).group(1))
        self.assertTrue(1.5 <= ratio < 10, st.note)

    def test_vwap_reclaim_needs_real_volume_on_thin_stocks(self):
        # most of the last 20 minutes traded nothing: no "95002x volume", no volume-confirmed reclaim
        s = series_from(self._reclaim_bars(quiet=True))
        st = S.find_buy_setup(s, S.analyze(s, 0.40), self.cfg)
        self.assertTrue(st is None or st.name != "VWAP reclaim", st and st.note)

    def _exit(self, tr, price, now_off=600):
        base = flag_bars()
        t_last = base[-1][0]
        bars = base + [(t_last + 60, base[-1][4], max(price, base[-1][4]), min(price, base[-1][4]), price, 50_000)]
        s = series_from(bars)
        a = S.analyze(s, 0.40)
        return S.check_exit(tr, s, a, self.cfg, tr["ts"] + now_off)

    def new_trade(self):
        t_entry = flag_bars()[-1][0]
        return {"d": "2026-11-09", "ts": t_entry, "open": True, "setup": "Pullback breakout", "entry": 0.83,
                "stop": 0.686, "t1": 1.118, "t2": 1.262, "high": 0.83}

    def test_stop_hit(self):
        kind, reason, closes = self._exit(self.new_trade(), 0.66)
        self.assertEqual((kind, closes), ("STOP", True))

    def test_target1_then_breakeven(self):
        tr = self.new_trade()
        kind, reason, closes = self._exit(tr, 1.13)
        self.assertEqual((kind, closes), ("TRIM", False))
        self.assertEqual(tr["stop"], 0.83)          # moved to breakeven
        kind, reason, closes = self._exit(tr, 0.82)
        self.assertEqual((kind, closes), ("SELL", True))

    def test_trailing_stop_after_target(self):
        tr = self.new_trade()
        tr.update(t1_hit=True, stop=0.83, high=1.20)
        kind, reason, closes = self._exit(tr, 1.03)   # >12% off the 1.20 high
        self.assertEqual((kind, closes), ("SELL", True))
        self.assertIn("Trailing", reason)

    def test_time_stop(self):
        tr = self.new_trade()
        kind, reason, closes = self._exit(tr, 0.80, now_off=50 * 60)
        self.assertEqual((kind, closes), ("SELL", True))
        self.assertIn("Time stop", reason)

    def test_end_to_end_buy_then_sell(self):
        with tempfile.TemporaryDirectory() as d:
            http = FakeHttp()
            http.charts["ROKT"] = chart_json("ROKT", 0.40, flag_bars())
            t_buy = flag_bars()[-1][0]
            sc, http, st = make_scanner(http, d, clock=t_buy + 30)
            sc.load_universe()
            alerts = sc.cycle()
            buys = [a for a in alerts if a.kind == "BUY"]
            self.assertEqual([a.symbol for a in buys], ["ROKT"])
            self.assertTrue(st.d["trades"]["ROKT"]["open"])
            print("\n--- buy alert ---")
            for line in [buys[0].title] + buys[0].lines:
                print("   ", line)
            # price collapses through the stop → STOP alert
            bars = flag_bars() + [(t_buy + 60, 0.83, 0.83, 0.64, 0.65, 90_000)]
            http.charts["ROKT"] = chart_json("ROKT", 0.40, bars)
            sc.clock = lambda: t_buy + 120
            alerts = sc.cycle()
            stops = [a for a in alerts if a.kind == "STOP"]
            self.assertEqual([a.symbol for a in stops], ["ROKT"])
            self.assertFalse(st.d["trades"]["ROKT"]["open"])
            print("--- stop alert ---")
            for line in [stops[0].title] + stops[0].lines:
                print("   ", line)
            # no immediate re-buy during cooldown
            http.charts["ROKT"] = chart_json("ROKT", 0.40, flag_bars())
            self.assertFalse([a for a in sc.cycle() if a.kind == "BUY"])


class TestRunnerPotential(unittest.TestCase):
    def test_score_favours_small_cap_catalyst_runner(self):
        s = series_from(flag_bars())
        a = S.analyze(s, 0.40)
        cats = [{"kind": "bullish", "w": 5, "title": "FDA approval", "src": "GNW", "ts": NOW - 600}]
        small = {"last": 0.40, "mcap": 6e6}
        big = {"last": 0.40, "mcap": 400e6}
        hi, why = S.runner_score(a, small, {"avgvol": 300_000}, cats, "premarket", NOW)
        lo, _ = S.runner_score(a, big, {"avgvol": 30_000_000}, [], "premarket", NOW)
        self.assertGreaterEqual(hi, 80)
        self.assertLess(lo, 50)
        self.assertTrue(any("mcap" in w for w in why))
        diluted, _ = S.runner_score(a, small, {"avgvol": 300_000},
                                    cats + [{"kind": "bearish", "w": 3, "title": "offering", "src": "x", "ts": NOW}],
                                    "premarket", NOW)
        self.assertLess(diluted, hi)

    def test_runner_alert_fires_once(self):
        with tempfile.TemporaryDirectory() as d:
            http = FakeHttp()
            # early runner: +40%, trending, above VWAP
            bars, t, prev = [], et(2026, 11, 9, 4, 0), 0.40
            while t <= et(2026, 11, 9, 7, 0):
                m = (t - et(2026, 11, 9, 6, 30)) / 60
                p, v = (0.40, 2_000) if m < 0 else (0.40 * (1 + 0.40 * m / 30), 80_000)
                bars.append((int(t), prev, max(p, prev) * 1.002, min(p, prev) * 0.998, p, v))
                prev, t = p, t + 60
            http.charts["ROKT"] = chart_json("ROKT", 0.40, bars)
            sc, http, st = make_scanner(http, d, clock=et(2026, 11, 9, 7, 0, 30))
            sc.load_universe()
            kinds = [(a.kind, a.symbol) for a in sc.cycle()]
            self.assertIn(("RUNNER", "ROKT"), kinds)
            self.assertNotIn(("RUNNER", "ROKT"), [(a.kind, a.symbol) for a in sc.cycle()])



def premarket_runner_bars(end_h=7, end_m=0, tail=None):
    """Real Yahoo shape: premarket 1-minute bars with ZERO volume. Flat $0.40 from 04:00, takes off at 06:30."""
    bars, t, prev = [], et(2026, 11, 9, 4, 0), 0.40
    while t <= et(2026, 11, 9, end_h, end_m):
        m = (t - et(2026, 11, 9, 6, 30)) / 60
        p = 0.40 if m < 0 else 0.40 * (1 + 0.40 * min(m, 30) / 30)
        if tail and m > 30:
            p = tail(m - 30)
        bars.append((int(t), prev, max(p, prev) * 1.002, min(p, prev) * 0.998, p, 0))
        prev, t = p, t + 60
    return bars


class ExtendedHttp(FakeHttp):
    """FakeHttp plus Nasdaq's extended-trading feed (premarket trades with share volume)."""

    def __init__(self, feed_up=True):
        super().__init__()
        self.feed_up = feed_up
        self.ext_calls = 0

    def get_json(self, url, params=None, headers=None, source="web", timeout=20):
        if "/extended-trading" in url:
            self.ext_calls += 1
            if not self.feed_up:
                return None
            rows = []
            t = et(2026, 11, 9, 4, 0)
            while t <= et(2026, 11, 9, 9, 29):
                hm = datetime.fromtimestamp(t, NY)
                shares = 2_000 if hm.hour < 6 or (hm.hour == 6 and hm.minute < 30) else 80_000
                rows.append({"time": hm.strftime("%H:%M:15"), "price": "$0.50", "shareVolume": f"{shares:,}"})
                t += 60
            return {"data": {"tradeDetailTable": {"rows": rows[::-1]}}}
        return super().get_json(url, params, headers, source, timeout)


class TestExtendedHours(unittest.TestCase):
    def test_extended_volume_parsed_per_minute(self):
        class H(S.Http):
            def get_json(self, *a, **k):
                return {"data": {"tradeDetailTable": {"rows": [
                    {"time": "07:01:59", "shareVolume": "1,000"}, {"time": "07:01:02", "shareVolume": "500"},
                    {"time": "07:02:30", "shareVolume": "20"}, {"time": "bad", "shareVolume": "9"}]}}}
        day = datetime(2026, 11, 9).date()
        vols = S.fetch_extended_volume(H(), "X", "premarket", day)
        self.assertEqual(vols, {int(et(2026, 11, 9, 7, 1)): 1500.0, int(et(2026, 11, 9, 7, 2)): 20.0})
        self.assertIsNone(S.fetch_extended_volume(H(), "X", "regular", day))
        s = series_from([(int(et(2026, 11, 9, 7, 1)), .4, .4, .4, .4, 0), (int(et(2026, 11, 9, 7, 3)), .4, .4, .4, .4, 0)])
        self.assertEqual(S.fill_volume(s, vols), 1)
        self.assertEqual(s.v, [1500.0, 0])

    def _runner(self, http, clock):
        http.charts["ROKT"] = chart_json("ROKT", 0.40, premarket_runner_bars(7, 0))
        d = tempfile.mkdtemp()
        sc, http, st = make_scanner(http, d, clock=clock)
        sc.load_universe()
        return sc, http, st

    def test_premarket_runner_with_zero_yahoo_volume_gets_buy_plan(self):
        sc, http, st = self._runner(ExtendedHttp(), et(2026, 11, 9, 7, 0, 30))
        alerts = {(a.kind, a.symbol): a for a in sc.cycle()}
        self.assertGreater(http.ext_calls, 0)
        self.assertIn(("RUNNER", "ROKT"), alerts)
        text = " | ".join(alerts[("RUNNER", "ROKT")].lines)
        self.assertIn("entry ~", text)
        self.assertIn("Stop", text)
        self.assertIn("limit orders", text)
        tr = st.d["trades"]["ROKT"]
        self.assertTrue(tr["open"])
        self.assertEqual(tr["setup"], "Runner")
        self.assertLess(tr["stop"], tr["entry"])
        self.assertGreaterEqual(tr["stop"], tr["entry"] * (1 - sc.cfg.max_risk_pct) - 1e-9)

    def test_runner_stop_then_fires_stop_alert(self):
        sc, http, st = self._runner(ExtendedHttp(), et(2026, 11, 9, 7, 0, 30))
        sc.cycle()
        stop = st.d["trades"]["ROKT"]["stop"]
        # price collapses below the stop by 07:10
        http.charts["ROKT"] = chart_json("ROKT", 0.40, premarket_runner_bars(7, 10, tail=lambda m: stop * 0.9))
        sc.clock = lambda: et(2026, 11, 9, 7, 10, 30)
        kinds = [(a.kind, a.symbol) for a in sc.cycle()]
        self.assertIn(("STOP", "ROKT"), kinds)
        self.assertFalse(st.d["trades"]["ROKT"]["open"])

    def test_feed_down_still_alerts_on_price(self):
        sc, http, st = self._runner(ExtendedHttp(feed_up=False), et(2026, 11, 9, 7, 0, 30))
        self.assertIn(("RUNNER", "ROKT"), [(a.kind, a.symbol) for a in sc.cycle()])


def fade_bars(minutes=45, bounce=0):
    """parabolic_bars() to 08:30, then a steady fade with weak bounces (lower highs, lower lows),
    heavier volume on the down bars. Optionally finish with `bounce` minutes of a strong recovery."""
    bars = parabolic_bars()
    t0, prev = bars[-1][0], bars[-1][4]
    peak = prev
    for m in range(1, minutes + 1):
        p = peak * (1 - 0.012 * m) * (1 + 0.008 * math.sin(m / 1.5))
        v = 90_000 if p < prev else 25_000
        bars.append((t0 + 60 * m, prev, max(p, prev) * 1.002, min(p, prev) * 0.998, p, v))
        prev = p
    for k in range(1, bounce + 1):
        p = prev * 1.025
        bars.append((t0 + 60 * (minutes + k), prev, p * 1.002, prev * 0.999, p, 70_000))
        prev = p
    return bars


class TestExitWatch(unittest.TestCase):
    def setUp(self):
        self.cfg = S.Config()

    def watch_entry(self):
        return {"kind": "PARABOLIC", "t": NOW, "price": 0.95, "high": 0.95}

    def assess(self, bars):
        s = series_from(bars, sym="ROKT")
        a = S.analyze(s, 0.40)
        return S.assess_exit(s, a, self.watch_entry(), self.cfg, bars[-1][0])

    def test_fade_triggers_exit(self):
        ok, bear, rec = self.assess(fade_bars())
        self.assertTrue(ok, (bear, rec))
        self.assertGreaterEqual(len(bear), 3)
        self.assertTrue(any("VWAP" in b for b in bear))

    def test_still_running_no_exit(self):
        ok, bear, rec = self.assess(parabolic_bars())
        self.assertFalse(ok)

    def test_bounce_blocks_exit(self):
        ok, bear, rec = self.assess(fade_bars(bounce=8))
        self.assertFalse(ok)
        self.assertTrue(rec)

    def test_bullish_news_blocks_exit(self):
        bars = fade_bars()
        s = series_from(bars, sym="ROKT")
        a = S.analyze(s, 0.40)
        cats = [{"kind": "bullish", "w": 5, "title": "Buyout agreement", "ts": bars[-1][0] - 300}]
        ok, _, rec = S.assess_exit(s, a, self.watch_entry(), self.cfg, bars[-1][0], None, cats)
        self.assertFalse(ok)
        self.assertTrue(any("bullish" in r for r in rec))

    def test_end_to_end_parabolic_then_exit_once(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(None, d)
            sc.load_universe()
            kinds = {(a.kind, a.symbol) for a in sc.cycle()}
            self.assertIn(("PARABOLIC", "ROKT"), kinds)
            self.assertIn("ROKT", st.d["watch"])
            self.assertIn("DOWN", st.d["watch"])            # black swan is watched too
            self.assertNotIn("FLAT", st.d["watch"])         # halts / catalysts are not
            # 45 minutes later the run has faded
            bars = fade_bars()
            http.charts["ROKT"] = chart_json("ROKT", 0.40, bars)
            sc.clock = lambda: bars[-1][0] + 30
            exits = [a for a in sc.cycle() if a.kind == "EXIT" and a.symbol == "ROKT"]
            self.assertEqual(len(exits), 1)
            text = "\n".join(exits[0].lines)
            self.assertIn("consider selling", text)
            self.assertIn("PARABOLIC", text)
            print("\n--- exit alert ---")
            for line in [exits[0].title] + exits[0].lines:
                print("   ", line)
            # no repeat on the next cycle
            self.assertFalse([a for a in sc.cycle() if a.kind == "EXIT" and a.symbol == "ROKT"])
            # survives a restart (state file) and is dropped after the watch window
            st.save()
            st2 = S.State(Path(d) / "state.json")
            st2.prune(NOW + 6 * 86400, 5)
            self.assertNotIn("ROKT", st2.d["watch"])

    def test_exit_alerts_can_be_turned_off(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(None, d)
            sc.cfg.exit_alerts = False
            sc.load_universe()
            sc.cycle()
            self.assertEqual(st.d.get("watch"), {})


SPLIT_DAY = et(2026, 11, 9, 0, 0)


class SplitHttp(ExtendedHttp):
    """ROKT did a 1:20 reverse split today: Nasdaq shows the real (adjusted) price, Yahoo's intraday
    previous close is still the old $0.40, so the chart looks like +2,700%."""

    def __init__(self, split_event=True, nasdaq_adjusted=True):
        super().__init__()
        self.split_event = split_event
        self.nasdaq_adjusted = nasdaq_adjusted
        self.charts["ROKT"] = chart_json("ROKT", 0.40, [(t, o * 20, h * 20, l * 20, c * 20, v)
                                                        for t, o, h, l, c, v in premarket_runner_bars(7, 0)])

    def get_json(self, url, params=None, headers=None, source="web", timeout=20):
        if "screener/stocks" in url and params["exchange"] == "nasdaq":
            rows = [dict(r) for r in UNIVERSE["data"]["rows"]]
            if self.nasdaq_adjusted:
                rows[0].update(lastsale="$11.20", netchange="3.20")   # Nasdaq: prev $8.00, split-adjusted
            rows += [{"symbol": f"M{chr(65 + i // 26)}{chr(65 + i % 26)}", "name": f"Mid {i} Inc",
                      "lastsale": "$5.00", "netchange": "0", "pctchange": "0%", "volume": "1000"} for i in range(25)]
            return {"data": {"rows": rows}}
        res = super().get_json(url, params, headers, source, timeout)
        if "/v8/finance/chart/ROKT" in url and params.get("interval") == "1d":
            res = daily_json("ROKT", 8.0)   # Yahoo daily history is split-adjusted
            if self.split_event:
                res["chart"]["result"][0]["events"] = {"splits": {str(int(SPLIT_DAY)): {
                    "date": int(SPLIT_DAY), "numerator": 1, "denominator": 20, "splitRatio": "1:20"}}}
        return res


class TestReverseSplit(unittest.TestCase):
    def test_split_adjusted_prev(self):
        sp = [{"d": "2026-11-18", "ratio": "1:35", "factor": 35.0}]
        fix = S.split_adjusted_prev(0.097, 3.50, sp, "2026-11-18")
        self.assertAlmostEqual(fix[0], 0.097 * 35)
        self.assertIn("1:35 reverse split", fix[1])
        self.assertIsNone(S.split_adjusted_prev(0.097, 3.50, sp, "2026-11-30"))      # old split: not today's move
        self.assertIsNone(S.split_adjusted_prev(0.20, 0.30, sp, "2026-11-18"))       # real +50%, price never jumped ×35
        self.assertIsNone(S.split_adjusted_prev(0.20, 0.45, [], "2026-11-18", 0.20))  # real run, Nasdaq agrees
        fb = S.split_adjusted_prev(0.10, 2.10, [], "2026-11-18", 2.00, 2.05)         # no split data: Nasdaq fallback
        self.assertEqual(fb[0], 2.00)
        # WETO 23 Nov 2026, real data: real +213% run, but Nasdaq's screener row was a day stale
        self.assertIsNone(S.split_adjusted_prev(0.1722, 0.5385, [], "2026-11-23", 0.4998, 0.1584))
        fwd = S.split_adjusted_prev(10.0, 5.1, [{"d": "2026-11-18", "ratio": "2:1", "factor": 0.5}], "2026-11-18")
        self.assertAlmostEqual(fwd[0], 5.0)                                          # forward split isn't a crash

    def _kinds(self, http, min_price=0.0, max_price=1.0):
        d = tempfile.mkdtemp()
        sc, http, st = make_scanner(http, d, clock=et(2026, 11, 9, 7, 0, 30))
        sc.cfg.min_price, sc.cfg.max_price = min_price, max_price
        sc.load_universe()
        return sc, {(a.kind, a.symbol): a for a in sc.cycle()}

    def test_reverse_split_is_not_a_runner_under_1(self):
        # early premarket on split day Nasdaq may still list the old $0.40 price, so the stock IS in the
        # under-$1 universe and only Yahoo's split event can unmask the fake +2,700%
        for event, adjusted in ((True, False), (True, True), (False, True)):
            sc, alerts = self._kinds(SplitHttp(split_event=event, nasdaq_adjusted=adjusted))
            self.assertEqual("ROKT" in sc.universe, not adjusted)
            for kind in ("PARABOLIC", "RUNNER", "BUY"):
                self.assertNotIn((kind, "ROKT"), alerts, f"split_event={event}")

    def test_1_to_20_band_sees_real_move_after_split(self):
        sc, alerts = self._kinds(SplitHttp(), 1.0, 20.0)
        self.assertIn("ROKT", sc.universe)
        self.assertNotIn("FLAT", sc.universe)     # $0.55 belongs to the under-$1 scanner
        self.assertNotIn("BIGC", sc.universe)     # $45 is above the band
        a = alerts.get(("RUNNER", "ROKT"))
        self.assertIsNotNone(a)
        self.assertIn("1:20 reverse split", " | ".join(a.lines))
        self.assertLess(sc.last_quick["ROKT"][1], 0.5)   # real +40%, not +2,700%

class TestBlackSwanTrend(unittest.TestCase):
    """A price-only black swan must not be a stock that was already crashing (SRTM / SAFX, 24 Nov 2026)."""

    def test_prior_trend(self):
        srtm = [1.53, 1.575, 1.287, 1.305, 1.098, 1.125, 1.161, 0.882, 0.756, 1.03]   # real closes
        safx = [0.078, 0.072, 0.07, 0.072, 0.078, 0.045, 0.05, 0.046, 0.042, 0.052]
        self.assertLess(S.prior_trend(srtm), -0.20)
        self.assertLess(S.prior_trend(safx), -0.20)
        self.assertGreater(S.prior_trend([0.5, 0.52, 0.49, 0.51, 0.5, 0.5]), -0.20)  # flat: still a swan
        self.assertIsNone(S.prior_trend([0.5, 0.4]))                                  # too little history
        self.assertIsNone(S.prior_trend(None))

    def test_falling_stock_is_crash_not_swan(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(None, d)
            sc.load_universe()
            orig = sc.daily_stats

            def falling(sym, now):
                out = dict(orig(sym, now))
                if sym == "DOWN":
                    out["closes"] = [1.6, 1.5, 1.4, 1.3, 1.2, 1.1, 1.0, 0.95, 0.9, 0.8]
                return out
            sc.daily_stats = falling
            got = {(a.kind, a.symbol): a for a in sc.cycle()}
            crash = got.get(("CRASH", "DOWN"))
            self.assertIsNotNone(crash)
            self.assertIn("Continuing downtrend", " ".join(crash.lines))
            # the bankruptcy 8-K is real news: that black swan still fires
            self.assertIn(("BLACKSWAN", "DOWN"), got)

class TestUpsideOnly(unittest.TestCase):
    """UPSIDE_ONLY (the live default): only PARABOLIC / BLACK SWAN moves UP, graded multibagger or
    day trade, each with a buy zone, stop and targets. Nothing for falling stocks."""

    def make(self, d, http=None):
        sc, http, st = make_scanner(http, d)
        sc.cfg.upside_only, sc.cfg.exit_alerts = True, False
        sc.load_universe()
        return sc, http, st

    def test_only_upside_alerts_with_a_plan(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d)
            alerts = sc.cycle()
            kinds = {(a.kind, a.symbol) for a in alerts}
            self.assertTrue(kinds, "expected an upside alert")
            for k, sym in kinds:
                self.assertIn(k, ("PARABOLIC", "BLACKSWAN"), (k, sym))
            self.assertNotIn("DOWN", {a.symbol for a in alerts})          # crash + bankruptcy: silent
            self.assertNotIn("FLAT", {a.symbol for a in alerts})          # halt + offering news: silent
            rokt = next(a for a in alerts if a.symbol == "ROKT")
            text = " ".join(rokt.lines)
            self.assertRegex(text, "Double-day candidate|Day trade")
            self.assertIn("entry ~", text)
            self.assertIn("Stop", text)
            self.assertIn("Target 1", text)
            self.assertTrue(st.d["trades"]["ROKT"]["open"])               # tracked for STOP / TAKE PROFIT / SELL

    def test_illiquid_non_runner_is_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d)
            sc.cfg.runner_score = 101                                    # nothing counts as a multibagger
            sc.cfg.dt_min_dv15_regular = sc.cfg.dt_min_dv15_extended = 1e12   # and nothing is liquid enough
            sc.cfg.max_spread = 0.001                                    # spread is the fallback check
            self.assertEqual([a for a in sc.cycle() if a.kind in ("PARABOLIC", "BLACKSWAN")], [])

    def test_up_black_swan(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d)
            orig = sc.daily_stats

            def calm(sym, now):
                out = dict(orig(sym, now))
                out["sigma"] = 0.02                                      # a quiet stock: today's jump is extreme
                return out
            sc.daily_stats = calm
            alerts = sc.cycle()
            swan = [a for a in alerts if a.kind == "BLACKSWAN"]
            self.assertTrue(swan)
            self.assertTrue(all(a.symbol != "DOWN" for a in swan))
            self.assertIn("entry ~", " ".join(swan[0].lines))
            self.assertIn("Record move", " ".join(swan[0].lines))

    def _swan_with(self, **over):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d)
            orig = sc.daily_stats

            def stats(sym, now):
                out = dict(orig(sym, now))
                out["sigma"] = 0.02
                out.update(over)
                return out
            sc.daily_stats = stats
            return [a for a in sc.cycle() if a.kind == "BLACKSWAN"]

    def test_swan_needs_rising_trend(self):
        self.assertEqual(self._swan_with(tr20=-0.40), [])            # a bounce inside a collapse is not a swan

    def test_swan_needs_record_move(self):
        self.assertEqual(self._swan_with(maxg=5.0), [])              # it has done bigger days before: not an outlier

    def test_accelerating_legs(self):
        a = S.Analysis.__new__(S.Analysis)
        a.legs = (0.01, 0.02, 0.04)
        self.assertTrue(S.accelerating(a))
        a.legs = (0.03, 0.02, 0.04)                                  # not each steeper
        self.assertFalse(S.accelerating(a))
        a.legs = (0.002, 0.005, 0.01)                                # rising but the last leg is too small
        self.assertFalse(S.accelerating(a))

class TestNearHighAndScorecard(unittest.TestCase):
    def make(self, d):
        sc, http, st = make_scanner(None, d)
        sc.cfg.upside_only, sc.cfg.exit_alerts = True, False
        sc.load_universe()
        return sc, http, st

    def test_fading_stock_is_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d)
            sc.cfg.near_high = -1.0           # nothing can be "near" the high → every up-move counts as fading
            self.assertEqual([a for a in sc.cycle() if a.kind in ("PARABOLIC", "BLACKSWAN")], [])

    def test_plan_outcome(self):
        plan = {"entry": 1.0, "stop": 0.86, "t1": 1.28, "t2": 1.42}
        bar = lambda h, lo: (0, h, lo, (h + lo) / 2)
        self.assertEqual(S.plan_outcome(plan, [bar(1.05, 0.95), bar(1.30, 1.0)]), "Target 1 reached")
        self.assertEqual(S.plan_outcome(plan, [bar(1.30, 1.0), bar(1.45, 1.2)]), "Target 2 reached")
        self.assertEqual(S.plan_outcome(plan, [bar(1.05, 0.85), bar(1.50, 1.2)]), "Stopped out")
        self.assertEqual(S.plan_outcome(plan, [bar(1.30, 0.80)]), "Stopped out")     # both in one bar: cautious
        self.assertEqual(S.plan_outcome(plan, [bar(1.10, 0.90)]), "Open: neither stop nor Target 1")
        self.assertEqual(S.plan_outcome({}, [bar(1.1, 0.9)]), "no plan")

    def test_scorecard_records_alerts_and_exits_and_sends_once(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d)
            alerts = sc.cycle()
            rokt = next(a for a in alerts if a.symbol == "ROKT")
            day = datetime.fromtimestamp(NOW, S.NY).date().isoformat()
            book = st.d["scorecard"][day]
            rec = next(r for r in book["alerts"] if r["sym"] == "ROKT")
            self.assertEqual(rec["price"], rokt.price)
            self.assertTrue(rec["plan"].get("stop"))
            # an exit alert is attached to the alert it belongs to
            sc.score_record(S.Alert("STOP", "ROKT", "x", ["Stop hit"], [], 5, 0.8), NOW + 600)
            self.assertEqual(rec["exits"][0]["kind"], "STOP")
            # not due during the day, due late after-hours, then never again
            self.assertEqual(sc.scorecard_due("regular", NOW), [])
            late = datetime.fromtimestamp(NOW, S.NY).replace(hour=19, minute=45).timestamp()
            self.assertEqual(sc.scorecard_due("afterhours", late), [day])
            card = sc.build_scorecard(day, late)
            text = " ".join(card.lines)
            self.assertIn("ROKT", text)
            self.assertIn("STOP HIT", text)
            self.assertIn("reached Target 1", card.lines[0])
            book["sent"] = True
            self.assertEqual(sc.scorecard_due("afterhours", late), [])

class TestDecision(unittest.TestCase):
    """The first three lines: BUY / WATCH / NO BUY / EXIT, catalyst + up-trend left, when to enter or exit."""

    def run_one(self, cat=None, ts=NOW, trade=True, kind="PARABOLIC", g15=0.02, vwap=0.58, gain=0.25, prev=0.48,
                session="regular", brk=False, paper=None, note="Buy zone ~$0.60", old=None):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(None, d)
            a = S.Analysis.__new__(S.Analysis)
            a.day_gain, a.prev_close, a.last, a.vwap, a.g15 = gain, prev, prev * (1 + gain), vwap * prev / 0.48, g15
            sc.analysis["XX"], sc.breakout["XX"] = a, brk
            if trade:
                st.d.setdefault("trades", {})["XX"] = {"open": True, "ts": ts, "entry": 0.60, "stop": 0.54,
                                                       "t1": 0.72, "t2": 0.78, "setup": "Runner"}
                if old:
                    st.d["trades"]["XX"]["prev"] = old
            if cat:
                st.d["catalysts"]["XX"] = [cat]
            st.d["paper"] = paper or {}
            S._EXPECTED = {"table": {"all|all|0.2": {"n": 100, "med": 0.1, "p75": 0.5}}}
            al = S.Alert(kind, "XX", "t", [note], [], 4, 0.60)
            try:
                sc.decide(al, session, NOW)
            finally:
                S._EXPECTED = None
            return al, st.d.get("trades", {}).get("XX")

    GOOD = {"calm rise": {"n": 120, "sum": 6.0, "sq": 0.9}}

    def test_watch_both_price_ranges(self):
        for prev in (0.48, 8.0):
            al, tr = self.run_one(prev=prev)
            self.assertEqual((al.call, len(al.decision), tr["open"], tr["nobuy"]), ("WATCH", 3, True, True))
            self.assertIn("Up-trend left: about +10", al.decision[1])
            self.assertIn("Exit: stop $0.5", al.decision[2])
            self.assertNotIn("Buy zone", " ".join(al.lines))

    def test_breakout_is_watch_only_under_1(self):
        self.assertEqual(self.run_one(brk=True, g15=0.2)[0].call, "WATCH")
        self.assertEqual(self.run_one(brk=True, g15=0.2, prev=8.0)[0].call, "NO BUY")

    def test_no_buys(self):
        bad = {"kind": "bearish", "w": 3, "title": "Public offering", "src": "SEC", "url": "", "ts": NOW - 60}
        self.assertIn("BAD NEWS", self.run_one(cat=bad)[0].decision[1])
        for kw in ({"cat": bad}, {"cat": bad, "paper": self.GOOD}, {"vwap": 0.40}, {"trade": False}, {"g15": 0.1},
                   {"gain": 0.6}, {"session": "premarket"}, {"note": "spread is too wide"}):
            self.assertEqual(self.run_one(**kw)[0].call, "NO BUY", kw)

    def test_buy_must_be_earned(self):
        al, tr = self.run_one(paper=self.GOOD)
        self.assertEqual((al.call, tr["nobuy"]), ("BUY", False))
        for p in ({"n": 50, "sum": 2.5, "sq": 0.4}, {"n": 120, "sum": -2.0, "sq": 0.9},
                  {"n": 120, "sum": 1.0, "sq": 3.0}):
            self.assertEqual(self.run_one(paper={"calm rise": p})[0].call, "WATCH", p)
        self.assertEqual(self.run_one(ts=NOW - 600)[0].call, "HOLD")

    def test_first_exits_kept_unless_better_call(self):
        old = {"open": True, "ts": NOW - 3600, "entry": 0.50, "stop": 0.45, "t1": 0.6, "t2": 0.65, "nobuy": True}
        for was, g15, entry in (("NO BUY", 0.02, 0.60), ("NO BUY", 0.2, 0.50), ("WATCH", 0.02, 0.50)):
            tr = self.run_one(g15=g15, old=dict(old, call=was))[1]
            self.assertEqual(tr["entry"], entry)
            self.assertTrue(tr["open"])

    def test_early_breakout(self):
        op = datetime.fromtimestamp(NOW, S.NY).replace(hour=9, minute=0, second=0, microsecond=0).timestamp()
        ts = [int(op + 60 * k) for k in range(60)]                        # 09:00 to 09:59
        c = [0.60] * 59 + [0.70]
        s = S.Series("XX", ts, c[:], c[:], c[:], c[:], [1000] * 60, 0.50)
        a = S.Analysis.__new__(S.Analysis)
        a.prev_close, a.last, a.vwap = 0.50, 0.70, 0.60
        self.assertTrue(S.early_breakout(s, a))
        a.last = 0.60                                                     # not above the early high
        self.assertFalse(S.early_breakout(s, a))

    def test_paper_result(self):
        plan = {"stop": 0.9, "t1": 1.2, "t2": 1.3}
        self.assertAlmostEqual(S.paper_result(plan, [(0, 1, 1, 1.0), (1, 1.3, 0.89, 1)]), -0.1)
        self.assertAlmostEqual(S.paper_result(plan, [(0, 1, 1, 1.0), (1, 1.35, 1, 1.3), (2, 1.4, 1.25, 1.4)]),
                               0.5 * 0.2 + 0.25 * 0.3 + 0.25 * 0.4)
        self.assertIsNone(S.paper_result({}, [(0, 1, 1, 1.0)] * 3))

    def test_paper_counts_once_a_day(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(None, d)
            rec = {"sym": "XX", "t": NOW, "price": 1.0, "plan": {"stop": 0.9, "t1": 1.2, "t2": 1.3}, "groups": ["calm rise"]}
            book = {}
            for _ in range(2):
                sc.paper_add(book, rec, [(0, 1, 1, 1.0), (1, 1.1, 1, 1.1)])
            self.assertEqual(st.d["paper"]["calm rise"]["n"], 1)

    def test_exits(self):
        self.assertIn("EXIT ALL", self.run_one(kind="STOP")[0].decision[0])
        self.assertIn("EXIT HALF", self.run_one(kind="TRIM")[0].decision[0])

    def test_shown_first_on_telegram(self):
        sent = []
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(None, d)
            n = S.Notifier(sc.cfg, http)
            n.channels = ["telegram"]
            http.post = lambda url, json_body=None, **k: sent.append(json_body["text"])
            al = self.run_one()[0]
            n.send(al)
        self.assertEqual([x.replace("<b>", "").replace("</b>", "") for x in sent[0].split("\n")[:3]], al.decision)


class TestEntryAfterDip(unittest.TestCase):
    """NO BUY, then a dip that holds and a rise back: one ENTER? alert with a plan."""

    def bars(self, after, vol=None):
        path = [0.50] * 20 + [0.50 + 0.01 * i for i in range(1, 11)] + after
        vols = [5_000] * 30 + (vol or [5_000] * (len(after) - 1) + [60_000])
        t0, out, prev = NOW - 60 * 30, [], path[0]
        for i, (p, v) in enumerate(zip(path, vols)):
            out.append((int(t0 + 60 * i), prev, max(prev, p), min(prev, p), p, v)); prev = p
        s = series_from(out, prev=0.45, sym="XX")
        return s, S.analyze(s, 0.45)

    W = {"t": NOW - 60, "level": 0.60, "floor": 0.53}
    GOOD = [0.59, 0.58, 0.57, 0.58, 0.605]

    def verdict(self, after, vol=None):
        return S.find_entry(*self.bars(after, vol), self.W, S.Config())

    def test_rule(self):
        v, plan = self.verdict(self.GOOD)
        self.assertEqual(v, "enter")
        self.assertAlmostEqual(plan.stop, 0.57 * 0.99)
        self.assertTrue(plan.stop < plan.entry < plan.t1 < plan.t2)
        self.assertEqual(self.verdict([0.58, 0.52, 0.55, 0.58, 0.605])[0], "failed")      # lost the skip line
        self.assertEqual(self.verdict([0.60, 0.598, 0.599, 0.60, 0.605])[0], "wait")      # no real dip
        self.assertEqual(self.verdict([0.59, 0.58, 0.57, 0.58, 0.59])[0], "wait")         # not back above yet
        self.assertEqual(self.verdict([0.59, 0.58, 0.57, 0.58, 0.65])[0], "wait")         # too far above: chasing
        self.assertEqual(self.verdict(self.GOOD, [5_000] * 5)[0], "wait")                 # no volume pick-up
        self.assertEqual(self.verdict([0.57, 0.605])[0], "wait")                          # too few bars

    def test_levels(self):
        a = S.Analysis.__new__(S.Analysis)
        for a.last, a.vwap in ((1.0, 0.9), (1.0, 0.5), (1.0, None), (1.0, 1.0)):
            level, floor = S.entry_levels(a, S.Config())
            self.assertTrue(0.8 <= floor < level)

    def go(self, d, bidask=(0.600, 0.605), cat=None, paper=None, tr=None):
        sc, http, st = make_scanner(None, d)
        sc.cfg.upside_only = True
        s, a = self.bars(self.GOOD)
        sc.analysis["XX"] = a
        st.d["entrywatch"] = {"XX": dict(self.W)}
        st.d["paper"] = paper or {}
        if cat:
            st.d["catalysts"]["XX"] = [cat]
        if tr:
            st.d["trades"]["XX"] = tr
        old, S.fetch_bid_ask = S.fetch_bid_ask, lambda *_: bidask
        try:
            al = sc.entry_alert("XX", s, a, "regular", NOW, 0)
        finally:
            S.fetch_bid_ask = old
        if al:
            sc.decide(al, "regular", NOW)
            sc.score_record(al, NOW)
        return sc, st, al

    def test_alert_plan_and_paper_group(self):
        with tempfile.TemporaryDirectory() as d:
            sc, st, al = self.go(d)
            self.assertEqual((al.call, al.groups, len(al.decision)), ("WATCH", [S.ENTRY_GROUP], 3))
            self.assertIn("ENTER?", al.decision[0])
            self.assertIn("Exit: stop", al.decision[2])
            self.assertNotIn("XX", st.d["entrywatch"])                    # one alert, not one per cycle
            self.assertTrue(st.d["trades"]["XX"]["open"])                 # exits follow
            rec = next(iter(st.d["scorecard"].values()))["alerts"][0]
            self.assertEqual((rec["groups"], bool(rec["plan"])), ([S.ENTRY_GROUP], True))

    def test_held_back(self):
        bad = {"kind": "bearish", "w": 3, "title": "Public offering", "src": "SEC", "url": "", "ts": NOW - 60}
        for kw in ({"bidask": (0.5, 0.6)}, {"cat": bad},
                   {"tr": {"open": True, "call": "WATCH", "ts": NOW, "entry": 0.6, "stop": 0.5}}):
            with tempfile.TemporaryDirectory() as d:
                self.assertIsNone(self.go(d, **kw)[2], kw)

    def test_buy_still_locked_until_earned(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.go(d, paper={S.ENTRY_GROUP: {"n": 120, "sum": 6.0, "sq": 0.9}})[2].call, "BUY")
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.go(d, paper={"calm rise": {"n": 120, "sum": 6.0, "sq": 0.9}})[2].call, "WATCH")

    def test_end_to_end_cycle(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(None, d)
            sc.cfg.upside_only, sc.cfg.exit_alerts = True, False
            sc.load_universe()
            rokt = next(a for a in sc.cycle() if a.symbol == "ROKT")
            self.assertEqual(rokt.call, "NO BUY")
            self.assertIn("ROKT", st.d["entrywatch"])
            self.assertRegex(rokt.decision[2], r"above \$.*skip if below \$")
            sc.catalyst_text = lambda sym, now: ("BAD NEWS: offering", True)
            sc.decide(rokt, "regular", NOW)                               # bad news: no price, watch dropped
            self.assertNotIn("above", rokt.decision[2])
            self.assertNotIn("ROKT", st.d["entrywatch"])

    def test_failed_message_is_resent_once(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(None, d)
            n, up, sent = S.Notifier(sc.cfg, http), [False], []
            n.channels, n.outbox = ["telegram"], st.d["outbox"]
            http.post = lambda url, json_body=None, **k: bool(up[0] and (sent.append(json_body["text"]) or True))
            n.send(S.Alert("STOP", "XX", "t", ["x"], [], 5, 0.5))
            n.resend()
            self.assertEqual((len(sent), len(st.d["outbox"])), (0, 1))
            up[0] = True
            n.resend(); n.resend()
            self.assertEqual((len(sent), st.d["outbox"]), (1, []))
            self.assertIn("Delayed", sent[0])
            st.d["outbox"].append({"t": S.time.time() - 7200, "text": "old"})
            n.resend()
            self.assertEqual((len(sent), st.d["outbox"]), (1, []))        # too old to be useful


class TestExpectedLeft(unittest.TestCase):
    """The "expected left" line: how much further stocks already this far up really went."""
    DATA = {"table": {
        "under1|regular|0.2": {"n": 50, "med": 0.06, "p25": 0.02, "p75": 0.17, "hit10": 0.3, "hit20": 0.2,
                               "hit50": 0.05, "below": 0.7,
                               "dec": [0.0, 0.01, 0.02, 0.04, 0.06, 0.09, 0.14, 0.2, 0.33]},
        "all|all|0.5": {"n": 40, "med": 0.15, "p25": 0.05, "p75": 0.35, "hit10": 0.6, "hit20": 0.4,
                        "hit50": 0.18, "below": 0.76, "dec": [0.01, 0.03, 0.06, 0.1, 0.15, 0.2, 0.28, 0.4, 0.6]},
        "1to20|regular|0.5": {"n": 12, "med": 0.9}}}

    def test_bucket_and_fallback(self):
        self.assertIsNone(S.expected_stats(0.15, 0.5, "regular", self.DATA))          # under +20%: no line
        step, st = S.expected_stats(0.35, 0.5, "regular", self.DATA)
        self.assertEqual((step, st["med"]), (0.2, 0.06))                             # +35% → the +20% step
        step, st = S.expected_stats(0.6, 5.0, "regular", self.DATA)
        self.assertEqual((step, st["med"]), (0.5, 0.15))                             # too few cases → broader group

    def test_prob_reach(self):
        dec = self.DATA["table"]["all|all|0.5"]["dec"]
        self.assertAlmostEqual(S.prob_reach(dec, 0.15), 0.5)
        self.assertEqual(S.prob_reach(dec, 0.0), 0.9)
        self.assertEqual(S.prob_reach(dec, 0.9), 0.0)                                # beyond the 90th percentile
        self.assertIsNone(S.prob_reach([], 0.1))                                     # no spread data: no line

    def test_alert_flags_late_entry(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(None, d)
            S._EXPECTED = self.DATA
            try:
                st.d.setdefault("trades", {})["XX"] = {"open": True, "entry": 0.60, "stop": 0.51, "t1": 0.78}
                a = S.Analysis.__new__(S.Analysis)
                a.day_gain, a.prev_close, a.last = 0.25, 0.48, 0.60
                text = " | ".join(sc.expected_lines("XX", a, "regular"))
            finally:
                S._EXPECTED = None
            self.assertIn("Expected left", text)
            self.assertIn("typical +6", text)
            self.assertIn("Target 1 (+30", text)
            self.assertIn("Late entry", text)                                       # +6% left < 15% stop


class NightHttp(FakeHttp):
    """Nasdaq overnight quotes (23/5): watchlist prices + per-stock last trade with tonight's volume."""

    def __init__(self, quotes):
        super().__init__()
        self.quotes = quotes   # sym -> (price, shares tonight, last trade "Dec 7, 2026 1:20 AM ET")
        self.watch_calls = 0

    def get_json(self, url, params=None, headers=None, source="web", timeout=20):
        if "/api/quote/watchlist" in url:
            self.watch_calls += 1
            syms = [x.split("=", 1)[1].split("%7c")[0].upper() for x in url.split("?", 1)[1].split("&")]
            assert len(syms) <= 20
            return {"data": [{"symbol": s, "lastSalePrice": f"${self.quotes[s][0]}", "volume": "9,999,999"}
                             for s in syms if s in self.quotes]}
        if "/api/quote/" in url and url.endswith("/info"):
            sym = url.split("/api/quote/", 1)[1].split("/", 1)[0]
            if sym in self.quotes:
                p, v, ts = self.quotes[sym]
                return {"data": {"primaryData": {"lastSalePrice": f"${p}", "volume": f"{v:,.6f}",
                                                 "lastTradeTimestamp": ts, "bidPrice": "N/A", "askPrice": "N/A"}}}
        return super().get_json(url, params, headers, source, timeout)


class TestOvernight(unittest.TestCase):
    """Nasdaq / NYSE Arca 23/5 trading from Sunday 6 Dec 2026: overnight 21:00–04:00 ET, pause 20:00–21:00."""

    def test_overnight_sessions(self):
        self.assertIsNone(S.session_at(et(2026, 12, 6, 20, 59)))                  # Sunday, before the open
        self.assertEqual(S.session_at(et(2026, 12, 6, 21, 0)), "overnight")       # first night
        self.assertEqual(S.session_at(et(2026, 12, 7, 3, 59)), "overnight")
        self.assertEqual(S.session_at(et(2026, 12, 7, 4, 0)), "premarket")
        self.assertIsNone(S.session_at(et(2026, 12, 7, 20, 30)))                  # maintenance pause
        self.assertEqual(S.session_at(et(2026, 12, 7, 21, 0)), "overnight")
        self.assertIsNone(S.session_at(et(2026, 12, 11, 21, 0)))                  # Friday night: weekend
        self.assertIsNone(S.session_at(et(2026, 12, 12, 2, 0)))                   # Saturday early hours
        self.assertIsNone(S.session_at(et(2026, 12, 24, 21, 0)))                  # Christmas Eve night
        self.assertIsNone(S.session_at(et(2026, 11, 9, 3, 59)))                   # before 23/5 started
        self.assertEqual(S.trade_day(et(2026, 12, 6, 22, 0)).isoformat(), "2026-12-07")

    def test_waits_through_the_pause(self):
        self.assertEqual(S.next_session_start(et(2026, 12, 7, 20, 10)), et(2026, 12, 7, 21, 0))
        self.assertIsNone(S.next_session_start(et(2026, 12, 11, 20, 10)))        # Friday: no night session

    def test_uk_times_follow_both_clock_changes(self):
        winter = S.session_times_uk(S.date(2026, 12, 7))[0]
        self.assertIn("Overnight 02:00–09:00", winter)
        self.assertIn("Premarket 09:00–14:30", winter)
        self.assertIn("Regular 14:30–21:00", winter)
        self.assertIn("After-hours 21:00–01:00", winter)
        gap = S.session_times_uk(S.date(2027, 3, 15))[0]                          # US on summer time, UK not yet
        self.assertIn("Overnight 01:00–08:00", gap)
        self.assertIn("Regular 13:30–20:00", gap)
        summer = S.session_times_uk(S.date(2027, 7, 13))[0]
        self.assertIn("Overnight 02:00–09:00", summer)
        self.assertIn("closed", S.session_times_uk(S.date(2026, 12, 25))[0])

    def make(self, d, quotes, clock):
        sc, http, st = make_scanner(NightHttp(quotes), d, clock=clock)
        sc.cfg.upside_only = True
        sc.load_universe()
        return sc, http, st

    def test_overnight_mover_is_watch_only(self):
        tonight = "Dec 7, 2026 1:20 AM ET"
        quotes = {"ROKT": ("0.55", 120_000.5, tonight),             # +37.5% vs the $0.40 close, $66K traded
                  "FLAT": ("0.56", 50_000, tonight),                # +2%: nothing
                  "DOWN": ("1.10", 80_000, "Dec 4, 2026 7:59 PM ET")}  # quote from Friday: stale, not tonight
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d, quotes, et(2026, 12, 7, 1, 30))
            alerts = sc.cycle()
            self.assertEqual([(a.kind, a.symbol) for a in alerts], [("OVERNIGHT", "ROKT")])
            a = alerts[0]
            self.assertEqual(a.call, "WATCH")
            self.assertTrue(a.decision[0].startswith("👀 WATCH: ROKT at $0.5500"))
            self.assertIn("09:00 UK (04:00 ET)", a.decision[2])
            self.assertIn("+38% vs the $0.4000 close", " ".join(a.lines))
            self.assertNotIn("ROKT", st.d.get("trades", {}))                     # no buy plan overnight
            self.assertGreaterEqual(http.watch_calls, 1)
            self.assertTrue(any("OVERNIGHT MOVER" in str(b) for _, b, _, _ in http.sent))
            self.assertEqual(sc.cycle(), [])                                      # not repeated

    def test_thin_overnight_trade_is_ignored(self):
        quotes = {"ROKT": ("0.55", 10, "Dec 7, 2026 1:20 AM ET")}             # 10 shares = $5.50
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d, quotes, et(2026, 12, 7, 1, 30))
            self.assertEqual(sc.cycle(), [])

    def test_nasdaq_time_parsed(self):
        self.assertEqual(S.parse_nasdaq_time("Dec 6, 2026 9:14 PM ET"), et(2026, 12, 6, 21, 14))
        self.assertIsNone(S.parse_nasdaq_time("N/A"))


class FilingsHttp(FakeHttp):
    """FakeHttp plus SEC EDGAR's per-company submissions file."""

    def __init__(self, forms=(), up=True):
        super().__init__()
        self.forms, self.up, self.sub_calls = list(forms), up, 0

    def get_json(self, url, params=None, headers=None, source="web", timeout=20):
        if "data.sec.gov/submissions/" in url:
            self.sub_calls += 1
            if not self.up:
                return None
            f = [("8-K", "2026-11-09", "1.01,9.01")] + self.forms + [("10-Q", "2026-08-12", "")]
            return {"filings": {"recent": {"form": [x[0] for x in f], "filingDate": [x[1] for x in f],
                                           "items": [x[2] for x in f],
                                           "accessionNumber": [f"0001111111-26-00000{i}" for i in range(len(f))],
                                           "primaryDocument": ["doc.htm"] * len(f)}}}
        return super().get_json(url, params, headers, source, timeout)


class TestConfirmedNews(unittest.TestCase):
    """A separate list for movers whose catalyst is real: the company's own filing / press release,
    strong news, and no share sale or reverse split behind it (pump-and-dump signs)."""

    def run_cycle(self, http):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(http, d)
            sc.cfg.upside_only, sc.cfg.exit_alerts = True, False
            sc.load_universe()
            alerts = sc.cycle()
            again = sc.cycle()
            return alerts, again, http, st

    def test_real_fda_news_goes_on_the_list(self):
        alerts, again, http, st = self.run_cycle(FilingsHttp())
        conf = [a for a in alerts if a.kind == "CONFIRMED"]
        self.assertEqual([a.symbol for a in conf], ["ROKT"])
        text = " ".join(conf[0].lines)
        self.assertIn("FDA Approval", text)
        self.assertIn("GlobeNewswire, the company's own press release", text)
        self.assertIn("no share sale in 30 days", text)
        self.assertEqual(conf[0].call, "WATCH")
        self.assertIn("ROKT", st.d["confirmed"]["2026-11-09"])
        sent = " ".join(str(b) for _, b, _, _ in http.sent)
        self.assertIn("CONFIRMED-NEWS LIST", sent)
        self.assertIn("1 stock with real, checked news", sent)
        self.assertFalse([a for a in again if a.kind == "CONFIRMED"])          # once per stock per day
        self.assertEqual(http.sub_calls, 1)                                     # SEC history cached for the day
        self.assertTrue(any(a.kind in ("PARABOLIC", "BLACKSWAN") and a.symbol == "ROKT" for a in alerts))  # main alert too

    def test_recent_share_sale_keeps_it_off(self):
        alerts, *_ = self.run_cycle(FilingsHttp([("424B5", "2026-10-28", "")]))
        self.assertFalse([a for a in alerts if a.kind == "CONFIRMED"])
        alerts, *_ = self.run_cycle(FilingsHttp([("8-K", "2026-11-02", "3.02,9.01")]))
        self.assertFalse([a for a in alerts if a.kind == "CONFIRMED"])

    def test_old_share_sale_is_fine(self):
        alerts, *_ = self.run_cycle(FilingsHttp([("424B5", "2026-09-01", "")]))
        self.assertEqual([a.symbol for a in alerts if a.kind == "CONFIRMED"], ["ROKT"])

    def test_sec_history_unavailable_means_not_confirmed(self):
        alerts, *_ = self.run_cycle(FilingsHttp(up=False))
        self.assertFalse([a for a in alerts if a.kind == "CONFIRMED"])

    def test_pump_flags(self):
        day = S.date(2026, 11, 9)
        self.assertEqual(S.pump_flags([], [], day), [])
        self.assertIsNone(S.pump_flags(None, [], day))
        self.assertIn("reverse split", S.pump_flags([], [{"d": "2026-10-01", "ratio": "1:20", "factor": 20.0}], day)[0])
        self.assertEqual(S.pump_flags([], [{"d": "2026-06-01", "ratio": "1:20", "factor": 20.0}], day), [])
        self.assertEqual(S.pump_flags([], [{"d": "2026-10-01", "ratio": "2:1", "factor": 0.5}], day), [])
        self.assertIn("S-1", S.pump_flags([{"form": "S-1", "date": "2026-11-01", "items": ""}], [], day)[0])

    def test_hype_headline_is_not_confirmed(self):
        cats = {"ROKT": [{"kind": "bullish", "w": 2, "title": "Rocket Bio pivots to AI", "src": "GlobeNewswire",
                          "url": "", "ts": NOW - 600}]}
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(FilingsHttp(), d)
            sc.load_universe()
            st.d["catalysts"] = cats
            self.assertIsNone(sc.confirmed_catalyst("ROKT", NOW)[0])
            cats["ROKT"][0].update(w=4, src="Yahoo News")                     # strong, but not the company's own
            self.assertIsNone(sc.confirmed_catalyst("ROKT", NOW)[0])
            cats["ROKT"][0].update(src="SEC")
            self.assertIsNotNone(sc.confirmed_catalyst("ROKT", NOW)[0])


class ExplainHttp(FilingsHttp):
    """Adds the stock's own headline feeds and a 6-K press-release exhibit."""

    def get_json(self, url, params=None, headers=None, source="web", timeout=20):
        if "articlebysymbol" in url:
            return {"data": {"rows": [
                {"created": "Nov 9, 2026", "publisher": "GlobeNewswire", "url": "/press/x",
                 "title": "Rocket Bio Announces FDA Approval of RB-101 for Rare Disease"},
                {"created": "Nov 8, 2026", "publisher": "The Motley Fool", "url": "/y",
                 "title": "Is Invesco QQQ a Buy After the Tech Sell-Off?"}]}}
        if url.endswith("/index.json"):
            return {"directory": {"item": [{"name": "rokt-8k.htm"}, {"name": "ex99-1.htm"}]}}
        return super().get_json(url, params, headers, source, timeout)

    def get_text(self, url, params=None, headers=None, source="web", timeout=20):
        if url.endswith("/ex99-1.htm"):
            return ("<html><b>Exhibit 99.1</b><p>Rocket Bio Signs $40 Million Supply Contract with Major Hospital "
                    "Network</p><p>BOSTON, Nov. 09, 2026 (GLOBE NEWSWIRE) -- Rocket Bio today...</p></html>")
        if "feeds.finance.yahoo.com" in url:
            return NEWS_RSS
        return super().get_text(url, params, headers, source, timeout)


class TestWhatIsBehindIt(unittest.TestCase):
    """Every upside alert says what the catalyst is: the stock's own news, its SEC filings, pump signs."""

    def test_alert_names_the_catalyst(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(ExplainHttp(), d)
            sc.cfg.upside_only, sc.cfg.exit_alerts = True, False
            sc.load_universe()
            alerts = sc.cycle()
            main = next(a for a in alerts if a.symbol == "ROKT" and a.kind in ("PARABOLIC", "BLACKSWAN"))
            text = " | ".join(main.lines)
            self.assertIn("📰 News since Thu 05 Nov: Rocket Bio Announces FDA Approval", text)
            self.assertNotIn("Invesco", text)                                        # not about this company
            self.assertIn("8-K 09 Nov: Rocket Bio Signs $40 Million Supply Contract", text)
            self.assertIn("✅ Pump signs: none", text)
            self.assertIn("FDA", main.decision[1])

    def test_release_headline_and_company_filter(self):
        self.assertEqual(S.release_headline("EX-99.1 2 x.htm PRESS RELEASE DATED DECEMBER 4, 2026 Exhibit 99.1 "
                                            "Ohmyswift Limited Completes Name Change "
                                            "SINGAPORE, Dec. 04, 2026 (GLOBE NEWSWIRE) -- text"),
                         "Ohmyswift Limited Completes Name Change")
        self.assertEqual(S.release_headline("PROXY STATEMENT AND NOTICE OF EXTRAORDINARY MEETING Exhibit 99.1 Top Wealth"),
                         "Proxy statement and notice of extraordinary meeting")
        self.assertTrue(S.about_company("707 Cayman Holdings (Nasdaq: JEM) and Lingcrest sign MOU", "JEM", "707 Cayman Holdings Limited"))
        self.assertFalse(S.about_company("Is Invesco QQQ a Buy?", "NTH", "Nth Cycle Holdings Inc."))
        self.assertTrue(S.about_company("Nth Cycle wins DOE grant", "NTH", "Nth Cycle Holdings Inc."))
        self.assertTrue(S.about_company("Ohmyswift Limited Completes Name Change", "OMH", "Ohmyhome Limited Class A"))
        self.assertFalse(S.about_company("Ohio stocks rally", "OMH", "Ohmyhome Limited Class A"))
        self.assertEqual(S.form_words("8-K", "1.01,9.01"), "Material agreement")
        self.assertEqual(S.form_words("424B5"), "share sale prospectus")
        self.assertEqual(S.trading_days_back(S.date(2026, 12, 7), 2), S.date(2026, 12, 3))


class AskHttp(ExplainHttp):
    """Telegram messages to the bot + a live Nasdaq quote for any ticker."""

    def __init__(self, texts, chat="C"):
        super().__init__()
        self.updates = [{"update_id": 100 + i, "message": {"chat": {"id": chat}, "text": t, "date": int(NOW) - 30}}
                        for i, t in enumerate(texts)]
        self.offsets = []

    def get_json(self, url, params=None, headers=None, source="web", timeout=20):
        if url.endswith("/getUpdates"):
            self.offsets.append(params.get("offset"))
            return {"ok": True, "result": [u for u in self.updates if u["update_id"] >= (params.get("offset") or 0)]}
        if url.endswith("/ROKT/info"):
            return {"data": {"companyName": "Rocket Bio Inc. Common Stock", "exchange": "NASDAQ-CM",
                             "marketStatus": "Pre-Market",
                             "primaryData": {"lastSalePrice": "$1.01", "netChange": "+0.61", "volume": "3,000,000",
                                             "lastTradeTimestamp": "Nov 9, 2026 8:29 AM ET"},
                             "secondaryData": {"lastSalePrice": "$0.40",
                                               "lastTradeTimestamp": "Closed at Nov 6, 2026 4:00 PM ET"}}}
        return super().get_json(url, params, headers, source, timeout)


class TestTrendingQuestion(unittest.TestCase):
    """Ask the bot in general what is trending up: it ranks the strongest live up-trends, WATCH only."""

    def make(self, d, texts):
        sc, http, st = make_scanner(AskHttp(texts), d)
        sc.cfg.commands = True
        sc.load_universe()
        return sc, http, st

    def test_question_shapes(self):
        for t in ("what's trending up?", "top movers under $1", "what should I buy today", "any stocks going up",
                  "best picks 1-20", "which penny stocks are rising"):
            self.assertTrue(S.is_trend_question(t), t)
        for t in ("why BFLR", "whats happening with bflr", "list"):
            self.assertFalse(S.is_trend_question(t), t)
        self.assertEqual(S.ask_range("top movers under $1"), (0.0, 1.0))
        self.assertEqual(S.ask_range("what to buy $1 to $20"), (1.0, 20.0))
        self.assertEqual(S.ask_range("trending between 2 and 10"), (2.0, 10.0))
        self.assertEqual(S.ask_range("penny stocks going up"), (0.0, 1.0))
        self.assertEqual(S.ask_range("under 50c"), (0.0, 0.5))
        self.assertEqual(S.ask_range("over $5"), (5.0, 20.0))
        self.assertIsNone(S.ask_range("what's trending?"))
        self.assertEqual(S.explicit_tickers("should I buy BFLR?"), ["BFLR"])
        self.assertEqual(S.explicit_tickers("WHAT IS TRENDING"), [])

    def test_trending_list(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d, ["what's trending up under $1?"])
            self.assertEqual(sc.poll_commands(NOW), 1)
            sent = " ".join(str(b) for _, b, _, _ in http.sent if b)
            self.assertIn("TRENDING UP", sent)
            self.assertIn("1. ROKT", sent)
            self.assertIn("✅ REAL NEWS", sent)
            self.assertIn("If you enter: stop", sent)
            self.assertIn("No BUY", sent)
            self.assertNotIn("FLAT", sent.split("TRENDING UP", 1)[1])          # flat stock is not trending

    def test_early_runners(self):
        self.assertTrue(S.is_early_question("some thing that could go above 100% but still very early"))
        self.assertIsNone(S.ask_range("could go above 100% but still very early"))     # 100% is not a price
        self.assertEqual(S.ask_range("early movers under $1"), (0.0, 1.0))
        table = {"table": {"under1|extended|0.2": {"n": 400}, "under1|extended|1": {"n": 40},
                           "under1|extended|0.3": {"n": 200}}}
        p, n, grp = S.double_odds(0.25, 0.5, "premarket", table)
        self.assertEqual((round(p, 2), n), (0.1, 400))
        self.assertIn("~1 in 10", S.odds_text((p, n, grp)))
        self.assertIsNone(S.double_odds(0.1, 0.5, "premarket", table))                  # under +20%: no call
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d, ["some thing that could go above 100% but still very early"])
            self.assertEqual(sc.poll_commands(NOW), 1)
            sent = " ".join(str(b) for _, b, _, _ in http.sent if b)
            self.assertIn("EARLY RUNNERS", sent)
            self.assertNotIn("1. ROKT", sent)              # already +150%: too late to be early
            self.assertIn("Nothing early right now", sent)

    def test_early_runner_is_listed(self):
        bars, t, price = [], et(2026, 11, 9, 4, 0), 0.55
        while t <= NOW:                                   # a steady climb to +30%, at its high
            p = 0.55 * (1 + 0.30 * (t - et(2026, 11, 9, 4, 0)) / (NOW - et(2026, 11, 9, 4, 0)))
            bars.append((int(t), price, p * 1.001, price * 0.999, p, 20_000))
            price, t = p, t + 60
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d, ["early movers under $1 that could double"])
            http.charts["FLAT"] = chart_json("FLAT", 0.55, bars)
            self.assertEqual(sc.poll_commands(NOW), 1)
            sent = " ".join(str(b) for _, b, _, _ in http.sent if b)
            self.assertIn("1. FLAT", sent)
            self.assertIn("Odds of a +100% day from here", sent)
            self.assertIn("100%+ day score", sent)
            self.assertNotIn("ROKT", sent.split("EARLY RUNNERS", 1)[1].split("Why +20%")[0])

    def test_ticker_inside_a_buy_question(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d, ["should i buy rokt"])
            self.assertEqual(sc.poll_commands(NOW), 1)
            sent = " ".join(str(b) for _, b, _, _ in http.sent if b)
            self.assertIn("CHECK: ROKT", sent)
            self.assertNotIn("TRENDING UP", sent)


class TestAskTheBot(unittest.TestCase):
    """Send the bot a ticker any time (alert or not) and get what is behind the move."""

    def make(self, d, http):
        sc, http, st = make_scanner(http, d)
        sc.cfg.commands = True
        sc.load_universe()
        return sc, http, st

    def test_ticker_gets_a_report(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d, AskHttp(["why rokt", "help"]))
            self.assertEqual(sc.poll_commands(NOW), 2)
            sent = " ".join(str(b) for _, b, _, _ in http.sent if b)
            self.assertIn("CHECK: ROKT", sent)
            self.assertIn("+152% vs the last close $0.4000", sent)
            self.assertIn("Rocket Bio Announces FDA Approval", sent)
            self.assertIn("✅ REAL NEWS", sent)
            self.assertIn("Send a ticker to check it", sent)
            self.assertEqual(st.d["tg_offset"], 102)
            n = len(http.sent)
            self.assertEqual(sc.poll_commands(NOW), 0)                           # each message answered once
            self.assertEqual(len(http.sent), n)

    def test_other_chats_are_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d, AskHttp(["ROKT"], chat="someone-else"))
            self.assertEqual(sc.poll_commands(NOW), 0)
            self.assertFalse(http.sent)

    def test_off_by_default(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = make_scanner(AskHttp(["ROKT"]), d)
            self.assertEqual(sc.poll_commands(NOW), 0)
            self.assertEqual(http.offsets, [])

    def test_ticker_forms(self):
        for text in ("BFLR", "why BFLR", "$bflr?", "/check BFLR", "news: BFLR"):
            m = S.TICKER_ASK.fullmatch(text)
            self.assertTrue(m and m.group(1).upper() == "BFLR", text)
        self.assertIsNone(S.TICKER_ASK.fullmatch("what is going on with the market today"))

    def test_free_form_questions(self):
        cases = {"BFLR": "BFLR", "why BFLR": "BFLR", "$bflr?": "BFLR", "whats happening with bflr": "BFLR",
                 "Why is BFLR moving?": "BFLR", "any news on bflr today": "BFLR", "/check BFLR": "BFLR",
                 "under $1 check BFLR": "BFLR", "BFLR news?": "BFLR", "is ROKT running": "ROKT"}
        for text, want in cases.items():
            self.assertEqual(S.ask_tickers(text)[:1], [want], text)
        self.assertEqual(S.ask_tickers("what is happening"), [])

    def test_unknown_word_then_real_ticker(self):
        with tempfile.TemporaryDirectory() as d:
            sc, http, st = self.make(d, AskHttp(["hows rokt doing"]))
            self.assertEqual(sc.poll_commands(NOW), 1)
            sent = " ".join(str(b) for _, b, _, _ in http.sent if b)
            self.assertIn("CHECK: ROKT", sent)
