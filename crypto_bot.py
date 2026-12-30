#!/usr/bin/env python3
"""
Crypto signal bot - PAPER TRADING ONLY. It never touches real money.

Needs Python 3.9+ and nothing else (no pip installs, no API keys).

    python crypto_bot.py signal   --coin BTC             one buy/sell/hold reading
    python crypto_bot.py backtest --coin BTC --days 365  test price rules on history
    python crypto_bot.py run      --coin BTC             paper trade until Ctrl+C
    python crypto_bot.py report   --coin BTC             how the paper account is doing
    python crypto_bot.py evaluate --coin BTC             did each signal predict anything?

How a decision is made: three scores, each from -1 (bearish) to +1 (bullish)
    trend   moving averages compared with recent volatility
    news    keyword sentiment of recent headlines, newer ones count more
    whales  large public trades: are big players buying or selling?
They are combined using WEIGHTS below, then compared with BUY_AT and SELL_AT.
"""
import argparse
import csv
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import timezone
from email.utils import parsedate_to_datetime

# ---------------------------------------------------------------- settings
WEIGHTS = {"trend": 0.4, "news": 0.3, "whales": 0.3}
BUY_AT = 0.30            # combined score needed to buy
SELL_AT = -0.10          # combined score at which to sell
START_CASH = 1000.0      # pretend dollars
POSITION_SIZE = 0.25     # fraction of the account per trade
FEE = 0.001              # 0.10% per trade; check your exchange's real fee
SLIPPAGE = 0.0005        # assume fills are slightly worse than the quoted price
STOP_ATR = 3.0           # stop-loss distance, in multiples of hourly volatility
COOLDOWN_HOURS = 12      # wait after a stop-loss before buying again
MAX_DRAWDOWN = 0.15      # stop opening trades if the account falls this far

WHALE_USD = 100_000      # smallest order counted as a whale (--whale-usd)
WHALE_MINUTES = 15
WHALE_MAX_PAGES = 30     # 1000 trades per page
NEWS_HOURS = 24
NEWS_HALF_LIFE = 6.0     # a headline loses half its weight every 6 hours

API = "https://data-api.binance.vision/api/v3"
FEEDS = [
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
    "https://www.coindesk.com/arc/outboundfeeds/rss/?outputType=xml",
]
NAMES = {
    "BTC": ["bitcoin"], "ETH": ["ethereum", "ether"], "SOL": ["solana"],
    "XRP": ["ripple"], "ADA": ["cardano"], "DOGE": ["dogecoin"],
    "BNB": ["binance coin"], "AVAX": ["avalanche"], "LINK": ["chainlink"],
    "DOT": ["polkadot"], "LTC": ["litecoin"],
}
BULLISH = {
    "surge": 2, "surges": 2, "soars": 2, "rally": 2, "rallies": 2, "record high": 2,
    "all-time high": 2, "approves": 2, "approved": 2, "approval": 1, "inflows": 2,
    "adoption": 1, "partnership": 1, "upgrade": 1, "accumulate": 1, "accumulates": 1,
    "buys": 1, "gains": 1, "jumps": 1, "rises": 1, "rebounds": 1, "bullish": 1,
}
BEARISH = {
    "hack": 3, "hacked": 3, "exploit": 3, "exploited": 3, "stolen": 2, "crash": 3,
    "crashes": 3, "plunge": 2, "plunges": 2, "plummets": 2, "bankruptcy": 3,
    "insolvent": 3, "fraud": 2, "lawsuit": 2, "sues": 2, "ban": 2, "bans": 2,
    "outflows": 2, "liquidations": 2, "liquidated": 2, "delist": 2, "delists": 2,
    "sell-off": 2, "selloff": 2, "falls": 1, "drops": 1, "slides": 1, "tumbles": 2,
    "bearish": 1, "warning": 1, "dumps": 2, "rejects": 2, "rejected": 2,
}
HOUR_MS = 3_600_000


# ---------------------------------------------------------------- fetching
def fetch(url, tries=3):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 paper-bot"})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.read(10_000_000)
        except OSError:
            if attempt == tries - 1:
                raise
            time.sleep(2 ** attempt)


def api(path, **params):
    return json.loads(fetch(f"{API}/{path}?{urllib.parse.urlencode(params)}"))


def get_candles(coin, hours):
    """Hourly candles, oldest first. The last one may still be forming."""
    start = int(time.time() * 1000) - hours * HOUR_MS
    out = []
    while True:
        page = api("klines", symbol=coin + "USDT", interval="1h",
                   startTime=start, limit=1000)
        for k in page:
            out.append({"t": int(k[0]), "open": float(k[1]), "high": float(k[2]),
                        "low": float(k[3]), "close": float(k[4]),
                        "volume": float(k[7]), "taker_buy": float(k[10])})
        if len(page) < 1000:
            return out
        start = int(page[-1][0]) + 1


# ---------------------------------------------------------------- signals
def add_indicators(candles):
    """Add trend score and ATR. Each row uses only itself and earlier rows."""
    fast = slow = atr = prev = None
    for c in candles:
        p = c["close"]
        if prev is None:
            fast = slow = p
            atr = c["high"] - c["low"]
        else:
            fast += (p - fast) * 2 / (24 + 1)
            slow += (p - slow) * 2 / (72 + 1)
            true_range = max(c["high"], prev) - min(c["low"], prev)
            atr += (true_range - atr) / 24
        prev = p
        c["atr"] = atr
        c["trend"] = math.tanh((fast - slow) / (2 * atr)) if atr > 0 else 0.0
    return candles


def flow_score(candle):
    """Backtest stand-in for whales: was the hour's volume mostly buying?"""
    if candle["volume"] <= 0:
        return 0.0
    return math.tanh(5 * (2 * candle["taker_buy"] / candle["volume"] - 1))


def whale_score(coin, min_usd):
    """Net direction of large market orders over the last WHALE_MINUTES."""
    cutoff = int(time.time() * 1000) - WHALE_MINUTES * 60_000
    trades = {}
    page = api("aggTrades", symbol=coin + "USDT", limit=1000)
    for _ in range(WHALE_MAX_PAGES):
        for t in page:
            trades[t["a"]] = t
        if not page or page[0]["T"] < cutoff or page[0]["a"] == 0:
            break
        page = api("aggTrades", symbol=coin + "USDT", limit=1000,
                   fromId=max(0, page[0]["a"] - 1000))
    # One big order can fill at several prices, so join fills that share a
    # millisecond and a side. m=True means the aggressive side was the seller.
    orders = {}
    for t in trades.values():
        if t["T"] >= cutoff:
            key = (t["T"], t["m"])
            orders[key] = orders.get(key, 0) + float(t["p"]) * float(t["q"])
    buys = sum(v for (_, sold), v in orders.items() if not sold and v >= min_usd)
    sells = sum(v for (_, sold), v in orders.items() if sold and v >= min_usd)
    total = buys + sells
    # Shrink towards 0 when only an order or two crossed the threshold.
    score = (buys - sells) / (total + 5 * min_usd) if total else 0.0
    return score, f"${buys:,.0f} bought vs ${sells:,.0f} sold in {WHALE_MINUTES} min"


def score_headline(text):
    """Return -1..+1 from the word lists above."""
    low, total = text.lower(), 0
    for words, sign in ((BULLISH, 1), (BEARISH, -1)):
        for word, points in words.items():
            if re.search(rf"(?<![\w-]){re.escape(word)}(?![\w-])", low):
                total += sign * points
    return max(-1.0, min(1.0, total / 3))


def mentions(coin, text):
    if re.search(rf"\b{re.escape(coin)}\b", text):   # tickers: capitals only
        return True
    return any(re.search(rf"\b{re.escape(n)}\b", text, re.I) for n in NAMES.get(coin, []))


def published(item):
    """Headline time in seconds. Feeds that give no time zone mean UTC."""
    when = parsedate_to_datetime(item.findtext("pubDate") or "")
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


def news_score(coin):
    now, seen, scored, working = time.time(), set(), [], 0
    for url in FEEDS:
        try:
            items = list(ET.fromstring(fetch(url, tries=1)).iter("item"))
        except (OSError, ET.ParseError) as e:
            print(f"  ! news feed skipped: {urllib.parse.urlparse(url).netloc} ({e})")
            continue
        working += 1
        for item in items:
            title = (item.findtext("title") or "").strip()
            try:
                when = published(item)
            except (TypeError, ValueError):
                continue
            age = max(0.0, (now - when) / 3600)
            if not title or title.lower() in seen or age > NEWS_HOURS:
                continue
            seen.add(title.lower())
            if mentions(coin, title):
                scored.append((0.5 ** (age / NEWS_HALF_LIFE), score_headline(title), title))
    if not working:
        raise OSError("no news feed could be reached")
    weight = sum(w for w, _, _ in scored)
    score = sum(w * s for w, s, _ in scored) / (weight + 1) if scored else 0.0
    top = sorted(scored, key=lambda x: -abs(x[0] * x[1]))[:3]
    return score, f"{len(scored)} headlines about {coin}", [(s, t) for _, s, t in top if s]


def combine(scores):
    return sum(WEIGHTS[k] * scores.get(k, 0.0) for k in WEIGHTS)


# ---------------------------------------------------------------- paper account
class Account:
    """The same rules drive both the backtest and live paper trading."""

    def __init__(self, state=None):
        self.cash, self.coins, self.stop, self.cost = START_CASH, 0.0, 0.0, 0.0
        self.peak, self.cooldown_until, self.trades = START_CASH, 0, []
        if state:
            self.__dict__.update(state)

    def equity(self, price):
        return self.cash + self.coins * price

    def buy(self, t, price, atr):
        spend = self.equity(price) * POSITION_SIZE
        fill = price * (1 + SLIPPAGE)
        self.coins = spend * (1 - FEE) / fill
        self.cash -= spend
        self.cost = spend
        self.stop = fill - STOP_ATR * atr
        self.trades.append({"t": t, "side": "BUY", "price": fill})

    def sell(self, t, price, why):
        fill = price * (1 - SLIPPAGE)
        received = self.coins * fill * (1 - FEE)
        self.cash += received
        self.trades.append({"t": t, "side": "SELL", "price": fill, "why": why,
                            "profit": received - self.cost})
        self.coins = 0.0
        if why == "stop-loss":
            self.cooldown_until = t + COOLDOWN_HOURS * HOUR_MS

    def check_stop(self, t, price):
        if self.coins and price <= self.stop:
            self.sell(t, price, "stop-loss")
            return True
        return False

    def act(self, t, price, score, atr):
        """Apply the buy/sell rules and describe what happened."""
        value = self.equity(price)
        self.peak = max(self.peak, value)
        if self.coins:
            if score <= SELL_AT:
                self.sell(t, price, "signal")
                return "SOLD"
            return "holding"
        if score < BUY_AT:
            return "waiting"
        if value < self.peak * (1 - MAX_DRAWDOWN):
            return "buy blocked: maximum drawdown reached"
        if t < self.cooldown_until:
            return "buy blocked: cooling down after a stop-loss"
        self.buy(t, price, atr)
        return "BOUGHT"


def files(coin):
    return f"paper_{coin}.json", f"signals_{coin}.csv"


def load_account(coin):
    path = files(coin)[0]
    if not os.path.exists(path):
        return Account()
    with open(path) as f:
        return Account(json.load(f))


def save_account(coin, account):
    path = files(coin)[0]
    with open(path + ".tmp", "w") as f:
        json.dump(account.__dict__, f, indent=1)
    os.replace(path + ".tmp", path)


# ---------------------------------------------------------------- commands
def read_market(coin, whale_usd):
    candles = get_candles(coin, 500)
    now = int(time.time() * 1000)
    closed = add_indicators([c for c in candles if c["t"] + HOUR_MS <= now])
    if len(closed) < 100:
        raise ValueError(f"not enough price history for {coin}")
    if now - candles[-1]["t"] > 2 * HOUR_MS:
        raise ValueError("price data is out of date")
    price, last = candles[-1]["close"], closed[-1]
    scores, notes, headlines = {"trend": last["trend"]}, {"trend": "24h vs 72h average"}, []
    try:
        scores["whales"], notes["whales"] = whale_score(coin, whale_usd)
    except (OSError, ValueError, KeyError) as e:
        notes["whales"] = f"unavailable, counted as 0 ({e})"
    try:
        scores["news"], notes["news"], headlines = news_score(coin)
    except OSError as e:
        notes["news"] = f"unavailable, counted as 0 ({e})"
    return {"t": now, "price": price, "atr": last["atr"], "scores": scores,
            "score": combine(scores), "notes": notes, "headlines": headlines}


def show(coin, m):
    verdict = "BUY" if m["score"] >= BUY_AT else "SELL" if m["score"] <= SELL_AT else "HOLD"
    print(f"\n{time.strftime('%Y-%m-%d %H:%M')}  {coin}  ${m['price']:,.6g}"
          f"  ->  {verdict}  (score {m['score']:+.2f})")
    for k in WEIGHTS:
        print(f"  {k:<7}{m['scores'].get(k, 0):+.2f}   {m['notes'][k]}")
    for s, title in m["headlines"]:
        print(f"    {s:+.2f}  {title}")


def cmd_signal(a):
    show(a.coin, read_market(a.coin, a.whale_usd))
    print("\nAn experimental score, not advice.")


def cmd_run(a):
    account, log = load_account(a.coin), files(a.coin)[1]
    print(f"Paper trading {a.coin} every {a.minutes} min. Ctrl+C to stop.")
    while True:
        try:
            m = read_market(a.coin, a.whale_usd)
            show(a.coin, m)
            result = ("STOP-LOSS HIT" if account.check_stop(m["t"], m["price"])
                      else account.act(m["t"], m["price"], m["score"], m["atr"]))
            save_account(a.coin, account)
            is_new = not os.path.exists(log)
            with open(log, "a", newline="") as f:
                w = csv.writer(f)
                if is_new:
                    w.writerow(["t", "price", "score", *WEIGHTS])
                w.writerow([m["t"], m["price"], round(m["score"], 4),
                            *(round(m["scores"][k], 4) if k in m["scores"] else ""
                              for k in WEIGHTS)])
            print(f"  {result} | paper account ${account.equity(m['price']):,.2f}")
        except (OSError, ValueError) as e:
            print(f"  ! skipped this round: {e}")
        time.sleep(a.minutes * 60)


def simulate(candles):
    """Decide on a candle's close, trade at the NEXT candle's open."""
    account, curve = Account(), []
    for prev, c in zip(candles, candles[1:]):
        score = combine({"trend": prev["trend"], "whales": flow_score(prev)})
        account.act(c["t"], c["open"], score, prev["atr"])
        if account.coins and c["low"] <= account.stop:
            account.check_stop(c["t"], min(c["open"], account.stop))
        curve.append(account.equity(c["close"]))
    return account, curve


def summarise(label, candles):
    account, curve = simulate(candles)
    peak = worst = 0.0
    for v in curve:
        peak = max(peak, v)
        worst = max(worst, 1 - v / peak)
    sells = [t for t in account.trades if t["side"] == "SELL"]
    wins = sum(t["profit"] > 0 for t in sells)
    hold = candles[-1]["close"] / candles[1]["open"] - 1
    print(f"{label:<13}{curve[-1] / START_CASH - 1:>+8.1%}{hold * POSITION_SIZE:>+13.1%}"
          f"{hold:>+11.1%}{worst:>10.1%}{len(sells):>8}"
          f"{(f'{wins / len(sells):.0%}' if sells else '-'):>7}")


def cmd_backtest(a):
    warmup = 200
    candles = add_indicators(get_candles(a.coin, a.days * 24 + warmup))[:-1]
    if len(candles) < warmup + 200:
        sys.exit("Not enough history for that coin.")
    candles = candles[warmup:]
    half = len(candles) // 2
    print(f"\n{a.coin}, {len(candles) // 24} days, fees and slippage included\n")
    print(f"{'':<13}{'bot':>8}{'hold ' + format(POSITION_SIZE, '.0%'):>13}{'hold 100%':>11}"
          f"{'max drop':>10}{'trades':>8}{'wins':>7}")
    summarise("whole period", candles)
    summarise("first half", candles[:half])
    summarise("second half", candles[half:])
    print("\nNews is NOT tested here (the feeds have no archive), and whales are"
          "\napproximated by hourly buy/sell volume. If you tweak settings until this"
          "\nlooks good, you are fitting the past, not predicting the future.")


def cmd_report(a):
    if not os.path.exists(files(a.coin)[0]):
        sys.exit("No paper account yet. Start one with: run")
    account, price = load_account(a.coin), get_candles(a.coin, 3)[-1]["close"]
    value = account.equity(price)
    print(f"\n{a.coin} paper account: ${value:,.2f} ({value / START_CASH - 1:+.2%})")
    print(f"Open position: ${account.coins * price:,.2f}\n")
    for t in account.trades[-15:]:
        extra = f"  {t['profit']:+.2f} ({t['why']})" if t["side"] == "SELL" else ""
        print(f"  {time.strftime('%Y-%m-%d %H:%M', time.localtime(t['t'] / 1000))}"
              f"  {t['side']:<4} ${t['price']:,.6g}{extra}")


def correlation(xs, ys):
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy) if sx and sy else 0.0


def cmd_evaluate(a):
    log = files(a.coin)[1]
    if not os.path.exists(log):
        sys.exit("No signals logged yet. Leave 'run' going for a few weeks first.")
    with open(log, newline="") as f:
        rows = list(csv.DictReader(f))
    hours = int((time.time() * 1000 - int(rows[0]["t"])) / HOUR_MS) + 2
    opens = {c["t"]: c["open"] for c in get_candles(a.coin, hours)}
    print(f"\nDid each score predict {a.coin}'s move over the next {a.hours}h?\n")
    print(f"{'':<8}{'readings':>9}{'right way':>11}{'correlation':>13}")
    for k in ["score", *WEIGHTS]:
        xs, ys = [], []
        for r in rows:
            later = opens.get((int(r["t"]) // HOUR_MS + a.hours) * HOUR_MS)
            if later and r[k] != "" and float(r[k]) != 0:
                xs.append(float(r[k]))
                ys.append(later / float(r["price"]) - 1)
        if len(xs) < 30:
            print(f"{k:<8}{len(xs):>9}   too few readings to judge")
            continue
        right = sum((x > 0) == (y > 0) for x, y in zip(xs, ys)) / len(xs)
        print(f"{k:<8}{len(xs):>9}{right:>11.0%}{correlation(xs, ys):>+13.2f}")
    print("\n50% and 0.00 mean no better than a coin flip. Readings close together"
          "\noverlap, so you need weeks of data, not hundreds of rows from one day.")


def main():
    p = argparse.ArgumentParser(description="Crypto signal bot (paper trading only)")
    p.add_argument("command", choices=["signal", "backtest", "run", "report", "evaluate"])
    p.add_argument("--coin", default="BTC", type=str.upper)
    p.add_argument("--days", default=365, type=int, help="backtest length")
    p.add_argument("--minutes", default=15, type=int, help="gap between checks in run")
    p.add_argument("--hours", default=24, type=int, help="how far ahead evaluate looks")
    p.add_argument("--whale-usd", default=WHALE_USD, type=float,
                   help="smallest whale order; lower it for small coins")
    a = p.parse_args()
    if not a.coin.isalnum() or min(a.days, a.minutes, a.hours, a.whale_usd) <= 0:
        p.error("coin must be letters/numbers, and the numbers must be above 0")
    try:
        globals()[f"cmd_{a.command}"](a)
    except KeyboardInterrupt:
        print("\nStopped. The paper account is saved.")
    except (OSError, ValueError) as e:
        sys.exit(f"Could not finish: {e}\nCheck your connection and that {a.coin}USDT exists.")


if __name__ == "__main__":
    main()
