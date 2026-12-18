"""Offline tests for the Trading 212 auto-trader against a simulated account.  Run:  python -m unittest -v"""
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import t212 as T  # noqa: E402

T.time.sleep = lambda s: None   # no real waiting in tests
NY = T.NY
NOON = datetime(2026, 12, 9, 12, 0, tzinfo=NY).timestamp()


class FakeApi:
    """A tiny Trading 212: limit buys rest until fill(), market orders fill at once, stops rest."""
    def __init__(self, held=0.0):
        self.orders, self.pos, self.calls, self.next_id = {}, {"ABCD_US_EQ": held}, [], 1
        self.unclear_next = False

    def _new(self, **o):
        if self.unclear_next:
            self.unclear_next = False
            if o["type"] != "STOP":
                self.pos[o["ticker"]] = self.pos.get(o["ticker"], 0) + o["quantity"]  # it did go through
            raise T.OrderUnclear("timeout")
        o["id"] = self.next_id
        self.next_id += 1
        self.calls.append(o)
        if o["type"] == "MARKET":
            self.pos[o["ticker"]] = self.pos.get(o["ticker"], 0) + o["quantity"]
        else:
            self.orders[o["id"]] = o
        return {"id": o["id"]}

    def summary(self):
        return {"currency": "GBP"}

    def instruments(self):
        return [{"ticker": "ABCD_US_EQ", "shortName": "ABCD", "type": "STOCK", "maxOpenQuantity": 1e6},
                {"ticker": "ABCDl_EQ", "shortName": "ABCD", "type": "STOCK"}]

    def positions(self, ticker=None):
        if ticker is None:
            return [p for t in self.pos for p in self.positions(t)]
        q = self.pos.get(ticker, 0)
        reserved = sum(-o["quantity"] for o in self.orders.values() if o["ticker"] == ticker and o["quantity"] < 0)
        return [{"instrument": {"ticker": ticker}, "quantity": q, "quantityAvailableForTrading": q - reserved}] if q else []

    def active_orders(self):
        return [dict(o, side="BUY" if o["quantity"] > 0 else "SELL") for o in self.orders.values()]

    def limit(self, ticker, qty, price):
        return self._new(type="LIMIT", ticker=ticker, quantity=qty, price=price)

    def market(self, ticker, qty, extended=False):
        return self._new(type="MARKET", ticker=ticker, quantity=qty, extended=extended)

    def stop(self, ticker, qty, price):
        return self._new(type="STOP", ticker=ticker, quantity=qty, price=price)

    def cancel(self, oid):
        self.orders.pop(oid, None)
        return True

    def fill(self, oid, part=1.0):
        o = self.orders.pop(oid)
        self.pos[o["ticker"]] = self.pos.get(o["ticker"], 0) + o["quantity"] * part

    def stops(self):
        return [o for o in self.orders.values() if o["type"] == "STOP"]


def alert(kind, call="", price=0.40, sym="ABCD"):
    return SimpleNamespace(kind=kind, call=call, symbol=sym, price=price)


PLAN = {"open": True, "entry": 0.40, "stop": 0.37, "t1": 0.46, "t2": 0.49}


class Base(unittest.TestCase):
    env = {"T212_ENABLED": "on"}

    def make(self, held=0.0, **env):
        self.api = FakeApi(held)
        self.now = [NOON]
        self.notes = []
        self.t = T.Trader(env={**self.env, **env}, api=self.api, notify=self.notes.append, state={},
                          fx_fetch=lambda cur: 1.25, clock=lambda: self.now[0])
        return self.t

    def buy(self):
        return self.t.on_alert(alert("BUY", "BUY"), dict(PLAN), "regular")


class TestBuying(Base):
    def test_off_by_default(self):
        t = T.Trader(env={}, api=FakeApi())
        self.assertFalse(t.enabled)
        self.assertEqual(t.on_alert(alert("BUY", "BUY"), PLAN, "regular"), [])

    def test_practice_by_default(self):
        self.assertEqual(T.Trader(env={"T212_ENABLED": "on", "T212_API_KEY": "k", "T212_API_SECRET": "s"}).api.base,
                         "https://demo.trading212.com")

    def test_missing_keys_turns_off(self):
        self.assertFalse(T.Trader(env={"T212_ENABLED": "on"}).enabled)

    def test_buy_sizes_limit_order(self):
        self.make()
        lines = self.buy()
        o = self.api.calls[0]
        self.assertEqual((o["type"], o["ticker"], o["price"]), ("LIMIT", "ABCD_US_EQ", 0.404))
        self.assertEqual(o["quantity"], 154)            # £50 × 1.25 / $0.404
        self.assertIn("limit buy 154 shares", lines[0])
        self.assertIn("practice", lines[0])

    def test_watch_ignored_unless_asked(self):
        self.make()
        self.assertEqual(self.t.on_alert(alert("PARABOLIC", "WATCH"), dict(PLAN), "regular"), [])
        self.make(T212_SIGNALS="BUY,WATCH,ENTER")
        self.t.on_alert(alert("PARABOLIC", "WATCH"), dict(PLAN), "regular")
        self.assertEqual(len(self.api.calls), 1)

    def test_live_blocks_unproven_signals(self):
        t = T.Trader(env={"T212_ENABLED": "on", "T212_MODE": "live", "T212_SIGNALS": "BUY,WATCH"}, api=FakeApi())
        self.assertEqual(t.signals, {"BUY"})
        self.assertEqual(t.label, "REAL MONEY")

    def test_no_buy_outside_regular_hours(self):
        self.make()
        lines = self.t.on_alert(alert("BUY", "BUY"), dict(PLAN), "premarket")
        self.assertEqual(self.api.calls, [])
        self.assertIn("regular US hours", lines[0])

    def test_not_on_t212(self):
        self.make()
        lines = self.t.on_alert(alert("BUY", "BUY", sym="ZZZZ"), dict(PLAN), "regular")
        self.assertIn("isn't available", lines[0])

    def test_daily_and_open_caps(self):
        self.make(T212_MAX_OPEN="1")
        self.buy()
        self.t.book["pos"]["OTHER"] = self.t.book["pos"].pop("ABCD")
        self.assertIn("positions open", self.buy()[0])
        self.make(T212_MAX_TRADES="1")
        self.buy()
        self.t.book["pos"].clear()
        self.assertIn("daily limit", self.buy()[0])

    def test_no_double_buy_same_stock(self):
        self.make()
        self.buy()
        self.assertEqual(self.buy(), [])
        self.assertEqual(len(self.api.calls), 1)

    def test_too_expensive_for_budget(self):
        self.make(T212_PER_TRADE="1")
        self.assertIn("less than one share", self.t.on_alert(alert("BUY", "BUY", price=5.0),
                                                              {**PLAN, "stop": 4.5}, "regular")[0])


class TestLifecycle(Base):
    def test_fill_then_stop_then_take_profit_then_exit(self):
        self.make(held=100, T212_CLOSE_MINE="off")   # you own 100 ABCD yourself; with CLOSE_MINE off never sold
        self.buy()
        self.api.fill(1)
        self.t.tick("regular")
        stop = self.api.stops()[0]
        self.assertEqual((stop["quantity"], stop["price"]), (-154, 0.376))   # never wider than 6%
        self.assertIn("bought 154 ABCD", self.notes[-1])
        lines = self.t.on_alert(alert("TRIM"), {**PLAN, "stop": 0.40}, "regular")
        self.assertIn("sold 77 shares", lines[0])
        self.assertEqual(self.api.pos["ABCD_US_EQ"], 177)
        stop = self.api.stops()[0]
        self.assertEqual((stop["quantity"], stop["price"]), (-77, 0.40))   # rest protected at breakeven
        lines = self.t.on_alert(alert("SELL"), {**PLAN, "stop": 0.40}, "regular")
        self.assertIn("sold 77 shares", lines[0])
        self.assertEqual(self.api.pos["ABCD_US_EQ"], 100)   # your own 100 untouched
        self.assertEqual(self.api.stops(), [])
        self.assertEqual(self.t.book["pos"], {})

    def test_unfilled_buy_cancelled_after_timeout(self):
        self.make()
        self.buy()
        self.now[0] += 6 * 60
        self.t.tick("regular")
        self.assertEqual(self.api.orders, {})
        self.assertEqual(self.t.book["pos"], {})
        self.assertIn("wasn't filled", self.notes[-1])

    def test_exit_before_fill_cancels_buy(self):
        self.make()
        self.buy()
        lines = self.t.on_alert(alert("STOP"), PLAN, "regular")
        self.assertIn("unfilled buy cancelled", lines[0])
        self.assertEqual(self.api.orders, {})

    def test_partial_fill_after_exit_is_sold(self):
        self.make()
        self.buy()
        self.api.fill(1, part=0.5)
        self.t.on_alert(alert("EXIT"), PLAN, "regular")
        self.t.tick("regular")
        self.assertEqual(self.api.pos["ABCD_US_EQ"], 0)

    def test_stop_filled_on_t212(self):
        self.make()
        self.buy()
        self.api.fill(1)
        self.t.tick("regular")
        self.api.fill(self.api.stops()[0]["id"])     # Trading 212 sold it at the stop
        self.t.tick("regular")
        self.assertEqual(self.t.book["pos"], {})
        self.assertIn("position is gone", self.notes[-1])

    def test_unclear_buy_is_never_resent(self):
        self.make()
        self.api.unclear_next = True
        lines = self.buy()
        self.assertIn("NOT resending", lines[0])
        self.assertEqual(self.buy(), [])             # a second BUY alert does not buy again
        self.t.tick("regular")                       # the order did go through → found and protected
        self.assertEqual(self.t.book["pos"]["ABCD"]["status"], "filled")
        self.assertEqual(len(self.api.stops()), 1)

    def test_flat_by_close(self):
        self.make()
        self.buy()
        self.api.fill(1)
        self.t.tick("regular")
        self.now[0] = datetime(2026, 12, 9, 15, 56, tzinfo=NY).timestamp()
        self.t.tick("regular")
        self.assertEqual(self.api.pos["ABCD_US_EQ"], 0)
        self.assertIn("closing time", self.notes[-1])

    def test_stop_replaced_if_missing(self):
        self.make()
        self.buy()
        self.api.fill(1)
        self.t.tick("regular")
        self.api.orders.clear()          # e.g. you cancelled it in the app
        self.t.tick("regular")
        self.assertEqual(len(self.api.stops()), 1)


class TestScannerHook(unittest.TestCase):
    def test_alert_gets_bot_line_and_errors_never_block(self):
        import os
        os.environ.setdefault("UPSIDE_ONLY", "off")
        import scanner as S
        cfg = S.Config()
        n = S.Notifier(cfg, S.Http())
        n.state = SimpleNamespace(d={"trades": {"ABCD": dict(PLAN)}})
        n.trader = SimpleNamespace(enabled=True, on_alert=lambda a, plan, s: [f"🤖 got {plan['stop']}"])
        a = S.Alert("BUY", "ABCD", "x", ["line"])
        n.send(a)
        self.assertIn("🤖 got 0.37", a.lines)

        def boom(*_):
            raise RuntimeError("api down")
        n.trader = SimpleNamespace(enabled=True, on_alert=boom)
        n.send(S.Alert("BUY", "ABCD", "x", ["line"]))   # no exception


class GuardApi(FakeApi):
    """Your own holdings: positions carry price, pies and an open date."""
    def __init__(self):
        super().__init__()
        self.pos = {"AUID_US_EQ": 1790.678, "ROCK_US_EQ": 600.0, "PIE_US_EQ": 10.0, "NEW_US_EQ": 50.0}
        self.price = {"AUID_US_EQ": 0.51, "ROCK_US_EQ": 0.28, "PIE_US_EQ": 5.0, "NEW_US_EQ": 1.0}
        self.pies = {"PIE_US_EQ": 10.0}
        self.opened = {"NEW_US_EQ": "2026-12-09T10:00:00Z"}

    def positions(self, ticker=None):
        out = []
        for t, q in self.pos.items():
            if ticker and t != ticker or not q:
                continue
            reserved = sum(-o["quantity"] for o in self.orders.values() if o["ticker"] == t and o["quantity"] < 0)
            out.append({"instrument": {"ticker": t}, "quantity": q, "quantityAvailableForTrading": q - reserved,
                        "quantityInPies": self.pies.get(t, 0), "currentPrice": self.price[t],
                        "createdAt": self.opened.get(t, "2026-11-01T10:00:00Z")})
        return out


class TestGuard(Base):
    def make_guard(self, **env):
        self.api = GuardApi()
        self.now = [NOON]
        self.notes = []
        self.t = T.Trader(env={"T212_GUARD": "on", "T212_GUARD_PCT": "0.15", "T212_PEAK_DROP": "0.07",
                               "T212_SLIDE": "0.12", **env}, api=self.api, notify=self.notes.append, state={},
                          fx_fetch=lambda cur: 1.25, clock=lambda: self.now[0])

    def pass_(self, minutes=11):
        self.now[0] += minutes * 60
        self.t.tick("regular")

    def test_guard_alone_does_not_trade(self):
        self.make_guard()
        self.assertFalse(self.t.enabled)
        self.assertEqual(self.t.on_alert(alert("BUY", "BUY"), dict(PLAN), "regular"), [])

    def test_places_trailing_stops_on_holdings(self):
        self.make_guard()
        self.t.tick("regular")
        stops = {o["ticker"]: o for o in self.api.stops()}
        self.assertEqual(set(stops), {"AUID_US_EQ", "ROCK_US_EQ"})     # not pie shares, not bought today
        self.assertEqual((stops["AUID_US_EQ"]["quantity"], stops["AUID_US_EQ"]["price"]), (-1790.678, 0.4335))
        self.assertIn("15% trailing stop placed on 2", self.notes[-1])

    def test_stop_rises_with_new_high_never_falls(self):
        self.make_guard()
        self.t.tick("regular")
        self.api.price["AUID_US_EQ"] = 0.60
        self.pass_()
        self.assertEqual({o["ticker"]: o["price"] for o in self.api.stops()}["AUID_US_EQ"], 0.51)
        self.assertIn("stop raised", self.notes[-1])
        self.api.price["AUID_US_EQ"] = 0.55
        self.pass_()
        self.assertEqual({o["ticker"]: o["price"] for o in self.api.stops()}["AUID_US_EQ"], 0.51)
        self.assertEqual(len(self.api.stops()), 2)                     # old stops cancelled, no duplicates

    def test_only_checks_every_10_minutes(self):
        self.make_guard()
        self.t.tick("regular")
        n = len(self.api.calls)
        self.api.price["AUID_US_EQ"] = 0.9
        self.pass_(minutes=2)
        self.assertEqual(len(self.api.calls), n)

    def test_replaced_if_you_cancel_it(self):
        self.make_guard()
        self.t.tick("regular")
        self.api.orders.clear()
        self.pass_()
        self.assertEqual(len(self.api.stops()), 2)

    def test_skip_list(self):
        self.make_guard(T212_GUARD_SKIP="auid")
        self.t.tick("regular")
        self.assertEqual({o["ticker"] for o in self.api.stops()}, {"ROCK_US_EQ"})

    def test_reports_stop_sale(self):
        self.make_guard()
        self.t.tick("regular")
        self.api.fill([o for o in self.api.stops() if o["ticker"] == "ROCK_US_EQ"][0]["id"])
        self.pass_()
        self.assertIn("ROCK sold by its stop", " ".join(self.notes))

    def test_warn_mode_places_nothing(self):
        self.make_guard(T212_GUARD="warn")
        self.t.tick("regular")
        self.api.price["ROCK_US_EQ"] = 0.20
        self.pass_()
        self.assertEqual(self.api.stops(), [])
        self.assertIn("would sell: ROCK", self.notes[-1])

    def test_bot_positions_left_alone(self):
        self.make_guard(T212_ENABLED="on")
        self.api.pos["ABCD_US_EQ"] = 0
        self.api.price["ABCD_US_EQ"] = 0.40
        self.t.on_alert(alert("BUY", "BUY"), dict(PLAN), "regular")
        self.api.fill(1)
        self.api.opened["ABCD_US_EQ"] = "2026-11-01T10:00:00Z"
        self.t.tick("regular")
        guard_tickers = [o["ticker"] for o in self.api.stops()]
        self.assertEqual(guard_tickers.count("ABCD_US_EQ"), 1)          # only the bot's own stop


class TestYourHoldings(TestGuard):
    """The co-trader selling YOUR shares: alerts, SEC, peaks, slides, Telegram."""
    def sells(self, ticker):
        return [o for o in self.api.calls if o["type"] == "MARKET" and o["ticker"] == ticker and o["quantity"] < 0]

    def test_sell_alert_sells_your_shares_after_cancelling_the_guard_stop(self):
        self.make_guard(T212_ENABLED="on")
        self.t.tick("regular")
        lines = self.t.on_alert(alert("SELL", sym="AUID"), None, "regular")
        self.assertEqual([o["quantity"] for o in self.sells("AUID_US_EQ")], [-1790.678])
        self.assertNotIn("AUID_US_EQ", [o["ticker"] for o in self.api.stops()])
        self.assertIn("sold 1790.68 of YOUR AUID", lines[-1])
        self.assertNotIn("AUID_US_EQ", self.t.book["guard"])

    def test_take_profit_sells_half_and_guard_reprotects_the_rest(self):
        self.make_guard(T212_ENABLED="on")
        self.t.tick("regular")
        self.t.on_alert(alert("TRIM", sym="AUID"), None, "afterhours")
        o = self.sells("AUID_US_EQ")[0]
        self.assertEqual((o["quantity"], o["extended"]), (-895, True))
        self.pass_(1)
        left = [s["quantity"] for s in self.api.stops() if s["ticker"] == "AUID_US_EQ"]
        self.assertEqual(len(left), 1)
        self.assertAlmostEqual(left[0], -895.678)

    def test_never_pies_skip_list_closed_market_or_switched_off(self):
        self.make_guard(T212_ENABLED="on", T212_GUARD_SKIP="ROCK")
        self.assertEqual(self.t.on_alert(alert("SELL", sym="PIE"), None, "regular"), [])
        self.assertEqual(self.t.on_alert(alert("SELL", sym="ROCK"), None, "regular"), [])
        self.assertIn("NOT sold", self.t.on_alert(alert("SELL", sym="AUID"), None, None)[0])
        self.make_guard(T212_ENABLED="on", T212_CLOSE_MINE="off")
        self.assertEqual(self.t.on_alert(alert("SELL", sym="AUID"), None, "regular"), [])
        self.assertEqual(self.sells("AUID_US_EQ") + self.sells("ROCK_US_EQ") + self.sells("PIE_US_EQ"), [])

    def test_sec_dilution_sells_yours(self):
        self.make_guard()
        self.t.sec_act("ROCK", "ROCK_US_EQ", {"form": "S-1", "date": "2026-12-09"}, ("bearish", 3, "offering"),
                       "regular")
        self.assertEqual([o["quantity"] for o in self.sells("ROCK_US_EQ")], [-600.0])
        self.assertIn("sold 600 of YOUR ROCK", self.notes[-1])

    def walk(self, prices, ticker="AUID_US_EQ"):
        for p in prices:
            self.api.price[ticker] = p
            self.now[0] += 180
            self.t.tick("regular")

    def test_peak_passed_sells(self):
        self.make_guard()
        self.walk([0.50, 0.52, 0.56, 0.60, 0.62])
        self.assertEqual(self.sells("AUID_US_EQ"), [])
        self.walk([0.60, 0.585])
        self.assertEqual(self.sells("AUID_US_EQ"), [])                      # only 6% under, not yet
        self.walk([0.57])
        self.assertEqual(len(self.sells("AUID_US_EQ")), 1)
        self.assertIn("peak passed", " ".join(self.notes))

    def test_slide_without_recovery_sells(self):
        self.make_guard()
        self.walk([0.51, 0.50, 0.49, 0.48, 0.47, 0.46, 0.45, 0.44])
        self.assertEqual(self.sells("AUID_US_EQ"), [])                      # high only 21 min ago
        self.walk([0.43, 0.42, 0.41])
        self.assertEqual(len(self.sells("AUID_US_EQ")), 1)
        self.assertIn("sliding with no recovery", " ".join(self.notes))

    def test_choppy_or_recovering_is_kept(self):
        self.make_guard()
        self.walk([0.51, 0.45, 0.47, 0.44, 0.46, 0.43, 0.45, 0.44, 0.46, 0.45, 0.47, 0.46] * 2)
        self.assertEqual(self.sells("AUID_US_EQ"), [])

    def test_watch_only_in_sessions_and_not_new_positions(self):
        self.make_guard()
        self.api.price["NEW_US_EQ"] = 1.0
        for p in [1.0, 1.3, 1.25, 1.2, 1.15]:
            self.api.price["NEW_US_EQ"] = p
            self.now[0] += 180
            self.t.tick(None)
        self.assertEqual(self.t.book["watch"], {})

    def test_bot_and_you_both_hold(self):
        t = self.make(held=100.0)
        self.buy()
        self.api.fill(1)
        t.tick("regular")
        lines = t.on_alert(alert("SELL"), dict(PLAN), "regular")
        sold = [o["quantity"] for o in self.api.calls if o["type"] == "MARKET"]
        self.assertEqual(sorted(sold), [-154.0, -100.0])                    # the bot's 154 and your 100
        self.assertEqual(self.api.pos["ABCD_US_EQ"], 0)
        self.assertEqual(len(lines), 2)


class TestTighterDefaults(unittest.TestCase):
    def test_defaults(self):
        t = T.Trader(env={}, api=None, notify=lambda x: None, state={})
        self.assertEqual((t.guard_pct, t.slide, t.peak_drop), (0.10, 0.08, 0.05))

    def test_slide_at_8_percent(self):
        g = TestYourHoldings()
        g.make_guard(T212_SLIDE="0.08", T212_GUARD_PCT="0.10")
        g.walk([0.50] + [0.495, 0.49, 0.485, 0.48, 0.475, 0.47, 0.465, 0.46])
        self.assertEqual(len([o for o in g.api.calls if o["type"] == "MARKET"]), 0)   # 8% under, 24 min: wait
        g.walk([0.455, 0.45])
        self.assertEqual(len([o for o in g.api.calls if o["type"] == "MARKET"]), 1)


class TestCloseCommand(TestGuard):
    def scanner(self):
        import os
        os.environ.setdefault("UPSIDE_ONLY", "off")
        import scanner as S
        self.S = S
        self.make_guard(T212_ENABLED="on")
        return SimpleNamespace(notifier=SimpleNamespace(trader=self.t), state=SimpleNamespace(d={}))

    def test_parse(self):
        self.scanner()
        cc = self.S.close_command
        self.assertEqual(cc("close FFAI"), ("FFAI", 1.0))
        self.assertEqual(cc("sell half $ffai"), ("FFAI", 0.5))
        self.assertIsNone(cc("should I sell FFAI?"))
        self.assertIsNone(cc("sell all"))

    def test_asks_then_sells_on_yes(self):
        sc = self.scanner()
        S, now = self.S, NOON
        S.session_at = lambda ts: "regular"
        ask = S.Scanner.close_by_hand(sc, "close AUID", now)
        self.assertIn("Reply YES", " ".join(ask.lines))
        self.assertEqual(self.api.calls, [])
        done = S.Scanner.close_by_hand(sc, "yes", now + 60)
        self.assertIn("sold 1790.68 of YOUR AUID", " ".join(done.lines))

    def test_yes_expires(self):
        sc = self.scanner()
        S = self.S
        S.Scanner.close_by_hand(sc, "close AUID", NOON)
        late = S.Scanner.close_by_hand(sc, "yes", NOON + 400)
        self.assertEqual(late.title, "nothing to confirm")
        self.assertEqual(self.api.calls, [])


class TestAutocloseSwitch(TestGuard):
    class Http:
        def __init__(self):
            self.pinned, self.posts, self.gets = "", [], 0
            outer = self

            class Sess:
                def post(self, url, json=None, timeout=None):
                    outer.posts.append((url.rsplit("/", 1)[-1], json))
                    if url.endswith("sendMessage"):
                        outer.last = json["text"]
                        return SimpleNamespace(status_code=200, json=lambda: {"result": {"message_id": 7}})
                    outer.pinned = outer.last
                    return SimpleNamespace(status_code=200, json=lambda: {"ok": True})
            self.s = Sess()

        def get_json(self, url, params=None, source=None, timeout=None):
            self.gets += 1
            return {"result": {"pinned_message": {"text": self.pinned}} if self.pinned else {}}

    def setup_scanner(self):
        import os
        os.environ.setdefault("UPSIDE_ONLY", "off")
        import scanner as S
        self.S = S
        self.make_guard(T212_ENABLED="on")
        n = S.Notifier(S.Config(), S.Http())
        n.http, n.channels, n.trader = self.Http(), ["telegram"], self.t
        sc = SimpleNamespace(notifier=n, state=SimpleNamespace(d={}))
        return S, n, sc

    def test_off_pauses_selling_yours_and_on_resumes(self):
        S, n, sc = self.setup_scanner()
        al = S.Scanner.autoclose_command(sc, "autoclose off")
        self.assertEqual(al.title, "auto-close OFF")
        self.assertIn("AUTO-CLOSE OFF", n.http.pinned)
        self.assertFalse(self.t.close_mine_on)
        self.assertEqual(self.t.on_alert(alert("SELL", sym="AUID"), None, "regular"), [])
        S.session_at = lambda ts: "regular"
        S.Scanner.close_by_hand(sc, "close AUID", NOON)                  # asking by hand still works
        done = S.Scanner.close_by_hand(sc, "yes", NOON + 30)
        self.assertIn("of YOUR AUID", " ".join(done.lines))
        S.Scanner.autoclose_command(sc, "Autoclose on")
        self.assertTrue(self.t.close_mine_on)
        self.assertIn("AUTO-CLOSE ON", n.http.pinned)

    def test_other_scanner_reads_the_pin(self):
        S, n, sc = self.setup_scanner()
        n.http.pinned = "🔴 AUTO-CLOSE OFF: ..."
        n.apply_switch()
        self.assertFalse(self.t.close_mine_on)
        n.http.pinned = "🟢 AUTO-CLOSE ON: ..."
        n.apply_switch()
        self.assertFalse(self.t.close_mine_on)                          # cached for 2 minutes
        n._switch = (n._switch[0] - 130, n._switch[1])
        n.apply_switch()
        self.assertTrue(self.t.close_mine_on)

    def test_nothing_pinned_means_on_and_parse(self):
        S, n, sc = self.setup_scanner()
        n.apply_switch()
        self.assertTrue(self.t.close_mine_on)
        self.assertEqual(S.Scanner.autoclose_command(sc, "autoclose").title, "auto-close is ON")
        self.assertIsNone(S.AUTOCLOSE_RE.match("autoclose maybe"))
        self.assertTrue(S.AUTOCLOSE_RE.match("/auto-close off"))


class PriceApi(FakeApi):
    """FakeApi with a live price."""
    px = 0.40

    def positions(self, ticker=None):
        return [dict(p, currentPrice=self.px, averagePricePaid=0.40) for p in super().positions(ticker)]


class TestEarlyDayTrade(Base):
    """EARLY: wait for the first pullback that holds VWAP after an early-breakout alert, then buy; stop under
    the pullback low; profit lock near the peak, breakeven stop, time stop."""
    def setUp(self):
        self.info = {"day_gain": 0.22, "last": 0.40, "vwap": 0.36, "g15": 0.05}
        self.api = PriceApi()
        self.now = [NOON]
        self.notes = []
        self.t = T.Trader(env={"T212_ENABLED": "on", "T212_MODE": "live"}, api=self.api, notify=self.notes.append,
                          state={}, fx_fetch=lambda cur: 1.25, clock=lambda: self.now[0], info_fn=lambda s: self.info)

    def early_alert(self, kind="PARABOLIC", groups=("early breakout", "news: none")):
        al = alert(kind, "NO BUY")
        al.decision = ["❌ NO BUY: ABCD at $0.40, rising too fast"]
        al.groups = list(groups)
        return self.t.on_alert(al, None, "regular")

    def prices(self, seq):
        for p in seq:
            self.info["last"] = p
            self.now[0] += 90
            self.t.tick("regular")

    def test_does_not_chase_the_spike_waits_for_the_pullback(self):
        lines = self.early_alert()
        self.assertIn("not chasing the spike", lines[0])
        self.assertEqual(self.api.calls, [])
        self.prices([0.42, 0.41, 0.40])                       # 4.8% dip from 0.42, still falling: wait
        self.assertEqual(self.api.calls, [])
        self.prices([0.408])                                  # turned up 2% off the 0.40 low, under the high: buy
        o = self.api.calls[0]
        self.assertEqual(o["type"], "LIMIT")
        rec = self.t.book["pos"]["ABCD"]
        self.assertAlmostEqual(rec["stop"], 0.396)              # just under the pullback low, not a flat 6%
        self.assertIn("pullback buy ABCD", " ".join(self.notes))

    def test_only_early_breakout_setups(self):
        self.assertEqual(self.early_alert(groups=("calm rise", "news: none")), [])
        self.assertEqual(self.t.book["pullback"], {})
        self.t.early_groups = {"any"}
        self.assertIn("not chasing", self.early_alert(groups=("calm rise",))[0])

    def test_gives_up_when_the_pullback_breaks_vwap_or_runs_out_of_time(self):
        self.early_alert()
        self.prices([0.34])                                   # under VWAP 0.36: setup failed
        self.assertEqual(self.t.book["pullback"], {})
        self.info["last"] = 0.40
        self.early_alert()
        self.now[0] += 61 * 60
        self.prices([0.39])
        self.assertEqual(self.t.book["pullback"], {})
        self.assertEqual(self.api.calls, [])

    def test_new_high_resets_the_pullback(self):
        self.early_alert()
        self.prices([0.39, 0.45, 0.44, 0.43])                 # new high 0.45: dip measured from there
        self.assertEqual(self.api.calls, [])
        self.prices([0.439])
        self.assertEqual(len(self.api.calls), 1)

    def test_skips_late_stretched_fading_or_bad_news(self):
        self.info["day_gain"] = 1.82
        self.assertIn("too late to chase", self.early_alert()[0])
        self.info.update(day_gain=0.25, last=0.46, vwap=0.38)
        self.assertIn("too stretched", self.early_alert()[0])
        self.info.update(last=0.36, vwap=0.38)
        self.assertIn("fading", self.early_alert()[0])
        self.info.update(day_gain=0.22, last=0.40, vwap=0.36)
        al = alert("RUNNER")
        al.decision, al.groups = ["❌ NO BUY: ABCD, bad news"], ["early breakout"]
        self.assertIn("bad news", self.t.on_alert(al, None, "regular")[0])
        self.assertEqual(self.api.calls, [])

    def test_early_off_when_signals_set_to_buy_only(self):
        self.t.signals = {"BUY"}
        self.assertEqual(self.early_alert(), [])

    def bought(self):
        self.early_alert()
        self.prices([0.42, 0.40, 0.408])                      # pullback buy at 0.408, stop 0.396
        self.api.fill(1)
        self.t.tick("regular")

    def walk(self, prices):
        for p in prices:
            self.api.px = p
            self.now[0] += 90
            self.t.tick("regular")

    def test_profit_lock_sells_near_the_peak_and_moves_stop_to_breakeven(self):
        self.bought()
        self.walk([0.41, 0.43])
        self.assertEqual([x["price"] for x in self.api.stops()], [0.4008])     # breakeven (entry 0.40 avg)
        self.walk([0.45, 0.44])
        self.assertIn("ABCD", self.t.book["pos"])
        self.walk([0.43])
        sells = [o for o in self.api.calls if o["quantity"] < 0 and o["type"] != "STOP"]
        self.assertEqual(len(sells), 1)
        self.assertIn("profit locked", " ".join(self.notes))

    def test_time_stop_on_a_trade_going_nowhere(self):
        self.bought()
        self.walk([0.401, 0.402] * 10)
        self.assertEqual(len([o for o in self.api.calls if o["quantity"] < 0 and o["type"] != "STOP"]), 1)
        self.assertIn("not working after 30 min", " ".join(self.notes))


class TestApiAuth(unittest.TestCase):
    class Resp:
        def __init__(self, code, body=b"[]"):
            self.status_code, self.content, self.text = code, body, body.decode()

        def json(self):
            return []

    class Sess:
        def __init__(self, good):
            self.good, self.auth, self.tried = good, None, []

        def get(self, url, params=None, timeout=None):
            self.tried.append(self.auth)
            return TestApiAuth.Resp(200 if self.auth == self.good else 401)

    def test_strips_spaces_and_newlines(self):
        s = self.Sess(("KEY123", "SECRET456"))
        api = T.Api("live", " KEY123\n", "SECRET 456 \r\n", session=s)
        api.positions()
        self.assertEqual(s.tried, [("KEY123", "SECRET456")])
        self.assertTrue(api.auth_ok)

    def test_swapped_key_and_secret_recovered(self):
        s = self.Sess(("KEY123", "SECRET456"))
        api = T.Api("live", "SECRET456", "KEY123", session=s)
        api.positions()
        self.assertEqual(s.tried, [("SECRET456", "KEY123"), ("KEY123", "SECRET456")])
        self.assertTrue(api.swapped and api.auth_ok)

    def test_really_wrong_key_still_401(self):
        s = self.Sess(("KEY123", "SECRET456"))
        api = T.Api("live", "nope", "nada", session=s)
        with self.assertRaises(T.ApiError) as e:
            api.positions()
        self.assertEqual(e.exception.status, 401)
        self.assertEqual(len(s.tried), 2)                   # one swap, then gives up
        api.positions.__self__  # still usable


class TestSurge(Base):
    """SURGE: a stock rising very fast is bought at once (no pullback wait); tight stop; quick exit near the peak."""
    def setUp(self):
        self.info = {"day_gain": 0.45, "last": 0.40, "vwap": 0.33, "g15": 0.14, "hod": 0.405}
        self.api = PriceApi()
        self.now = [NOON]
        self.notes = []
        self.t = T.Trader(env={"T212_ENABLED": "on", "T212_SIGNALS": "BUY,SURGE"}, api=self.api,
                          notify=self.notes.append, state={}, fx_fetch=lambda cur: 1.25, clock=lambda: self.now[0],
                          info_fn=lambda s: self.info)

    def fire(self, kind="PARABOLIC"):
        al = alert(kind, "NO BUY")
        al.decision, al.groups = ["❌ NO BUY: ABCD, rising too fast"], ["calm rise"]
        return self.t.on_alert(al, None, "regular")

    def walk(self, prices):
        for p in prices:
            self.api.px = p
            self.now[0] += 90
            self.t.tick("regular")

    def bought(self):
        self.fire()
        self.api.fill(1)
        self.t.tick("regular")

    def sells(self):
        return [o for o in self.api.calls if o["quantity"] < 0 and o["type"] != "STOP"]

    def test_buys_a_fast_mover_at_once_half_size_tight_stop(self):
        lines = self.fire()
        o = self.api.calls[0]
        self.assertEqual((o["type"], o["price"]), ("LIMIT", 0.404))
        self.assertEqual(o["quantity"], 77)                   # half of £50 × 1.25 / $0.404
        self.assertAlmostEqual(self.t.book["pos"]["ABCD"]["stop"], 0.384)   # 4% under the buy
        self.assertIn("surge entry (+45% today, +14% in 15 min)", lines[0])

    def test_skips_slow_stalled_fading_or_too_far_gone(self):
        self.info["g15"] = 0.04
        self.assertEqual(self.fire(), [])                     # not fast enough right now
        self.info.update(g15=0.14, hod=0.46)
        self.assertIn("stalled", self.fire()[0])
        self.info.update(hod=0.405, vwap=0.42)
        self.assertIn("fading", self.fire()[0])
        self.info.update(vwap=0.33, day_gain=3.5)
        self.assertIn("past the surge limit", self.fire()[0])
        self.assertEqual(self.api.calls, [])

    def test_not_for_crash_alerts_and_off_unless_asked(self):
        self.assertEqual(self.fire("CRASH"), [])
        self.t.signals = {"BUY"}
        self.assertEqual(self.fire(), [])
        self.assertEqual(self.api.calls, [])

    def test_live_money_needs_unproven_switch(self):
        live = T.Trader(env={"T212_ENABLED": "on", "T212_MODE": "live", "T212_SIGNALS": "BUY,SURGE"}, api=FakeApi())
        self.assertNotIn("SURGE", live.signals)
        live = T.Trader(env={"T212_ENABLED": "on", "T212_MODE": "live", "T212_SIGNALS": "BUY,SURGE",
                             "T212_LIVE_UNPROVEN": "on"}, api=FakeApi())
        self.assertIn("SURGE", live.signals)

    def test_sells_on_a_4pct_drop_from_the_peak(self):
        self.bought()
        self.walk([0.41, 0.42])                               # +5%: stop to breakeven
        self.assertEqual([x["price"] for x in self.api.stops()], [0.4008])
        self.walk([0.46, 0.45])                               # peak 0.46, -2%: hold
        self.assertEqual(self.sells(), [])
        self.walk([0.44])                                     # -4.3% off the peak: sell, +10% on the trade
        self.assertEqual(len(self.sells()), 1)
        self.assertIn("profit locked", " ".join(self.notes))

    def test_quick_time_stop(self):
        self.bought()
        self.walk([0.401] * 7)                                # 10+ min, going nowhere
        self.assertEqual(len(self.sells()), 1)
        self.assertIn("not working after 10 min", " ".join(self.notes))

    def test_surge_first_then_early_pullback_fallback(self):
        self.t.signals = {"BUY", "SURGE", "EARLY"}
        self.t.early_groups = {"any"}
        self.info["g15"] = 0.04                               # not a surge: the EARLY pullback rule takes it
        self.info.update(day_gain=0.22, vwap=0.36)
        self.assertIn("not chasing", self.fire()[0])
        self.assertEqual(self.api.calls, [])


if __name__ == "__main__":
    unittest.main()
