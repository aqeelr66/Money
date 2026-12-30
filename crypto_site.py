#!/usr/bin/env python3
"""
Live website for crypto_bot.py - PAPER TRADING ONLY, no real money.

Put this file in the same folder as crypto_bot.py, then run:

    python crypto_site.py

Your browser opens http://localhost:8000. Keep the terminal window open:
the site and the bot stop when you press Ctrl+C or close it.

To put it online, see README.md. A host that sets PORT gets a public site.
Set DATA_DIR to a permanent disk to keep the paper accounts after a restart.

    prices       every 5 seconds
    news feeds   every 60 seconds; a new headline is scored immediately
    whales/trend every 60 seconds
"""
import argparse
import csv
import json
import os
import threading
import time
import urllib.parse
import webbrowser
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import crypto_bot as bot
except ModuleNotFoundError:
    raise SystemExit("crypto_bot.py must be in the same folder as this file.")

# coin -> smallest order (in dollars) that counts as a whale
COINS = {"BTC": 100_000, "ETH": 100_000, "SOL": 50_000, "XRP": 50_000, "DOGE": 25_000}
PRICE_SECONDS, NEWS_SECONDS, MARKET_SECONDS = 5, 60, 60
LOG_MINUTES = 15
FULL_SECONDS = 30        # full page data; prices go out in between
MAX_VIEWERS = 40
DATA_DIR = os.environ.get("DATA_DIR", ".")
STALE_SECONDS = 300      # never trade on data older than this


_bot_files = bot.files
bot.files = lambda coin: tuple(os.path.join(DATA_DIR, name) for name in _bot_files(coin))


class Hub:
    """Holds everything the page shows and tells browsers when it changes."""

    def __init__(self):
        self.changed = threading.Condition(threading.RLock())
        self.version = 0         # goes up with any change
        self.urgent = 0          # goes up with a new headline or trade
        self.tick = 0            # goes up with each price update
        self.news, self.feeds, self.news_checked = {}, {}, 0
        self.market = {c: {"price": None, "price_at": 0, "market_at": 0, "trend": 0.0,
                           "atr": 0.0, "whales": None, "whale_note": "loading",
                           "candles": [], "error": "", "status": "starting"} for c in COINS}
        self.accounts = {c: bot.load_account(c) for c in COINS}
        self.logged = dict.fromkeys(COINS, 0)

    def notify(self, urgent=False, tick=False):
        with self.changed:
            self.version += not tick
            self.urgent += urgent
            self.tick += tick
            self.changed.notify_all()

    # ------------------------------------------------------------ scoring
    def news_for(self, coin):
        """Weighted average of this coin's headlines; newer ones count more."""
        now, weight, total, count = time.time(), 0.0, 0.0, 0
        for n in self.news.values():
            age = max(0.0, (now - n["t"]) / 3600)
            if coin in n["coins"] and age <= bot.NEWS_HOURS:
                w = 0.5 ** (age / bot.NEWS_HALF_LIFE)
                weight, total, count = weight + w, total + w * n["score"], count + 1
        return (total / (weight + 1) if count else 0.0), count

    def scores(self, coin):
        m = self.market[coin]
        return {"trend": m["trend"], "news": self.news_for(coin)[0],
                "whales": m["whales"] or 0.0}

    def decide(self, coin):
        """Re-score a coin and let its paper account act on the result."""
        with self.changed:
            m, account, now = self.market[coin], self.accounts[coin], time.time()
            if not m["market_at"] or now - min(m["price_at"], m["market_at"]) > STALE_SECONDS:
                m["status"] = "paused: waiting for fresh data"
                return
            scores, t = self.scores(coin), int(now * 1000)
            total, before = bot.combine(scores), len(account.trades)
            m["status"] = ("stop-loss hit" if account.check_stop(t, m["price"])
                           else account.act(t, m["price"], total, m["atr"]))
            bot.save_account(coin, account)
            if len(account.trades) > before:
                self.notify(urgent=True)
            if now - self.logged[coin] >= LOG_MINUTES * 60 or len(account.trades) > before:
                self.logged[coin] = now
                self.log(coin, t, m, total, scores)

    def log(self, coin, t, m, total, scores):
        """Same format as crypto_bot.py, so its 'evaluate' command can read it."""
        path = bot.files(coin)[1]
        is_new = not os.path.exists(path)
        known = {"trend": True, "whales": m["whales"] is not None,
                 "news": any(self.feeds.values())}
        with open(path, "a", newline="") as f:
            w = csv.writer(f)
            if is_new:
                w.writerow(["t", "price", "score", *bot.WEIGHTS])
            w.writerow([t, m["price"], round(total, 4),
                        *(round(scores[k], 4) if known[k] else "" for k in bot.WEIGHTS)])

    # ------------------------------------------------------------ data in
    def update_prices(self):
        symbols = json.dumps([c + "USDT" for c in COINS], separators=(",", ":"))
        rows = bot.api("ticker/price", symbols=symbols)
        with self.changed:
            for r in rows:
                coin = r["symbol"][:-4]
                m = self.market[coin]
                m["price"], m["price_at"] = float(r["price"]), time.time()
                if self.accounts[coin].check_stop(int(time.time() * 1000), m["price"]):
                    m["status"] = "stop-loss hit"
                    bot.save_account(coin, self.accounts[coin])
                    self.notify(urgent=True)
        self.notify(tick=True)

    def update_market(self, coin):
        candles = bot.get_candles(coin, 500)
        now = time.time() * 1000
        closed = bot.add_indicators([c for c in candles if c["t"] + bot.HOUR_MS <= now])
        if len(closed) < 100 or now - candles[-1]["t"] > 2 * bot.HOUR_MS:
            raise ValueError("price history is missing or out of date")
        try:
            whales, note = bot.whale_score(coin, COINS[coin])
        except (OSError, ValueError, KeyError):
            whales, note = None, "unavailable, counted as 0"
        with self.changed:
            m = self.market[coin]
            m.update(trend=closed[-1]["trend"], atr=closed[-1]["atr"], whales=whales,
                     whale_note=note, market_at=time.time(), error="",
                     candles=[[c["t"] + bot.HOUR_MS, c["close"]] for c in closed[-168:]])
            if not m["price_at"]:
                m["price"], m["price_at"] = candles[-1]["close"], time.time()
        self.decide(coin)
        self.notify()

    def update_news(self):
        """Read every feed. Returns the headlines not seen before."""
        found, first_load = [], not self.news_checked
        for url in bot.FEEDS:
            source = urllib.parse.urlparse(url).netloc.removeprefix("www.")
            try:
                items = list(ET.fromstring(bot.fetch(url, tries=1)).iter("item"))
                ok = bool(items)
            except (OSError, ET.ParseError):
                items, ok = [], False
            self.feeds[source] = ok
            for item in items:
                title = " ".join((item.findtext("title") or "").split())
                link = (item.findtext("link") or "").strip()
                try:
                    when = bot.published(item)
                except (TypeError, ValueError):
                    continue
                now = time.time()
                if (not title or title.lower() in self.news
                        or now - when > bot.NEWS_HOURS * 3600):
                    continue
                entry = {"title": title, "source": source, "t": min(when, now),
                         "link": link if link.startswith(("https://", "http://")) else "",
                         "score": bot.score_headline(title),
                         "coins": [c for c in COINS if bot.mentions(c, title)],
                         "found": 0 if first_load else now}
                with self.changed:
                    self.news[title.lower()] = entry
                found.append(entry)
        with self.changed:
            self.news_checked = time.time()
            limit = time.time() - bot.NEWS_HOURS * 3600
            self.news = {k: n for k, n in self.news.items() if n["t"] > limit}
        for coin in {c for n in found for c in n["coins"]}:
            self.decide(coin)            # react to the headline straight away
        self.notify(urgent=bool(found))
        return found

    # ------------------------------------------------------------ data out
    def prices(self):
        with self.changed:
            return {c: {"price": m["price"], "equity": self.accounts[c].equity(m["price"]),
                        "position": self.accounts[c].coins * m["price"]}
                    for c, m in self.market.items() if m["price"]}

    def snapshot(self):
        with self.changed:
            coins = {}
            for c, m in self.market.items():
                a, price = self.accounts[c], m["price"]
                s, (_, count) = self.scores(c), self.news_for(c)
                total = bot.combine(s)
                verdict = ("" if not m["market_at"] else "Buy" if total >= bot.BUY_AT
                           else "Sell" if total <= bot.SELL_AT else "Hold")
                coins[c] = {
                    "price": price, "verdict": verdict, "score": total, "parts": s,
                    "notes": {"trend": "24h average price vs 72h average",
                              "news": f"{count} headline{'' if count == 1 else 's'} in 24h",
                              "whales": m["whale_note"]},
                    "candles": m["candles"], "status": m["status"], "error": m["error"],
                    "equity": a.equity(price) if price else a.cash,
                    "position": a.coins * price if price else 0,
                    "stop": a.stop if a.coins else None, "trades": a.trades[-50:]}
            return {"coins": coins, "news_checked": self.news_checked, "feeds": self.feeds,
                    "start": bot.START_CASH, "buy_at": bot.BUY_AT, "sell_at": bot.SELL_AT,
                    "weights": bot.WEIGHTS, "now": time.time(),
                    "news": sorted(self.news.values(), key=lambda n: -n["t"])[:120]}


def repeat(job, seconds, on_error):
    while True:
        try:
            job()
        except Exception as e:           # one bad response must not stop the site
            on_error(e)
        time.sleep(seconds)


def start_workers(hub):
    def market_error(coin):
        def handle(e):
            with hub.changed:
                hub.market[coin]["error"] = f"{type(e).__name__}: {e}"
            hub.decide(coin)
            hub.notify()
        return handle

    jobs = [(hub.update_news, NEWS_SECONDS, lambda e: print("news:", e)),
            (hub.update_prices, PRICE_SECONDS, lambda e: print("prices:", e))]
    jobs += [(lambda c=c: hub.update_market(c), MARKET_SECONDS, market_error(c)) for c in COINS]
    for job in jobs:
        threading.Thread(target=repeat, args=job, daemon=True).start()


def backtest(coin, days):
    warmup = 200
    candles = bot.add_indicators(bot.get_candles(coin, days * 24 + warmup))[:-1][warmup:]
    if len(candles) < 200:
        raise ValueError("not enough price history")

    def stats(label, part):
        account, curve = bot.simulate(part)
        peak = drop = 0.0
        for v in curve:
            peak = max(peak, v)
            drop = max(drop, 1 - v / peak)
        sells = [t for t in account.trades if t["side"] == "SELL"]
        hold = part[-1]["close"] / part[1]["open"] - 1
        return {"label": label, "bot": curve[-1] / bot.START_CASH - 1,
                "hold": hold * bot.POSITION_SIZE, "drop": drop, "trades": len(sells),
                "wins": sum(t["profit"] > 0 for t in sells) / len(sells) if sells else None}

    half = len(candles) // 2
    return [stats("Whole period", candles), stats("First half", candles[:half]),
            stats("Second half", candles[half:])]


_backtests, _backtest_lock = {}, threading.Lock()


def cached_backtest(coin, days):
    """One at a time, remembered for an hour, so visitors can't overload it."""
    with _backtest_lock:
        when, rows = _backtests.get((coin, days), (0, None))
        if time.time() - when > 3600:
            rows = backtest(coin, days)
            _backtests[coin, days] = (time.time(), rows)
        return rows


def make_handler(hub):
    viewers = threading.BoundedSemaphore(MAX_VIEWERS)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, kind, body):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            try:
                if url.path == "/":
                    self.reply(200, "text/html", PAGE)
                elif url.path == "/health":
                    self.reply(200, "text/plain", "ok")
                elif url.path == "/events":
                    if not viewers.acquire(blocking=False):
                        return self.reply(503, "text/plain", "Too many viewers")
                    try:
                        self.stream()
                    finally:
                        viewers.release()
                elif url.path == "/backtest":
                    q = urllib.parse.parse_qs(url.query)
                    coin, days = q.get("coin", [""])[0], q.get("days", [""])[0]
                    if coin not in COINS or days not in ("90", "365", "730"):
                        return self.reply(400, "application/json", '{"error":"bad request"}')
                    try:
                        body = {"rows": cached_backtest(coin, int(days))}
                    except (OSError, ValueError) as e:
                        body = {"error": str(e)}
                    self.reply(200, "application/json", json.dumps(body))
                else:
                    self.reply(404, "text/plain", "Not found")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass                     # the browser tab was closed

        def stream(self):
            """Server-sent events: push a snapshot whenever something changes."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            tick = urgent = version = -1
            sent = 0
            while True:
                with hub.changed:
                    hub.changed.wait_for(
                        lambda: hub.tick != tick or hub.urgent != urgent, timeout=15)
                    loading = not all(m["market_at"] for m in hub.market.values())
                    due = time.time() - sent >= (PRICE_SECONDS if loading else FULL_SECONDS)
                    full = hub.urgent != urgent or (hub.version != version and due)
                    tick, urgent = hub.tick, hub.urgent
                    if full:
                        version, sent = hub.version, time.time()
                        message = f"data: {json.dumps(hub.snapshot())}\n\n"
                    else:
                        message = f"event: prices\ndata: {json.dumps(hub.prices())}\n\n"
                self.wfile.write(message.encode())
                self.wfile.flush()

    return Handler


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Crypto paper trader</title>
<link rel="icon" href="data:,">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600&family=Space+Grotesk:wght@600&display=swap">
<style>
:root{color-scheme:light dark;--bg:light-dark(#fff,#0a0d18);--ink:light-dark(#10131c,#eef0f7);--soft:light-dark(#565d70,#a3abc0);
--zone:light-dark(#eef2ff,#151b2e);--line:light-dark(#ccd4ea,#2c3550);--up:light-dark(#1240e0,#7d9bff);--down:light-dark(#c22f1d,#ff8069);--strip:#1240e0}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 Inter,system-ui,sans-serif;font-variant-numeric:tabular-nums}
h1,h2,.big{font-family:"Space Grotesk",Inter,sans-serif;font-weight:600;line-height:1.1;margin:0}
h2{font-size:22px;margin-bottom:14px}p{margin:0}small,.soft{font-size:14px;color:var(--soft)}
.wrap{max-width:1240px;margin:auto;padding:0 max(16px,3vw)}
header{background:var(--strip);color:#fff;padding:18px 0 26px}
.top{display:flex;flex-wrap:wrap;gap:8px 20px;align-items:center;justify-content:space-between}
h1{font-size:20px}#live{font-size:14px}
button,select{font:inherit;min-height:44px;border-radius:4px;border:1px solid var(--line);background:var(--bg);color:var(--ink);padding:0 16px;cursor:pointer}
:focus-visible{outline:3px solid #ffb400;outline-offset:2px}
#tabs{display:flex;flex-wrap:wrap;gap:6px;margin:16px 0 22px}
#tabs button{background:none;color:#fff;border-color:#ffffff70}#tabs button[aria-pressed=true]{background:#fff;color:#1240e0;font-weight:600}
.hero{display:flex;flex-wrap:wrap;gap:12px 48px;align-items:end}.hero .big{font-size:clamp(34px,6vw,52px)}.hero p{font-size:14px}
main{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(0,1fr);gap:36px;padding-block:30px 48px}
section{margin-bottom:36px}
#chart{display:block;width:100%;height:270px;touch-action:pan-y}#chart text{font-size:13px;fill:var(--soft)}
.plot{position:relative}#tip{position:absolute;top:0;pointer-events:none;background:var(--ink);color:var(--bg);font-size:13px;padding:4px 8px;border-radius:4px;white-space:nowrap}
.part{display:grid;grid-template-columns:92px minmax(0,1fr) 52px;gap:2px 12px;align-items:center;margin-bottom:14px}.part small{grid-column:2/4}
.part b:last-of-type{text-align:right}
.track{height:14px;background:var(--zone);position:relative}.track::after{content:"";position:absolute;left:50%;top:-3px;bottom:-3px;width:1px;background:var(--soft)}
.track i{position:absolute;top:0;bottom:0}
#news{list-style:none;margin:0;padding:0;max-height:820px;overflow:auto}
#news li{padding:11px 10px;border-bottom:1px solid var(--line)}#news li.new{background:var(--zone)}
#news a{color:inherit;text-decoration:none;font-weight:600}#news a:hover{text-decoration:underline}
.pos{color:var(--up)}.neg{color:var(--down)}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:14px}
.figs{display:flex;flex-wrap:wrap;gap:14px 40px;margin-bottom:16px}.figs .big{font-size:28px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}th,td{text-align:right;padding:8px 6px;border-bottom:1px solid var(--line)}
th{font-weight:400;color:var(--soft)}th:first-child,td:first-child{text-align:left}
#problem{background:var(--down);color:var(--bg);padding:10px 0;font-size:15px}
footer{border-top:1px solid var(--line);padding:20px 0 40px}
@media(max-width:820px){main{grid-template-columns:minmax(0,1fr);gap:0}#news{max-height:520px}}
</style></head><body>
<header><div class="wrap">
<div class="top"><h1>Crypto paper trader</h1><span id="live">Connecting</span></div>
<div id="tabs" role="group" aria-label="Coin"></div>
<div class="hero"><div><p>Signal now</p><div class="big" id="verdict">Loading</div></div>
<div><p id="pair">Price</p><div class="big" id="price">-</div></div>
<div><p id="rule"></p><div class="big" id="score">-</div></div></div>
</div></header>
<div id="problem" role="alert" hidden><div class="wrap"></div></div>
<div class="wrap"><main><div>
<section><h2>Price, last 7 days</h2><div class="plot"><svg id="chart" role="img" aria-label="Hourly closing price over the last 7 days"></svg><div id="tip" hidden></div></div></section>
<section><h2>Why it says that</h2><div id="parts"></div></section>
<section><h2>Paper account</h2><div class="figs" id="figs"></div><div class="scroll"><table id="trades"></table></div></section>
<section><h2>Test the rules on past prices</h2><div class="row"><select id="days" aria-label="Backtest length"><option value="90">90 days</option><option value="365" selected>1 year</option><option value="730">2 years</option></select><button id="go">Run backtest</button></div>
<div class="scroll"><table id="bt"></table></div><p class="soft" id="btnote">Leaves out news, because the feeds have no archive. Whale activity is estimated from hourly buying and selling volume.</p></section>
</div><div><section><h2>News</h2><div class="row"><select id="filter" aria-label="Which headlines"><option value="coin">This coin</option><option value="all">All crypto</option></select><small id="checked"></small></div>
<ul id="news"></ul></section></div></main></div>
<footer><div class="wrap soft">Pretend money only. The signals are experimental and are not financial advice. Prices and trades: Binance public data. Keyword scoring can misread a headline, so read the story.</div></footer>
<script>{
const $=i=>document.getElementById(i);let S=null,coin='BTC',lastMsg=0,unread=0;
try{coin=localStorage.getItem('coin')||coin}catch{}
const el=(tag,text,cls)=>{const e=document.createElement(tag);if(text!=null)e.textContent=text;if(cls)e.className=cls;return e};
const money=(n,d)=>n==null?'-':'$'+n.toLocaleString('en-US',d!=null?{minimumFractionDigits:d,maximumFractionDigits:d}:n>=1000?{maximumFractionDigits:0}:{maximumSignificantDigits:5});
const signed=n=>(n<0?'\u2212':'+')+Math.abs(n).toFixed(2),pct=n=>(n<0?'\u2212':'+')+(Math.abs(n)*100).toFixed(1)+'%';
const cls=n=>n>0?'pos':n<0?'neg':'';
const ago=t=>{const m=Math.max(0,Math.round((Date.now()/1000-t)/60));return m<1?'just now':m<60?m+' min ago':Math.round(m/60)+' h ago'};
const when=t=>new Date(t).toLocaleString([],{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});
function table(t,head,rows){t.replaceChildren();const h=t.insertRow();head.forEach(x=>h.append(el('th',x)));rows.forEach(r=>{const w=t.insertRow();r.forEach(x=>w.append(x instanceof Node?x:el('td',x)))})}
let hover=null;
function chart(){const svg=$('chart'),c=S&&S.coins[coin];svg.replaceChildren();$('tip').hidden=true;if(!c||c.candles.length<2)return;
 const W=svg.clientWidth,H=270,R=88,B=26,T=26,d=c.candles,ys=d.map(p=>p[1]),lo=Math.min(...ys),hi=Math.max(...ys),t0=d[0][0],t1=d.at(-1)[0],pad=(hi-lo)*.06||hi*.01;
 const x=t=>(t-t0)/(t1-t0)*(W-R),y=v=>T+(hi+pad-v)/(hi-lo+2*pad)*(H-T-B);
 const add=(n,a,text)=>{const e=document.createElementNS('http://www.w3.org/2000/svg',n);for(const k in a)e.setAttribute(k,a[k]);if(text!=null)e.textContent=text;svg.append(e);return e};
 for(const v of[lo,(lo+hi)/2,hi]){add('line',{x1:0,x2:W-R,y1:y(v),y2:y(v),stroke:'var(--line)'});add('text',{x:W-R+8,y:y(v)+4},money(v))}
 for(let i=12;i<d.length;i+=W<500?72:36){const X=x(d[i][0]);if(X<W-R-40)add('text',{x:X,y:H-6},new Date(d[i][0]).toLocaleDateString([],{day:'numeric',month:'short'}))}
 add('path',{d:'M'+d.map(p=>x(p[0]).toFixed(1)+' '+y(p[1]).toFixed(1)).join('L'),fill:'none',stroke:'var(--up)','stroke-width':2,'stroke-linejoin':'round'});
 c.trades.filter(t=>t.t>=t0).forEach(t=>{const X=x(Math.min(t.t,t1)),Y=Math.max(T,Math.min(H-B,y(t.price))),buy=t.side==='BUY';add('circle',{cx:X,cy:Y,r:5,fill:buy?'var(--up)':'var(--down)',stroke:'var(--bg)','stroke-width':2});add('text',{x:X,y:buy?Y+20:Y-10,'text-anchor':X>W-R-20?'end':'middle'},buy?'Buy':'Sell')});
 if(hover!=null){const p=d[Math.max(0,Math.min(d.length-1,Math.round(hover/(W-R)*(d.length-1))))],X=x(p[0]);add('line',{x1:X,x2:X,y1:T,y2:H-B,stroke:'var(--soft)'});add('circle',{cx:X,cy:y(p[1]),r:4,fill:'var(--up)'});
 const tip=$('tip');tip.hidden=false;tip.textContent=money(p[1])+'  '+when(p[0]);tip.style.left=Math.max(0,Math.min(W-tip.offsetWidth,X-tip.offsetWidth/2))+'px'}}
function draw(){if(!S)return;if(!S.coins[coin])coin=Object.keys(S.coins)[0];const c=S.coins[coin];
 if($('tabs').children.length!==Object.keys(S.coins).length)$('tabs').replaceChildren(...Object.keys(S.coins).map(k=>{const b=el('button',k);b.dataset.c=k;b.onclick=()=>{coin=k;try{localStorage.setItem('coin',k)}catch{}$('bt').replaceChildren();draw()};return b}));
 for(const b of $('tabs').children){b.setAttribute('aria-pressed',b.dataset.c===coin);const v=S.coins[b.dataset.c].verdict;b.textContent=b.dataset.c+(v?' '+v.toLowerCase():'')}
 $('verdict').textContent=c.verdict||'Loading';$('price').textContent=money(c.price);$('pair').textContent=coin+' price';
 $('score').textContent=c.verdict?signed(c.score):'-';$('rule').textContent='Score (buy at '+signed(S.buy_at)+', sell at '+signed(S.sell_at)+')';
 document.title=(unread?'('+unread+' new) ':'')+coin+' '+(c.verdict||'...')+' '+money(c.price);
 const err=c.error&&'Could not load '+coin+' market data. Retrying every minute. ('+c.error+')';$('problem').hidden=!err;$('problem').firstChild.textContent=err||'';
 $('parts').replaceChildren(...Object.keys(S.weights).map(k=>{const v=c.parts[k],r=el('div',null,'part'),t=el('div',null,'track'),i=el('i');i.style.cssText='width:'+Math.abs(v)*50+'%;'+(v<0?'right':'left')+':50%;background:var(--'+(v<0?'down':'up')+')';t.append(i);r.append(el('b',k[0].toUpperCase()+k.slice(1)),t,el('b',signed(v),cls(v)),el('small',c.notes[k]+' · counts for '+Math.round(S.weights[k]*100)+'%'));return r}));
 const f=(a,b,k)=>{const d=el('div');d.append(el('small',a),el('div',b,'big '+(k||'')));return d},g=c.equity/S.start-1;
 $('figs').replaceChildren(f('Value, from '+money(S.start,0),money(c.equity,2)),f('Change',pct(g),cls(g)),f('In '+coin+' now',money(c.position,2)),f('Bot status',c.status[0].toUpperCase()+c.status.slice(1).toLowerCase()));
 if(c.trades.length)table($('trades'),['Trade','Time','Price','Result'],c.trades.slice(-12).reverse().map(t=>[t.side==='BUY'?'Buy':'Sell',when(t.t),money(t.price),t.side==='SELL'?el('td',signed(t.profit)+' ('+t.why+')',cls(t.profit)):'']));else table($('trades'),['No '+coin+' trades yet. The bot buys when the score reaches '+signed(S.buy_at)+'.'],[]);
 news();chart()}
function news(){const list=S.news.filter(n=>$('filter').value==='all'||n.coins.includes(coin)),down=Object.entries(S.feeds).filter(x=>!x[1]).map(x=>x[0]);
 $('checked').textContent=S.news_checked?'Checked '+ago(S.news_checked)+(down.length?'. Not responding: '+down.join(', '):''):'Loading';
 const top=$('news').scrollTop;$('news').replaceChildren(...(list.length?list.map(n=>{const li=el('li',null,n.found&&S.now-n.found<600?'new':''),a=el('a',n.title);if(n.link){a.href=n.link;a.target='_blank';a.rel='noopener noreferrer'}const m=el('small',(n.found&&S.now-n.found<600?'New · ':'')+n.source+' · '+ago(n.t)+' · ');m.append(el('span',n.score>0?'bullish '+signed(n.score):n.score<0?'bearish '+signed(n.score):'neutral',cls(n.score)));const d=el('div');d.append(m);li.append(a,d);return li}):[el('li',S.news_checked?'No headlines about '+coin+' in the last 24 hours.':'Loading headlines')]));$('news').scrollTop=top}
const es=new EventSource('/events');
es.onmessage=e=>{const old=S&&S.news_checked?new Set(S.news.map(n=>n.title)):null;S=JSON.parse(e.data);lastMsg=Date.now();if(old&&document.hidden)unread+=S.news.filter(n=>n.found&&!old.has(n.title)).length;draw()};
es.addEventListener('prices',e=>{lastMsg=Date.now();if(!S)return;for(const[k,v]of Object.entries(JSON.parse(e.data)))Object.assign(S.coins[k],v);draw()});
setInterval(()=>fetch('/health').catch(()=>{}),300000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){unread=0;draw()}});
setInterval(()=>{const ok=lastMsg&&Date.now()-lastMsg<30000&&es.readyState===1;$('live').textContent=ok?'Live':lastMsg?'Reconnecting':'Connecting'},1000);
$('filter').onchange=()=>S&&news();
$('chart').onpointermove=e=>{hover=e.clientX-$('chart').getBoundingClientRect().left;chart()};$('chart').onpointerleave=()=>{hover=null;chart()};
const ro=new ResizeObserver(chart);ro.observe($('chart'));
$('go').onclick=async()=>{const b=$('go'),k=coin;b.disabled=true;b.textContent='Running';try{const r=await(await fetch('/backtest?coin='+k+'&days='+$('days').value)).json();if(r.error)throw Error(r.error);if(k===coin)table($('bt'),[k,'Bot','Holding same amount','Worst drop','Trades','Wins'],r.rows.map(x=>[x.label,el('td',pct(x.bot),cls(x.bot)),pct(x.hold),(x.drop*100).toFixed(1)+'%',x.trades,x.wins==null?'-':Math.round(x.wins*100)+'%']))}catch(e){table($('bt'),['Backtest failed: '+e.message],[])}b.disabled=false;b.textContent='Run backtest'};
}</script></body></html>"""


def main():
    p = argparse.ArgumentParser(description="Live paper-trading website")
    online = "PORT" in os.environ
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    p.add_argument("--no-browser", action="store_true")
    a = p.parse_args()
    os.makedirs(DATA_DIR, exist_ok=True)
    hub = Hub()
    try:
        # 127.0.0.1 means only this computer can open the site.
        host = "0.0.0.0" if online else "127.0.0.1"
        server = ThreadingHTTPServer((host, a.port), make_handler(hub))
    except OSError as e:
        raise SystemExit(f"Could not use port {a.port} ({e}). Try: --port 8001")
    server.daemon_threads = True
    start_workers(hub)
    print(f"Site running at http://localhost:{a.port}  (Ctrl+C to stop)", flush=True)
    if not a.no_browser and not online:
        webbrowser.open(f"http://localhost:{a.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped. Paper accounts are saved.")


if __name__ == "__main__":
    main()
