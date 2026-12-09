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
        self.make(held=100)          # you already own 100 ABCD yourself: the bot must never sell those
        self.buy()
        self.api.fill(1)
        self.t.tick("regular")
        stop = self.api.stops()[0]
        self.assertEqual((stop["quantity"], stop["price"]), (-154, 0.37))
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
        self.t = T.Trader(env={"T212_GUARD": "on", **env}, api=self.api, notify=self.notes.append, state={},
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


if __name__ == "__main__":
    unittest.main()
