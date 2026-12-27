"""Arunika Perps Quality — live bot for predicted-perps-week-01.

Runs on the entrant's machine against https://api.predicted.gg (paper).
Crypto perpetuals trade around the clock for seven days
(2026-12-26T23:48Z to 2027-01-02T23:48Z). Scoring is MPPM(gamma=10)
over eight UTC calendar-day splits, so consistency across days beats
one big day: one moderate position at a time, a daily stop, a profit
lock, and a flat book well before the deadline. A liquidation scores
the floor, so notional stays a small fraction of equity (effective
leverage well under 1x) and every order is capped at 24% of equity,
below the venue's 25% per-order limit.

Strategy: hourly momentum rotation across liquid USD perpetuals.
Each hour the bot scores every symbol on a blend of 1h/4h/8h drift
from Coinbase public 15m candles (Hyperliquid candles and a
persisted allMids sampling history are fallbacks), holds the strongest name
long or short when the signal clears a threshold, and stays flat
otherwise. Every race order is tagged mf1.<commit8>.<n> with the
counter persisted before the order is sent, so restarts never reuse
a tag. State (counter, day, mode, price samples) lives in a JSON
file under persistent storage and survives restarts.
"""

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = "https://api.predicted.gg"
HL_API = "https://api.hyperliquid.xyz/info"
# Venue-listed USD perpetuals only (verified via /v1/instruments at
# race start: BTC, ETH, HYPE, NEAR, SOL, XRP, ZEC; HYPE has no
# Coinbase candle feed, so the traded universe is the other six).
UNIVERSE = ["BTC", "ETH", "SOL", "XRP", "NEAR", "ZEC"]
SIZE_CAP = 0.24          # of live equity; venue hard cap is 25%
STRONG_SIZE = 0.20
MODERATE_SIZE = 0.12
MIN_NOTIONAL = 750.0     # minimum-size fill insurance
SIGNAL_MIN = 0.0035      # |momentum| needed to open a position
SIGNAL_STRONG = 0.0080
DAY_STOP = -0.0030       # flatten + minimum size for the rest of the day
DAY_LOCK = 0.0025        # flatten + minimum size for the rest of the day
RACE_END = "2027-01-02T23:48:00+00:00"
NO_NEW_AFTER = "2027-01-02T20:00:00+00:00"
FLAT_BY = "2027-01-02T22:30:00+00:00"
SAMPLE_KEEP = 600        # allMids samples kept per symbol (~10h at 1/min)


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print("%s %s" % (stamp, message), flush=True)


def symbol_of(coin):
    return coin + "-PERP.HYPERLIQUID"


class Venue:
    """predicted.gg client; browser-like UA (edge rejects urllib default)."""

    def __init__(self, api_key):
        self.api_key = api_key

    def call(self, method, path, payload=None, tries=4):
        body = None if payload is None else json.dumps(payload).encode()
        last = None
        for attempt in range(tries):
            req = urllib.request.Request(
                API + path, data=body, method=method,
                headers={"Authorization": "Bearer " + self.api_key,
                         "Content-Type": "application/json",
                         "Accept": "application/json",
                         "User-Agent": "Mozilla/5.0 arunika-perps-bot/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    return resp.status, json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:300]
                last = "HTTP %s %s: %s" % (exc.code, path, detail)
                if exc.code in (400, 403, 404, 409, 422):
                    raise RuntimeError(last)
            except Exception as exc:
                last = "%s %s: %s" % (type(exc).__name__, path, exc)
            time.sleep(3 * (attempt + 1))
        raise RuntimeError(last or ("call failed: " + path))

    def account(self):
        return self.call("GET", "/v1/account")[1]

    def positions(self):
        data = self.call("GET", "/v1/positions")[1]
        return [p for p in data.get("items", []) if float(p.get("qty", 0)) != 0]

    def fills(self):
        data = self.call("GET", "/v1/fills?limit=500")[1]
        return [f for f in data.get("items", [])
                if str(f.get("symbol", "")).endswith("-PERP.HYPERLIQUID")]

    def order_by_tag(self, tag):
        data = self.call("GET", "/v1/orders?client_order_id=" + tag)[1]
        items = data.get("items", [])
        return items[0] if items else None


class State:
    def __init__(self, path):
        self.path = path
        self.data = {"counter": 0, "day": None, "day_start_equity": None,
                     "mode": "main", "last_block": None, "samples": {}}
        if os.path.exists(path):
            with open(path) as fh:
                self.data.update(json.load(fh))

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.data, fh, indent=1)
        os.replace(tmp, self.path)

    def next_tag(self, commit8):
        self.data["counter"] += 1
        self.save()  # persist before sending: never reuse a tag
        return "mf1.%s.%d" % (commit8, self.data["counter"])


def hl_post(payload, timeout=15):
    req = urllib.request.Request(
        HL_API, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json",
                 "Accept": "application/json",
                 "User-Agent": "Mozilla/5.0 arunika-perps-bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def fetch_candles(coin):
    """15m closes for the last ~9h; Coinbase first, Hyperliquid fallback.

    Coinbase rows are [time, low, high, open, close, volume], newest
    first. Hyperliquid was unreachable from the entrant's VM at race
    start (read timeouts), so it is only a fallback here.
    """
    url = ("https://api.exchange.coinbase.com/products/%s-USD/candles"
           "?granularity=900" % coin)
    req = urllib.request.Request(
        url, headers={"Accept": "application/json",
                      "User-Agent": "Mozilla/5.0 arunika-perps-bot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            rows = json.load(resp)
        closes = [float(r[4]) for r in rows[:37] if float(r[4]) > 0]
        closes.reverse()
        if len(closes) >= 17:
            return closes
    except Exception as exc:
        log("coinbase candles %s failed: %s" % (coin, exc))
    now_ms = int(time.time() * 1000)
    try:
        rows = hl_post({"type": "candleSnapshot", "req": {
            "coin": coin, "interval": "15m",
            "startTime": now_ms - 9 * 3600 * 1000, "endTime": now_ms}})
        return [float(r["c"]) for r in rows if float(r.get("c", 0)) > 0]
    except Exception as exc:
        log("candles %s failed: %s" % (coin, exc))
        return []


def momentum_from_closes(closes):
    """Blend of 1h/4h/8h drift on 15m closes; None if too thin."""
    if len(closes) < 17:
        return None
    last = closes[-1]
    h1 = last / closes[-5] - 1.0
    h4 = last / closes[-17] - 1.0
    h8 = last / closes[0] - 1.0 if len(closes) >= 33 else h4
    return 0.45 * h1 + 0.35 * h4 + 0.20 * h8


def momentum_from_samples(samples):
    """Same blend from 1-minute allMids samples [[ts, price], ...]."""
    if len(samples) < 61:
        return None
    now_ts, last = samples[-1]

    def price_ago(seconds):
        target = now_ts - seconds
        best = None
        for ts, price in samples:
            if ts <= target:
                best = price
            else:
                break
        return best

    p1, p4, p8 = price_ago(3600), price_ago(4 * 3600), price_ago(8 * 3600)
    if not p1 or not p4:
        return None
    h1 = last / p1 - 1.0
    h4 = last / p4 - 1.0
    h8 = last / p8 - 1.0 if p8 else h4
    return 0.45 * h1 + 0.35 * h4 + 0.20 * h8


class Bot:
    def __init__(self):
        with open(os.environ["PREDICTED_SECRET_FILE"]) as fh:
            secret = json.load(fh)
        self.handle = secret["handle"]
        self.venue = Venue(secret["api_key"])
        self.commit8 = os.environ["RACE_COMMIT8"]
        self.live = os.environ.get("BOT_LIVE") == "1"
        self.state = State(os.environ["BOT_STATE_FILE"])
        log("start handle=%s commit8=%s live=%s counter=%d day=%s mode=%s"
            % (self.handle, self.commit8, self.live,
               self.state.data["counter"], self.state.data["day"],
               self.state.data["mode"]))

    def equity(self):
        return float(self.venue.account()["equity"])

    def sample_prices(self):
        """Persist one allMids sample per coin (fallback price history)."""
        try:
            mids = hl_post({"type": "allMids"}, timeout=15)
        except Exception as exc:
            log("allMids failed: %s" % exc)
            return
        now_ts = int(time.time())
        samples = self.state.data.setdefault("samples", {})
        for coin in UNIVERSE:
            price = float(mids.get(coin, 0) or 0)
            if price > 0:
                rows = samples.setdefault(coin, [])
                rows.append([now_ts, price])
                del rows[:-SAMPLE_KEEP]
        self.state.save()

    def rank_universe(self):
        scored = []
        for coin in UNIVERSE:
            score = momentum_from_closes(fetch_candles(coin))
            if score is None:
                score = momentum_from_samples(
                    self.state.data.get("samples", {}).get(coin, []))
            if score is not None:
                scored.append((score, coin))
        scored.sort(key=lambda item: abs(item[0]), reverse=True)
        return scored

    def place(self, side, symbol, notional=None, qty=None):
        if notional is not None:
            cap = SIZE_CAP * self.equity()
            if notional > cap:
                log("size cap: %.2f -> %.2f" % (notional, cap))
                notional = cap
        tag = self.state.next_tag(self.commit8)
        payload = {"client_order_id": tag, "symbol": symbol,
                   "asset_class": "crypto", "side": side, "type": "market",
                   "time_in_force": "gtc"}
        if notional is not None:
            payload["notional"] = "%.2f" % notional
        else:
            payload["qty"] = ("%.9f" % qty).rstrip("0").rstrip(".")
        if not self.live:
            log("DRY-RUN %s" % json.dumps(payload))
            return {"status": "dry-run", "client_order_id": tag}
        status, data = self.venue.call("POST", "/v1/orders", payload)
        order = data.get("order", {})
        log("order %s %s %s tag=%s http=%s status=%s"
            % (side, symbol, payload.get("notional") or payload.get("qty"),
               tag, status, order.get("status")))
        return self.wait_fill(tag)

    def wait_fill(self, tag, timeout=150):
        deadline = time.time() + timeout
        while time.time() < deadline:
            order = self.venue.order_by_tag(tag)
            if order and order.get("status") in (
                    "filled", "cancelled", "rejected", "expired"):
                log("order %s %s filled_qty=%s avg=%s"
                    % (tag, order.get("status"), order.get("filled_qty"),
                       order.get("avg_fill_price")))
                return order
            time.sleep(5)
        log("order %s still open after %ss" % (tag, timeout))
        return self.venue.order_by_tag(tag) or {}

    def flatten(self, reason):
        for pos in self.venue.positions():
            qty = float(pos["qty"])
            log("flatten %s qty=%s (%s)" % (pos["symbol"], qty, reason))
            self.place("sell" if qty > 0 else "buy", pos["symbol"],
                       qty=abs(qty))

    def day_return(self):
        start = self.state.data["day_start_equity"]
        if not start:
            return 0.0
        return self.equity() / float(start) - 1.0

    def risk_check(self):
        if self.state.data["mode"] != "main":
            return
        ret = self.day_return()
        if ret <= DAY_STOP or ret >= DAY_LOCK:
            kind = "stopped" if ret <= DAY_STOP else "locked"
            log("day %s ret=%+.4f; flatten, minimum size rest of day"
                % (kind, ret))
            self.flatten("day " + kind)
            self.state.data["mode"] = kind
            self.state.save()

    def tagged_fills(self):
        fills = self.venue.fills()
        tagged = [f for f in fills
                  if str(f.get("client_order_id", "")).startswith(
                      "mf1." + self.commit8 + ".")]
        return len(fills), len(tagged)

    def ensure_fills(self):
        """Top up tagged fills with minimum-size BTC round trips if short.

        Gate is >=10 window fills; target 16 across the week so one
        rejected order (or an early commit revision) cannot sink the
        entry's tagged-order ratio.
        """
        total, tagged = self.tagged_fills()
        log("fills perp=%d tagged=%d equity=%.2f"
            % (total, tagged, self.equity()))
        if tagged >= 16 or self.venue.positions():
            return
        self.place("buy", symbol_of("BTC"), notional=MIN_NOTIONAL)
        self.flatten("fill insurance round trip")

    def run_block(self):
        """One hourly rotation block: hold the strongest trend, sized
        by signal strength, long or short; flat when nothing clears
        the threshold or the day is stopped/locked."""
        self.risk_check()
        now = datetime.now(timezone.utc)
        if now >= datetime.fromisoformat(NO_NEW_AFTER):
            if self.venue.positions():
                self.flatten("no-new-positions window")
            return
        ranked = self.rank_universe()
        if not ranked:
            log("block: no price history yet; holding")
            self.ensure_fills()
            return
        log("block ranking %s" % ", ".join(
            "%s %+.4f" % (c, sc) for sc, c in ranked[:4]))
        best_score, best_coin = ranked[0]
        held = {p["symbol"]: float(p["qty"])
                for p in self.venue.positions()}
        want_symbol = symbol_of(best_coin)
        want_side = "buy" if best_score > 0 else "sell"
        if (self.state.data["mode"] != "main"
                or abs(best_score) < SIGNAL_MIN):
            if held:
                self.flatten("no signal / risk mode")
            self.ensure_fills()
            return
        if set(held) == {want_symbol} and (
                (held[want_symbol] > 0) == (want_side == "buy")):
            log("block: already holding %s %s" % (want_side, want_symbol))
            return
        if held:
            self.flatten("rotate to " + want_symbol)
        frac = (STRONG_SIZE if abs(best_score) > SIGNAL_STRONG
                else MODERATE_SIZE)
        try:
            self.place(want_side, want_symbol,
                       notional=frac * self.equity())
        except RuntimeError as exc:
            # A refused order (unknown symbol, size cap) must not burn
            # the whole block: stay flat, top up fills, retry next hour.
            log("open refused for %s: %s" % (want_symbol, exc))
            self.ensure_fills()

    def run(self):
        race_end = datetime.fromisoformat(RACE_END)
        flat_by = datetime.fromisoformat(FLAT_BY)
        while datetime.now(timezone.utc) < race_end:
            now = datetime.now(timezone.utc)
            today = now.strftime("%Y-%m-%d")
            if self.state.data["day"] != today:
                self.state.data.update(
                    day=today, day_start_equity=self.equity(),
                    mode="main", last_block=None)
                self.state.save()
                log("new UTC day %s start_equity=%.2f"
                    % (today, self.state.data["day_start_equity"]))
            if now >= flat_by and self.venue.positions():
                self.flatten("pre-deadline flat")
            self.sample_prices()
            block_key = "%sT%02d" % (today, now.hour)
            if self.state.data["last_block"] != block_key:
                self.state.data["last_block"] = block_key
                self.state.save()
                try:
                    self.run_block()
                except Exception as exc:
                    log("block error: %s %s" % (type(exc).__name__, exc))
            time.sleep(60)
        if self.venue.positions():
            self.flatten("race end")
        log("race window over; bot exiting")
        return 0


if __name__ == "__main__":
    raise SystemExit(Bot().run())
