"""Plain-English answers to any stock or market question sent to the Telegram bot.

Claude answers, using live tools from the scanner (quotes, news, SEC filings, movers), your Trading 212
account (holdings, cash, the co-trader's trades) and web search for everything else (market news, macro,
non-US stocks). Needs ANTHROPIC_API_KEY. Optional: AI_MODEL (default claude-sonnet-5-5), AI_MAX_PER_DAY
(default 60 questions a UK day, so a runaway can't run up a bill).
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("scanner.ai")
API = "https://api.anthropic.com/v1/messages"
UK = ZoneInfo("Europe/London")

SYSTEM = """You answer stock and market questions on Telegram for the owner of a US penny-stock scanner \
and its Trading 212 co-trader (UK user, real money, pounds; US stocks are in dollars).

Style: written for a phone. At most about 12 short lines. Plain text only: no markdown, no tables, no \
# headers, no ** bold. Use "•" for bullets. Lead with the answer, then the key facts. UK times.

Facts: use the tools for anything current and never guess a price, move, news item or filing from memory.
• stock_check: any US ticker: live price and move (any session), its own news, SEC filings, pump signs and \
the scanner's verdict.
• movers: the scanner's strongest up-trends now (under $1 or $1-$20), or early runners.
• my_portfolio: the user's Trading 212 holdings, cash and profit/loss.
• co_trader: what the bot bought / sold on a day, with real profit/loss.
• web_search: market news, indices, macro, sectors, earnings dates, non-US stocks, anything else.
If a ticker is ambiguous or unknown, say so and ask.

Decisions: when asked whether to buy, sell or hold, give the case for and against from the data, plus what \
the scanner's and co-trader's own rules say, and leave the decision to the user. You're not a financial \
adviser: say so in one short line only when asked for a buy/sell call. Penny stocks are high risk: flag \
dilution, pump signs or halts when you see them. The co-trader can sell the user's holdings by itself \
(peaks, slides, sell alerts, bad SEC filings; pause with 'autoclose off'); to sell now he can send \
'close TICKER'. You cannot place trades from here."""

TOOLS = [
    {"name": "stock_check", "description": "Live check on one US-listed stock: price, % move vs last close, "
     "volume, session, its own news and SEC filings, pump-and-dump signs and the scanner's verdict.",
     "input_schema": {"type": "object", "properties": {"symbol": {"type": "string", "description": "Ticker, e.g. FFAI"}},
                      "required": ["symbol"]}},
    {"name": "movers", "description": "The scanner's strongest up-trending stocks right now, with catalyst "
     "verdicts, stops and targets.",
     "input_schema": {"type": "object", "properties": {
         "price_range": {"type": "string", "enum": ["under_1", "1_to_20", "both"]},
         "early": {"type": "boolean", "description": "true = early runners that may still have room to run"}},
         "required": ["price_range"]}},
    {"name": "my_portfolio", "description": "The user's Trading 212 account: cash, total value, every "
     "holding with quantity, average price, current price and profit/loss.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "co_trader", "description": "What the co-trader bot bought and sold on one UK day, with real "
     "profit/loss, optionally for one ticker.",
     "input_schema": {"type": "object", "properties": {
         "day": {"type": "string", "description": "today, yesterday, or YYYY-MM-DD"},
         "symbol": {"type": "string"}}, "required": []}},
]


class Asker:
    def __init__(self, tools: dict, key: str | None = None, model: str | None = None, state: dict | None = None,
                 session: requests.Session | None = None, clock=time.time) -> None:
        self.key = key if key is not None else os.environ.get("ANTHROPIC_API_KEY", "").strip()
        self.model = model or os.environ.get("AI_MODEL", "").strip() or "claude-sonnet-5-5"
        try:
            self.max_day = int(os.environ.get("AI_MAX_PER_DAY", "") or 60)
        except ValueError:
            self.max_day = 60
        self.tools, self.s, self.clock = tools, session or requests.Session(), clock
        self.state = state if state is not None else {}

    @property
    def on(self) -> bool:
        return bool(self.key)

    def _call(self, messages: list) -> dict:
        r = self.s.post(API, timeout=90, headers={
            "x-api-key": self.key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": self.model, "max_tokens": 1200, "system": SYSTEM, "messages": messages,
                  "tools": TOOLS + [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}]})
        if r.status_code >= 400:
            raise RuntimeError(f"Claude API HTTP {r.status_code}: {r.text[:200]}")
        return r.json()

    def _run_tool(self, name: str, args: dict) -> str:
        fn = self.tools.get(name)
        if not fn:
            return f"unknown tool {name}"
        try:
            out = fn(**(args or {}))
        except Exception as e:  # noqa: BLE001 — a failed lookup is told to the model, not raised
            log.warning("AI tool %s failed: %s", name, e)
            return f"{name} failed: {e}"
        return (out if isinstance(out, str) else json.dumps(out, default=str))[:6000]

    def ask(self, question: str) -> str:
        """The answer text (plain), or a short reason why there isn't one."""
        if not self.on:
            return ""
        now = self.clock()
        day = datetime.fromtimestamp(now, UK).strftime("%Y-%m-%d")
        use = self.state.setdefault("ai_use", {})
        if use.get("day") != day:
            use.clear()
            use.update(day=day, n=0)
        if use["n"] >= self.max_day:
            return f"Daily limit of {self.max_day} AI questions reached (AI_MAX_PER_DAY). Ticker checks still work."
        use["n"] += 1
        chat = self.state.get("ai_chat") or {}
        hist = chat.get("msgs", []) if now - chat.get("t", 0) < 30 * 60 else []    # follow-ups within 30 min
        stamp = datetime.fromtimestamp(now, UK).strftime("%a %d %b %Y %H:%M UK")
        messages = hist + [{"role": "user", "content": f"[{stamp}] {question}"}]
        answer = ""
        try:
            for _ in range(8):
                res = self._call(messages)
                content = res.get("content") or []
                messages.append({"role": "assistant", "content": content})
                if res.get("stop_reason") == "pause_turn":
                    continue                                   # web search still going: let it carry on
                calls = [b for b in content if b.get("type") == "tool_use"]
                if res.get("stop_reason") == "tool_use" and calls:
                    messages.append({"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": b["id"], "content": self._run_tool(b["name"], b.get("input"))}
                        for b in calls]})
                    continue
                answer = "".join(b.get("text", "") for b in content if b.get("type") == "text").strip()
                break
        except (requests.RequestException, RuntimeError, ValueError) as e:
            log.warning("AI answer failed: %s", e)
            return "Couldn't reach the AI just now. Try again in a minute (ticker checks still work)."
        answer = answer or "I couldn't put an answer together for that, try asking another way."
        hist = hist + [{"role": "user", "content": f"[{stamp}] {question}"}, {"role": "assistant", "content": answer}]
        self.state["ai_chat"] = {"t": now, "msgs": hist[-8:]}
        return answer
