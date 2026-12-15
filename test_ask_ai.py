import unittest
from types import SimpleNamespace

import ask_ai as A

NOON = 1765800000.0


class FakeClaude:
    """Replays Claude API replies; records what was sent."""
    def __init__(self, replies):
        self.replies, self.sent = list(replies), []

    def post(self, url, timeout=None, headers=None, json=None):
        self.sent.append(__import__("copy").deepcopy(json))
        r = self.replies.pop(0)
        return SimpleNamespace(status_code=r.get("_status", 200), text="err", json=lambda: r)


def text(t):
    return {"stop_reason": "end_turn", "content": [{"type": "text", "text": t}]}


def tool(name, args, tid="t1"):
    return {"stop_reason": "tool_use", "content": [{"type": "tool_use", "id": tid, "name": name, "input": args}]}


class TestAsker(unittest.TestCase):
    def make(self, replies, **kw):
        self.calls = []
        self.claude = FakeClaude(replies)
        self.state = {}
        self.now = [NOON]
        tools = {"stock_check": lambda symbol: self.calls.append(symbol) or f"{symbol} $0.30 +5%",
                 "my_portfolio": lambda: {"holdings": [{"ticker": "FFAI_US_EQ"}]}}
        return A.Asker(tools, key="k", state=self.state, session=self.claude, clock=lambda: self.now[0], **kw)

    def test_runs_tools_then_answers(self):
        a = self.make([tool("stock_check", {"symbol": "FFAI"}), text("FFAI is up 5% at $0.30.")])
        self.assertEqual(a.ask("how is ffai doing?"), "FFAI is up 5% at $0.30.")
        self.assertEqual(self.calls, ["FFAI"])
        last = self.claude.sent[-1]["messages"][-1]["content"][0]
        self.assertEqual((last["type"], last["content"]), ("tool_result", "FFAI $0.30 +5%"))
        self.assertIn("web_search", [t["name"] for t in self.claude.sent[0]["tools"]])

    def test_follow_up_remembers_then_forgets_after_30_min(self):
        a = self.make([text("one"), text("two"), text("three")])
        a.ask("first")
        a.ask("and then?")
        self.assertEqual(len(self.claude.sent[1]["messages"]), 3)      # q1, a1, q2
        self.now[0] += 31 * 60
        a.ask("new topic")
        self.assertEqual(len(self.claude.sent[2]["messages"]), 1)

    def test_daily_limit(self):
        a = self.make([text("x")] * 3, )
        a.max_day = 2
        a.ask("a"), a.ask("b")
        self.assertIn("Daily limit", a.ask("c"))
        self.assertEqual(len(self.claude.sent), 2)

    def test_api_error_is_friendly_and_off_without_key(self):
        a = self.make([{"_status": 529}])
        self.assertIn("Couldn't reach the AI", a.ask("hi"))
        self.assertFalse(A.Asker({}, key="").on)

    def test_broken_tool_is_told_to_claude(self):
        a = self.make([tool("my_portfolio", {}), text("ok")])
        a.tools["my_portfolio"] = lambda: 1 / 0
        a.ask("portfolio?")
        self.assertIn("failed", self.claude.sent[-1]["messages"][-1]["content"][0]["content"])


class TestRouting(unittest.TestCase):
    def test_bare_tickers_stay_quick_checks(self):
        import os
        os.environ.setdefault("UPSIDE_ONLY", "off")
        import scanner as S
        for t in ["FFAI", "$ffai?", "why FFAI", "check SOC"]:
            self.assertTrue(S.BARE_TICKER_RE.match(t), t)
        for t in ["is FFAI worth holding?", "why is the market down today", "how is my portfolio doing"]:
            self.assertFalse(S.BARE_TICKER_RE.match(t), t)


if __name__ == "__main__":
    unittest.main()
