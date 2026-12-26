#!/usr/bin/env python3
"""Tries report.html in a real browser without a window and takes pictures of it.

    python3 -m pip install playwright
    python3 -m playwright install --with-deps chromium
    python3 viewer/check_in_browser.py --pictures pictures

The reports are made here, with made-up prices. What the page says is compared with the file it was given: the
figures, the list of trades, the values at the pointer. Half a million points and a hundred thousand trades are
opened, scrolled and pointed at against the clock. Each kind of wrong file has to get its sentence.
Ends with 1 and a list when something is not as it should be. --browser firefox or webkit tries another browser,
once it is installed in the same way.
"""
import argparse
import json
import math
import os
import random
import re
import statistics
import sys
import tempfile
import time
import traceback
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from playwright.sync_api import sync_playwright

PAGE = Path(__file__).resolve().with_name("report.html")
CAPITAL = 10_000.0
MINUS = "\u2212"
OPEN_WITHIN, STEP_WITHIN = 3000, 100  # milliseconds


# ---- reports with made-up prices ---------------------------------------------------------------------

def make_report(bars, minutes, hold, rest, seed, swing, luck, fee, version="2.0.0"):
    """A run whose positions come by chance, unlucky at first and lucky later, with one still open at the end.
    Its numbers fit together as those of a real run do."""
    dice, step = random.Random(seed), minutes * 60_000
    begin = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    price, closed, side, left, quantity = 100.0, 0.0, 0, dice.randint(*rest), 60.0
    top = low_water = CAPITAL
    fall = fall_pct = rise = rise_pct = 0.0
    points, rows, trade, held = [], [], None, 0

    def leave(at, still_open):
        gain = side * (at - trade["entry_price"]) * quantity
        cost = (trade["entry_price"] + at) * quantity * fee
        rows.append({
            "n": len(rows) + 1, "side": "long" if side > 0 else "short", "entry_time": trade["entry_time"], "exit_time": begin + i * step,
            "entry_price": trade["entry_price"], "exit_price": at, "qty": quantity, "pnl": gain - cost,
            "pnl_pct": (gain - cost) / (trade["entry_price"] * quantity) * 100, "max_runup": trade["best"], "max_drawdown": trade["worst"],
            "commission": cost, "entry_bar_index": trade["bar"], "exit_bar_index": i, "open_at_end": still_open,
            "entry_incarnation": len(rows) + 1, "entry_commission": trade["entry_price"] * quantity * fee,
        })
        return gain

    for i in range(bars):
        opened = price
        if i >= bars - 5:
            left = 9 if side else 0
        if left == 0:
            if side:
                closed += leave(opened, False) - opened * quantity * fee
                side, left = 0, dice.randint(*rest)
            else:
                side, left = dice.choice((1, 1, -1)), dice.randint(*hold)
                trade = {"entry_price": opened, "entry_time": begin + i * step, "bar": i, "best": 0.0, "worst": 0.0}
                closed -= opened * quantity * fee
        left -= 1
        push = side * swing * (-luck if i < bars * 0.22 else luck)
        price = round(opened * math.exp(dice.gauss(push, swing) - math.log(opened / 100) * 0.002), 2)
        high = round(max(opened, price) * (1 + abs(dice.gauss(0, swing / 2))), 2)
        low = round(min(opened, price) * (1 - abs(dice.gauss(0, swing / 2))), 2)
        gain = 0.0
        if side:
            held += 1
            good, bad = (high, low) if side > 0 else (low, high)
            trade["best"] = max(trade["best"], side * (good - trade["entry_price"]) * quantity)
            trade["worst"] = max(trade["worst"], -side * (bad - trade["entry_price"]) * quantity)
            gain = side * (price - trade["entry_price"]) * quantity
            looks = [CAPITAL + closed + side * (at - trade["entry_price"]) * quantity for at in (bad, good, price)]
        else:
            looks = [CAPITAL + closed]
        for look in looks:
            top, low_water = max(top, look), min(low_water, look)
            fall, fall_pct = max(fall, top - look), max(fall_pct, (top - look) / top * 100)
            rise, rise_pct = max(rise, look - low_water), max(rise_pct, (look - low_water) / look * 100)
        points.append({"time_ms": begin + i * step, "equity": CAPITAL + closed + gain, "open_profit": gain})
    if side:
        leave(price, True)

    old = version.startswith("1.")

    def figures(*sides):
        """Version 1 counts the trade that is still open. Later ones count only the fee that was paid for its entry."""
        paid = 0.0 if old else sum(row["entry_commission"] for row in rows if row["open_at_end"] and row["side"] in sides)
        return block([row for row in rows if row["side"] in sides and (old or not row["open_at_end"])], paid)

    every = figures("long", "short")
    running = peak = deepest = 0.0
    for row in rows:
        running += row["pnl"]
        peak = max(peak, running)
        deepest = min(deepest, running - peak)
    months = {}
    for point in points:
        months[datetime.fromtimestamp(point["time_ms"] / 1000, timezone.utc).strftime("%Y-%m")] = point["equity"]
    ends = [CAPITAL, *months.values()]
    returns = [after / before - 1 for before, after in zip(ends, ends[1:])]
    sharpe = None
    if len(returns) > 1 and statistics.stdev(returns):
        sharpe = (statistics.mean(returns) - 0.02 / 12) / statistics.stdev(returns) * math.sqrt(12)
    time_text = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    first, last = points[0]["time_ms"], points[-1]["time_ms"]
    runtime = {"input_tf": "", "script_tf": str(minutes), "input_tf_seconds": minutes * 60, "script_tf_seconds": minutes * 60,
               "script_tf_ratio": 1, "needs_aggregation": False, "bar_magnifier": False}
    return {
        "engine": "pineforge",
        "input": {"ohlcv": "/in/ohlcv.csv", "bars": bars, "first_ts": first, "last_ts": last, "first_time": time_text(first), "last_time": time_text(last)},
        "applied_inputs": {"Fast length": "8", "Slow length": "21"}, "applied_overrides": {"default_qty_value": "60"}, "applied_runtime": runtime,
        "elapsed_seconds": 0.0312,
        "summary": {"total_trades": every["num_trades"], "wins": every["num_wins"], "losses": every["num_losses"],
                    "win_rate_pct": round(every["percent_profitable"], 4), "net_pnl": every["net_profit"], "avg_trade": every["avg_trade"],
                    "best_trade": every["largest_win"], "worst_trade": -every["largest_loss"], "max_drawdown": deepest, "bars_processed": bars},
        "diagnostics": {"input_bars_processed": bars, "script_bars_processed": bars, "bar_magnifier_enabled": False},
        "trades": rows,
        "metrics": {
            "all": every, "longs": figures("long"), "shorts": figures("short"),
            "equity": {"max_equity_drawdown": fall, "max_equity_drawdown_pct": fall_pct, "max_equity_runup": rise, "max_equity_runup_pct": rise_pct,
                       "buy_hold_return": (price / 100 - 1) * CAPITAL, "buy_hold_return_pct": (price / 100 - 1) * 100, "sharpe_tv": sharpe, "sortino_tv": None,
                       "sharpe_bar": 0.84, "sortino_bar": 1.21, "cagr": 21.4, "calmar": 1.9, "recovery_factor": every["net_profit"] / fall,
                       "time_in_market_pct": held / bars * 100, "open_pl": points[-1]["open_profit"]},
        },
        "equity_curve": points,
        "report_shape": {"curve_decimated": False},
        "outputs": {"manifest": {"declaration": {"title": "Crossing averages"}}},
        "fingerprint": {"provenance": {"engine": {"version_string": version}, "strategy": {"initial_capital": CAPITAL}}},
    }


def block(rows, paid=0.0):
    """The figures of a group of trades; `paid` are fees for entries that are still open.
    Losses are written without a sign, what cannot be worked out is null."""
    wins, losses = [row for row in rows if row["pnl"] > 0], [row for row in rows if row["pnl"] < 0]
    mean = lambda group, key: sum(row[key] for row in group) / len(group) if group else None
    length = lambda group: sum(row["exit_bar_index"] - row["entry_bar_index"] + 1 for row in group) / len(group) if group else 0.0
    gain, lost = sum(row["pnl"] for row in wins), paid - sum(row["pnl"] for row in losses)
    won, gave = mean(wins, "pnl"), mean(losses, "pnl")

    def longest(wanted):
        best = now = 0
        for row in rows:
            now = now + 1 if wanted(row["pnl"]) else 0
            best = max(best, now)
        return best

    minus = lambda value: None if value is None else -value
    return {
        "num_trades": len(rows), "num_wins": len(wins), "num_losses": len(losses), "num_even": len(rows) - len(wins) - len(losses),
        "percent_profitable": 100 * len(wins) / len(rows) if rows else None, "net_profit": gain - lost, "net_profit_pct": (gain - lost) / CAPITAL * 100,
        "gross_profit": gain, "gross_profit_pct": gain / CAPITAL * 100, "gross_loss": lost, "gross_loss_pct": lost / CAPITAL * 100,
        "profit_factor": gain / lost if lost else None, "avg_trade": (gain - lost) / len(rows) if rows else None, "avg_trade_pct": mean(rows, "pnl_pct"),
        "avg_win": won, "avg_win_pct": mean(wins, "pnl_pct"), "avg_loss": minus(gave), "avg_loss_pct": minus(mean(losses, "pnl_pct")),
        "ratio_avg_win_avg_loss": won / -gave if wins and losses else None,
        "largest_win": max((row["pnl"] for row in wins), default=None), "largest_win_pct": max((row["pnl_pct"] for row in wins), default=None),
        "largest_loss": minus(min((row["pnl"] for row in losses), default=None)), "largest_loss_pct": minus(min((row["pnl_pct"] for row in losses), default=None)),
        "commission_paid": sum(row["commission"] for row in rows) + paid, "expectancy": mean(rows, "pnl"),
        "max_consecutive_wins": longest(lambda pnl: pnl > 0), "max_consecutive_losses": longest(lambda pnl: pnl < 0),
        "avg_bars_in_trade": length(rows), "avg_bars_in_wins": length(wins), "avg_bars_in_losses": length(losses),
    }


def without(document, *keys):
    return {key: value for key, value in document.items() if key not in keys}


def older(document):
    """A report as the oldest versions wrote it: no metrics, no curve, fewer fields of a trade."""
    kept = ("n", "side", "entry_time", "exit_time", "entry_price", "exit_price", "qty", "pnl", "pnl_pct", "max_runup", "max_drawdown")
    small = without(document, "metrics", "equity_curve", "fingerprint", "report_shape", "outputs", "applied_runtime")
    return {**small, "trades": [{key: row[key] for key in kept} for row in document["trades"] if not row["open_at_end"]]}


# ---- numbers as the page writes them, worked out apart from it ---------------------------------------------

def fixed(value, digits=2, plus=False):
    number = Decimal(repr(value)).copy_abs().quantize(Decimal(1).scaleb(-digits), ROUND_HALF_UP)
    text = f"{number:,}"
    sign = MINUS if value < 0 else "+" if plus else ""
    return sign + text if re.search("[1-9]", text) else text


def percent(value, plus=False):
    return fixed(value, 2 if abs(value) >= 0.1 or not value else 1 - math.floor(math.log10(abs(value))), plus) + "%"


def moment(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")


def value(document, path):
    for key in path.split("."):
        document = document[key]
    return document


def cells(row):
    """The texts of a trade in the order of the columns."""
    return [f"{row['n']:,}", {"long": "Long", "short": "Short"}[row["side"]] + ("open" if row.get("open_at_end") else ""),
            fixed(row["pnl"], plus=True), fixed(row["pnl_pct"], plus=True) + "%", moment(row["entry_time"]), fixed(row["entry_price"]),
            moment(row["exit_time"]), fixed(row["exit_price"]), fixed(row["qty"], 0), fixed(row["max_runup"]), fixed(row["max_drawdown"]), fixed(row["commission"])]


# ---- the browser ---------------------------------------------------------------------------------------------

class Try:
    def __init__(self, browser, pictures):
        self.browser, self.pictures, self.wrong, self.right = browser, pictures, [], 0

    def check(self, what, good, more=""):
        if good:
            self.right += 1
        else:
            self.wrong.append(f"{what}{': ' if more else ''}{more}")
            print(f"WRONG  {self.wrong[-1]}", flush=True)

    def same(self, what, got, wanted):
        self.check(what, got == wanted, f"the page says {got!r}, wanted {wanted!r}")

    def page(self, width, height, theme="light", phone=False):
        kind = self.browser.browser_type.name
        mobile = {"is_mobile": phone} if kind != "firefox" else {}  # Firefox has no such setting
        context = self.browser.new_context(viewport={"width": width, "height": height}, color_scheme=theme, reduced_motion="reduce",
                                           device_scale_factor=2 if phone else 1, has_touch=phone, **mobile)
        context.set_offline(kind == "chromium")  # the others may then refuse files as well
        context.set_default_timeout(15_000)
        page = context.new_page()
        page.on("request", lambda request: self.check("no request to anywhere", request.url == PAGE.as_uri() or request.url.startswith("data:"), request.url))
        page.on("pageerror", lambda error: self.check("no error in the page", False, str(error)))
        page.on("console", lambda message: self.check("no complaint of the browser", message.type not in ("error", "warning"), message.text))
        page.goto(PAGE.as_uri())
        return page

    def open(self, path, *size, **more):
        page = self.page(*size, **more)
        page.set_input_files("#file", str(path))
        page.locator("#name").wait_for(state="visible", timeout=60_000)
        return page

    def picture(self, page, name):
        """A picture of what is seen, after a look at whether anything is cut off."""
        width, room = page.evaluate("() => document.documentElement.scrollWidth"), page.viewport_size["width"]
        self.check(f"{name}: nothing sticks out at the side", width <= room, f"{width} of {room}")
        broken = page.evaluate("""() => [...document.querySelectorAll('.figure .value span')].filter(e => e.offsetParent && (e.getClientRects().length !== 1
            || e.getBoundingClientRect().right > e.closest('.figure').getBoundingClientRect().right + 1)).map(e => e.textContent)""")
        self.same(f"{name}: each figure stands on one line and fits its column", broken, [])
        cut = page.evaluate("() => [...document.querySelectorAll('.row > *, .list-head button, .button')].filter(e => e.offsetParent && e.scrollWidth > e.clientWidth + 1).map(e => e.textContent)")
        self.same(f"{name}: no text is cut off", cut[:5], [])
        page.screenshot(path=str(self.pictures / f"{name}.png"))

    def text(self, page, selector):
        return page.locator(selector).inner_text().strip()


def rows_seen(page):
    return page.evaluate("() => [...document.querySelectorAll('#list-rows .row')].map(row => [Number(row.id.slice(6)), [...row.children].map(cell => cell.textContent)])")


def settle(page):
    """Lets the page draw what it has put off to the next frame."""
    page.evaluate("async () => { for (let i = 0; i < 3; i++) await new Promise(requestAnimationFrame); }")


def try_figures(t, page, document):
    signed, plain = lambda number: fixed(number, plus=True), lambda number: percent(number)[:-1]
    wanted = {
        "net": ("summary.net_pnl", signed), "fall": ("metrics.equity.max_equity_drawdown", fixed), "trades": ("summary.total_trades", "{:,}".format),
        "winners": ("metrics.all.percent_profitable", percent), "factor": ("metrics.all.profit_factor", plain), "best": ("summary.best_trade", signed),
        "worst": ("summary.worst_trade", signed), "average": ("metrics.all.avg_trade", signed), "sharpe": ("metrics.equity.sharpe_tv", plain),
    }
    for name, (path, write) in wanted.items():
        number = page.locator(f'[data-figure="{name}"] .value span')
        t.same(f"figure {name}", number.inner_text(), write(value(document, path)))
        t.same(f"figure {name} as it stands in the file", (number.get_attribute("data-path"), float(number.get_attribute("data-raw"))), (path, value(document, path)))
    facts = t.text(page, "#facts")
    for part in (document["input"]["ohlcv"], f"{document['input']['bars']:,} bars", document["input"]["first_time"][:16], document["input"]["last_time"]):
        t.check("the head names what was run", part in facts, f"{part!r} is not in {facts!r}")


def try_list(t, page, document):
    rows = document["trades"]
    for k, got in rows_seen(page):
        t.same(f"trade {k + 1}", got, cells(rows[k]))
    head = page.locator("#list-head button")
    head.nth(2).click()
    settle(page)
    by_profit = sorted(rows, key=lambda row: (-row["pnl"], row["n"]))
    for k, got in rows_seen(page):
        t.same(f"place {k + 1} by profit", got, cells(by_profit[k]))
    head.nth(2).click()
    settle(page)
    t.same("the greatest loss comes first after a second click", rows_seen(page)[0][1], cells(min(rows, key=lambda row: (row["pnl"], row["n"]))))
    closed = [row for row in rows if not row["open_at_end"]]
    groups = {"long": [r for r in rows if r["side"] == "long"], "short": [r for r in rows if r["side"] == "short"],
              "winners": [r for r in closed if r["pnl"] > 0], "losers": [r for r in closed if r["pnl"] < 0]}
    for name, group in groups.items():
        page.locator(f'#choice input[value="{name}"]').check()
        t.same(f"number of {name}", t.text(page, "#count"), f"{len(group):,} of {len(rows):,} trades")
    page.locator('#choice input[value="all"]').check()
    head.nth(0).click()
    settle(page)


def try_curve(t, page, document):
    """Points at the curve with the mouse and the keys, chooses a stretch and goes back."""
    points = {moment(point["time_ms"]): point for point in document["equity_curve"]}
    tops, top = {}, -math.inf
    for name, point in points.items():
        top = max(top, point["equity"])
        tops[name] = top - point["equity"]
    note, figure = t.text(page, "#fall-note"), document["metrics"]["equity"]["max_equity_drawdown"]
    for part in ("one point per bar", fixed(max(tops.values())), fixed(figure)):
        t.check("a word under the drawdown", part in note, f"{part!r} is not in {note!r}")
    page.locator("#plot").scroll_into_view_if_needed()
    box = page.locator("#plot").bounding_box()
    at = lambda x, y: (box["x"] + box["width"] * x, box["y"] + box["height"] * y)
    for x, y in ((0.1, 0.3), (0.45, 0.3), (0.45, 0.85), (0.8, 0.3)):
        page.mouse.move(*at(x, y))
        settle(page)
        name = t.text(page, "#tip-time").removesuffix(" UTC")
        t.check("the pointer finds a point of the file", name in points, name)
        if name in points:
            t.same(f"account at {name}", t.text(page, "#tip-account b"), fixed(points[name]["equity"]))
            t.same(f"open profit at {name}", t.text(page, "#tip-open b"), fixed(points[name]["open_profit"], plus=True))
            t.same(f"drawdown at {name}", t.text(page, "#tip-fall b"), fixed(tops[name]))
    t.picture(page, "pointing-at-the-curve")
    page.mouse.move(*at(0.3, 0.3))
    page.mouse.down()
    page.mouse.move(*at(0.4, 0.3))
    page.mouse.move(*at(0.5, 0.3))
    settle(page)
    t.picture(page, "choosing-a-stretch")
    page.mouse.up()
    settle(page)
    t.check("a chosen stretch can be left again", page.locator("#whole").is_visible())
    page.mouse.move(*at(0.05, 0.3))
    settle(page)
    first, last = document["equity_curve"][0]["time_ms"], document["equity_curve"][-1]["time_ms"]
    part = (datetime.strptime(t.text(page, "#tip-time"), "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc).timestamp() * 1000 - first) / (last - first)
    t.check("the chosen stretch is enlarged", 0.3 < part < 0.38, f"at the left edge stands {part:.3f} of the run")
    t.picture(page, "an-enlarged-stretch")
    page.locator("#whole").click()
    t.check("one click brings the whole run back", not page.locator("#whole").is_visible())


def try_trade(t, page, document):
    page.locator("#list-rows .row").nth(4).click()
    settle(page)
    row = document["trades"][4]
    t.same("the marked trade is named", t.text(page, "#marked"), f"Trade {row['n']}, {row['side']}, {fixed(row['pnl'], plus=True)}")
    t.same("its row is marked", page.locator(".row.picked").count(), 1)
    t.picture(page, "a-marked-trade")
    page.locator("#enlarge").click()
    settle(page)
    t.picture(page, "a-marked-trade-enlarged")
    page.locator("#unmark").click()
    t.same("the mark can be removed", page.locator(".row.picked").count(), 0)
    page.locator("#whole").click()
    page.locator('[data-figure="best"] button').click()
    settle(page)
    best = max((row for row in document["trades"] if not row["open_at_end"]), key=lambda row: row["pnl"])
    t.check("the best trade is found from its figure", f"Trade {best['n']}," in t.text(page, "#marked"), t.text(page, "#marked"))
    t.check("and stands in the list", page.locator(".row.picked").count() == 1)
    page.locator("#unmark").click()


def try_digits(t, page, document):
    page.evaluate("() => { document.getElementById('list').scrollTop = 0; scrollTo(0, 0); }")
    settle(page)
    page.locator('[data-figure="average"] .value span').hover()
    page.locator("#raw").wait_for(state="visible")
    t.check("pointing at a figure shows it as in the file", float(t.text(page, "#raw b")) == document["metrics"]["all"]["avg_trade"], t.text(page, "#raw"))
    t.picture(page, "pointing-at-a-figure")
    page.locator('[data-figure="factor"] .note span').first.hover()
    page.locator("#raw", has_text="gross_profit").wait_for(state="visible")
    t.check("pointing at a number beside a figure shows it, too", float(t.text(page, "#raw b")) == document["metrics"]["all"]["gross_profit"], t.text(page, "#raw"))
    cell = page.locator("#list-rows .row").nth(2).locator("[role=gridcell]").nth(3)
    cell.scroll_into_view_if_needed()
    settle(page)
    cell.hover()
    page.locator("#raw").wait_for(state="visible")
    t.same("pointing at a cell shows it as in the file", float(t.text(page, "#raw b")), document["trades"][2]["pnl_pct"])
    page.locator("#digits").click()
    t.same("every digit is shown", float(t.text(page, '[data-figure="average"] .value')), document["metrics"]["all"]["avg_trade"])
    t.picture(page, "every-digit")
    page.locator("#digits").click()


def try_keys(t, page, document):
    """Everything can be reached with the keyboard, has a name and answers."""
    page.evaluate("() => { scrollTo(0, 0); document.body.tabIndex = -1; document.body.focus(); document.body.removeAttribute('tabindex'); }")
    reached, names = [], []
    for _ in range(40):
        page.keyboard.press("Tab")
        got = page.evaluate("""() => { const e = document.activeElement; if (e === document.body) return null;
            const by = (e.getAttribute('aria-labelledby') || '').split(' ').map(id => id && document.getElementById(id).textContent).join(' ');
            return [e.id || e.value || (e.closest('[id]') || {id: e.tagName}).id,
                (e.getAttribute('aria-label') || by.trim() || e.textContent || [...(e.labels || [])].map(l => l.textContent).join(' ')).trim()]; }""")
        if got is None or (reached and got[0] == reached[0]):
            break
        reached.append(got[0])
        names.append(got[1])
        if got[0] == "plot":
            before = page.get_attribute("#plot", "aria-valuetext")
            page.keyboard.press("ArrowLeft")
            t.check("an arrow moves along the curve", page.get_attribute("#plot", "aria-valuetext") != before, before)
            for _ in range(30):
                page.keyboard.press("Shift+ArrowLeft")
            page.keyboard.press("Enter")
            t.check("Shift with an arrow and Enter enlarge a stretch", page.locator("#whole").is_visible())
            t.picture(page, "with-the-keyboard")
            page.keyboard.press("Escape")
            t.check("Escape brings the whole run back", not page.locator("#whole").is_visible())
        if got[0] == "list":
            for key in ("Home", "ArrowDown", "ArrowDown", "Enter"):
                page.keyboard.press(key)
            settle(page)
            t.check("Enter marks the trade that the arrows reached", t.text(page, "#marked").startswith("Trade 3,"), t.text(page, "#marked"))
            page.keyboard.press("End")
            settle(page)
            active = page.get_attribute("#list", "aria-activedescendant")
            t.check("End goes to the last trade", active and page.locator(f"#{active}").is_visible(), str(active))
            page.keyboard.press("Escape")
    for wanted in ("another", "theme", "settings-title", "digits", "plot", "all", "list", "list-head", "statistics"):
        t.check(f"Tab reaches {wanted}", wanted in reached, " ".join(reached))
    t.check("everything that Tab reaches has a name", all(names), str(list(zip(reached, names))))


def try_large(t, path, document):
    page = t.page(1280, 900)
    page.evaluate("""() => {
        window.clock = {};
        document.getElementById('file').addEventListener('change', () => { clock.from = performance.now(); }, true);
        new MutationObserver(() => requestAnimationFrame(() => requestAnimationFrame(() => { clock.to = performance.now(); })))
            .observe(document.body, {attributes: true, attributeFilter: ['data-view']});
        clock.long = [];
        if (PerformanceObserver.supportedEntryTypes.includes('longtask'))
            new PerformanceObserver(seen => clock.long.push(...seen.getEntries().map(e => e.duration))).observe({type: 'longtask'});
    }""")
    page.set_input_files("#file", str(path))
    page.locator("#name").wait_for(state="visible", timeout=120_000)
    settle(page)
    took = page.evaluate("() => clock.to - clock.from")
    print(f"open: {took:.0f} ms for {path.stat().st_size / 1e6:.0f} MB, {len(document['trades']):,} trades, {len(document['equity_curve']):,} points", flush=True)
    t.check("a large report is open within three seconds", took <= OPEN_WITHIN, f"{took:.0f} ms")
    try_figures(t, page, document)
    t.picture(page, "large-wide-light")

    page.evaluate("() => { clock.long.length = 0; document.getElementById('plot').scrollIntoView({block: 'center'}); }")
    settle(page)
    pointing = page.evaluate("""async () => {
        const plot = document.getElementById('plot'), box = plot.getBoundingClientRect(), times = [];
        for (let i = 0; i < 80; i++) {
            const from = performance.now();
            plot.dispatchEvent(new PointerEvent('pointermove', {bubbles: true, pointerType: 'mouse', clientX: box.left + box.width * i / 85, clientY: box.top + 80 + i}));
            await new Promise(requestAnimationFrame);
            times.push(performance.now() - from);
        }
        plot.dispatchEvent(new PointerEvent('pointerleave', {pointerType: 'mouse'}));
        return times;
    }""")
    scrolling = page.evaluate("""async () => {
        const list = document.getElementById('list'), times = [];
        list.scrollIntoView({block: 'center'});
        const far = list.scrollHeight - list.clientHeight;
        for (let i = 1; i <= 80; i++) {
            const from = performance.now();
            list.scrollTop = far * i / 80;
            await new Promise(requestAnimationFrame);
            await new Promise(requestAnimationFrame);
            times.push(performance.now() - from);
        }
        return times;
    }""")
    settle(page)
    print(f"tasks over 50 ms while pointing and scrolling: {[round(ms) for ms in page.evaluate('() => clock.long')]}", flush=True)
    drawing = page.evaluate("""() => {
        const times = [];
        for (let i = 0; i < 20; i++) {
            const from = performance.now();
            document.getElementById('theme').click();
            times.push(performance.now() - from);
        }
        return times;
    }""")
    for what, times in (("pointing", pointing), ("scrolling", scrolling), ("drawing the whole curve", drawing)):
        print(f"{what}: {statistics.median(times):.1f} ms as a rule, {max(times):.1f} ms at most", flush=True)
        t.check(f"{what} without a wait", max(times) <= STEP_WITHIN, f"{max(times):.0f} ms")
    seen = rows_seen(page)
    t.check("few rows exist at a time", len(seen) < 80, str(len(seen)))
    t.same("the last trade stands at the end", seen[-1][1], cells(document["trades"][-1]))
    for share in (0.25, 0.5, 0.77):
        page.evaluate("share => { const list = document.getElementById('list'); list.scrollTop = share * list.scrollHeight; }", share)
        settle(page)
        for k, got in rows_seen(page)[::9]:
            t.same(f"trade {k + 1} of the large report", got, cells(document["trades"][k]))
    t.picture(page, "large-in-the-middle-of-the-list")
    page.context.close()


def try_wrong_files(t, folder, small):
    whole = json.dumps(small, separators=(",", ":"))
    stopped = {"engine": "pineforge", "error": "strategy.pine, line 7: \"ta.emaa\" is no known function", "code": "transpile_failed", "args": {"line": 7}}
    files = {
        "empty.json": ("", "empty.json is empty."),
        "ohlcv.csv": ("timestamp,open,high,low,close,volume\n1735689600000,100,101,99,100.5,12\n", "ohlcv.csv is not a JSON file."),
        "cut.json": (whole[:len(whole) // 2], "The report in cut.json breaks off in the middle."),
        "settings.json": ('{"theme": "dark"}', "settings.json is JSON, but not a PineForge report."),
        "checked.json": ('{"engine":"pineforge","validation_only":true}', "checked.json comes from PineForge, but holds no results."),
        "stopped.json": (json.dumps(stopped) + "\n", "The run stopped with an error, so there is no report to show."),
    }
    page = t.page(1280, 900)
    for name, (content, title) in files.items():
        (folder / name).write_text(content, encoding="utf-8")
        page.set_input_files("#file", str(folder / name))
        page.locator("#problem-title", has_text=title).wait_for(state="visible")
        t.check(f"{name}: it says what to do", len(t.text(page, "#problem-advice")) > 20)
        t.check(f"{name}: another file can be chosen", page.locator("#choose").is_visible())
    t.same("the error of the run", t.text(page, "#problem-error"), stopped["error"])
    t.same("the code of the error", t.text(page, "#problem-code"), "Code: transpile_failed")
    t.picture(page, "a-stopped-run")
    huge = folder / "huge.json"
    with huge.open("wb") as file:
        file.truncate(600_000_000)
    page.set_input_files("#file", str(huge))
    page.locator("#problem-title", has_text="huge.json has 600 MB").wait_for(state="visible")
    huge.unlink()
    page.set_input_files("#file", str(folder / "small.json"))
    page.locator("#name").wait_for(state="visible")
    t.check("the message goes when a report opens", not page.locator("#problem").is_visible())
    page.set_input_files("#file", str(folder / "ohlcv.csv"))
    page.locator("#problem").wait_for(state="visible")
    t.check("a wrong file leaves the open report in place", page.locator("#name").is_visible())
    t.picture(page, "a-wrong-file-beside-an-open-report")
    page.locator("#understood").click()
    t.check("the message can be put away", not page.locator("#problem").is_visible())
    page.context.close()


def try_other_reports(t, folder, small, first_version):
    """Reports that lack something: what is there is shown, and what is missing is named."""
    nothing = {**small, "trades": [], "equity_curve": [{**point, "equity": CAPITAL, "open_profit": 0.0} for point in small["equity_curve"]],
               "summary": {**small["summary"], "total_trades": 0, "wins": 0, "losses": 0, "win_rate_pct": 0.0, "net_pnl": 0.0, "avg_trade": 0.0,
                           "best_trade": None, "worst_trade": None, "max_drawdown": 0.0},
               "metrics": {**dict.fromkeys(("all", "longs", "shorts"), block([])),
                           "equity": {**dict.fromkeys(small["metrics"]["equity"]), "max_equity_drawdown": 0.0, "max_equity_drawdown_pct": 0.0}}}
    apart = {**without(small, "trades", "equity_curve"), "report_sink": {"path": "/out/report.pfsink", "counts": {"E": 3600, "T": 120}}}
    first = small["equity_curve"][10]["time_ms"]
    unpaid = {"code": "entries_not_paid_for", "args": {"entries": 41, "of_entries": 41, "time_ms": first, "needed": 60_000.0, "available": CAPITAL, "hint": "use a smaller size"}}
    too_small = {"code": "entries_below_smallest_quantity", "args": {"entries": 41, "time_ms": first, "quantity": 0.25, "smallest_quantity": 1, "hint": "use a larger size"}}
    cases = {
        "no-trades": (nothing, ["This run made no trade.", "No entry was filled on these prices.", "no closed trade", "never falls below an earlier peak"]),
        "no-trades-not-paid-for": ({**nothing, "diagnostics": {"warnings": [unpaid]}}, ["the account could not pay for 41 of 41", "needed 60,000.00 where 10,000.00 was free", "use a smaller size"]),
        "no-trades-too-small": ({**nothing, "diagnostics": {"warnings": [too_small]}}, ["whose size came to less than the smallest quantity", "came to 0.25 where 1 is the least", "use a larger size"]),
        "lists-written-apart": (apart, ["The trades are not in this file.", "The account curve is not in this file.", "/out/report.pfsink (120 trades)"]),
        "an-older-report": (older(small), ["This file has no metrics", "from closed trades", "Older reports lack it.", "does not give the fee of a trade"]),
        "a-report-of-version-1": (first_version, ["1 of them still open at the end", "count it in every total", "Report written by version 1.16.0."]),
    }
    for name, (document, sentences) in cases.items():
        path = folder / f"{name}.json"
        path.write_text(json.dumps(document, separators=(",", ":")), encoding="utf-8")
        page = t.open(path, 1280, 1500)
        said = t.text(page, "body")
        for sentence in sentences:
            t.check(f"{name}: a word on what is missing", sentence in said, f"{sentence!r} is not on the page")
        t.picture(page, name)
        page.context.close()
    line = json.dumps(small, separators=(",", ":"))
    for name, data in (("with-messages.json", f"reading prices\n{line}\ndone\n".encode()), ("windows.json", (line + "\n").encode("utf-16"))):
        (folder / name).write_bytes(data)
        page = t.open(folder / name, 1280, 900)
        try_figures(t, page, small)
        page.context.close()


def try_warnings(t, folder, small):
    """What the file warns of stands ahead of the figures, and as text, whatever is in it. A file that warns of nothing shows no box."""
    trap = '<img src="x" onerror="document.title = 1"><b>bold</b><script>document.title = 2</script>'
    cut = "The hours cut the night at midnight, so each trading day ends too early and the figures are wrong. Write `1500-0500,0845-1345` and run it again."
    shown = cut.replace("`", "")
    facts = {"session": "24x7", "timezone": "UTC", "mintick": 0.01, "pointvalue": 1, "currency": "USD"}
    warnings = [
        {"code": "session_cut_at_midnight", "args": {"hint": cut}},
        {"code": "symbol_facts_by_default", "args": {"facts": facts, "hint": "give them in the --syminfo file, or before the run with the strategy_set_syminfo functions"}},
        {"code": "quantity_step_missing", "args": {"default_qty_type": "percent_of_equity"}},
        {"code": "made_up", "args": {"hint": trap, "word": trap}},
    ]
    script = [{"code": "draws_only", "line": line, "column": 1, "message": f"plot() in line {line} only draws.", "hint": None} for line in range(3, 12)]
    warnings += [{"code": finding["code"], "args": {key: value for key, value in finding.items() if key != "code"}} for finding in script]  # a run has them among its own warnings, too
    document = {**small, "read_first": [cut], "diagnostics": {**small["diagnostics"], "warnings": warnings, "notes": [trap], "converter_warnings": script}}
    path = folder / "warnings.json"
    path.write_text(json.dumps(document, separators=(",", ":")), encoding="utf-8")
    for name, width, height, theme, phone in (("warnings-wide-light", 1280, 1200, "light", False), ("warnings-wide-dark", 1280, 1200, "dark", False),
                                              ("warnings-narrow-light", 390, 2000, "light", True), ("warnings-narrow-dark", 390, 2000, "dark", True)):
        page = t.open(path, width, height, theme=theme, phone=phone)
        said = t.text(page, "#warned")
        t.same(f"{name}: one box for each kind", page.locator("#warned > *").count(), 4)
        t.same(f"{name}: a sentence that the file has twice is shown once", said.count(shown), 1)
        t.check(f"{name}: the sentence to read first stands first", said.startswith("Read this before the figures") and said.index(shown) < said.index("symbol_facts_by_default"), said[:200])
        t.same(f"{name}: what has to be typed stays on one line", page.evaluate("() => [...document.querySelectorAll('.warned.first code')].map(e => [e.textContent, e.getClientRects().length])"), [["1500-0500,0845-1345", 1]])
        for part in ("symbol_facts_by_default (session: 24x7, timezone: UTC, mintick: 0.01, pointvalue: 1, currency: USD)", "give them in the --syminfo file",
                     "quantity_step_missing (default_qty_type: percent_of_equity)"):
            t.check(f"{name}: a warning of the run", part in said, f"{part!r} is not in {said!r}")
        t.same(f"{name}: what looks like a tag stays text", said.count(trap), 3)
        tags = page.evaluate("() => [...new Set([...document.querySelectorAll('#warned *')].map(e => e.localName))].sort()")
        t.check(f"{name}: no tag comes out of the file", set(tags) <= {"code", "details", "div", "h2", "li", "section", "span", "summary", "ul"}, str(tags))
        t.same(f"{name}: nothing of the file runs", page.title(), "warnings.json - PineForge report")
        edges = page.evaluate("() => [document.getElementById('warned').getBoundingClientRect().bottom, document.getElementById('figures').getBoundingClientRect().top]")
        t.check(f"{name}: it stands ahead of the figures", edges[0] <= edges[1], str(edges))
        t.check(f"{name}: nine lines of the script wait for a click", "plot() in line 11 only draws." not in said and "(9)" in said, said[-200:])
        t.picture(page, name)
        page.locator("#warned summary").last.click()
        t.check(f"{name}: and come with it", "Line 11 draws_only\nplot() in line 11 only draws." in t.text(page, "#warned"), t.text(page, "#warned")[-200:])
        try_figures(t, page, small)
        page.context.close()
    page = t.open(folder / "small.json", 1280, 900)
    t.same("a file that warns of nothing shows no box", page.evaluate("() => [document.getElementById('warned').children.length, document.getElementById('warned').offsetHeight]"), [0, 0])
    page.set_input_files("#file", str(path))
    page.locator("#warned h2").wait_for(state="visible")
    page.set_input_files("#file", str(folder / "small.json"))
    page.locator("#warned h2").wait_for(state="detached")
    t.same("and the boxes of the file before are gone", page.locator("#warned > *").count(), 0)
    page.context.close()


def try_dropping(t, small):
    page = t.page(1280, 900)
    page.evaluate("""text => {
        const data = new DataTransfer();
        data.items.add(new File([text], 'dropped.json'));
        for (const type of ['dragenter', 'dragover', 'drop']) document.body.dispatchEvent(new DragEvent(type, {dataTransfer: data, bubbles: true, cancelable: true}));
    }""", json.dumps(small))
    page.locator("#name").wait_for(state="visible")
    t.check("nothing asks for a file any more", "dropping" not in (page.get_attribute("body", "class") or ""))
    try_figures(t, page, small)
    page.context.close()


def try_empty(t):
    for name, size, theme, phone in (("empty-wide-light", (1280, 900), "light", False), ("empty-wide-dark", (1280, 900), "dark", False),
                                     ("empty-narrow-light", (390, 844), "light", True), ("empty-narrow-dark", (390, 844), "dark", True)):
        page = t.page(*size, theme=theme, phone=phone)
        t.same(f"{name}: the system's theme", page.evaluate("() => document.documentElement.dataset.theme"), theme)
        t.picture(page, name)
        page.context.close()


# Name of the picture, width and height, theme, on a telephone or not. The first word names the report.
WIDE = (("small-wide-light", 1280, 900, "light", False), ("small-wide-dark", 1440, 900, "dark", False),
        ("small-wide-light-whole", 1280, 1760, "light", False), ("small-wide-dark-whole", 1280, 1760, "dark", False),
        ("small-tablet-light", 820, 1180, "light", False), ("large-wide-dark", 1280, 1500, "dark", False))
NARROW = (("small-narrow-light", 390, 844, "light", True), ("small-narrow-light-whole", 390, 2300, "light", True),
          ("small-narrow-dark-whole", 390, 2300, "dark", True), ("large-narrow-dark-whole", 390, 2300, "dark", True))


def try_sizes(t, folder, sizes):
    for name, width, height, theme, phone in sizes:
        page = t.open(folder / f"{name.split('-')[0]}.json", width, height, theme=theme, phone=phone)
        t.picture(page, name)
        if name == "small-wide-light-whole":
            page.locator("#settings summary").click()
            page.locator("#statistics summary").click()
            page.set_viewport_size({"width": 1280, "height": 3300})
            page.evaluate("() => scrollTo(0, 0)")
            settle(page)
            t.picture(page, "small-wide-light-unfolded")
            before = page.evaluate("() => document.documentElement.dataset.theme")
            page.locator("#theme").click()
            t.check("the switch changes the theme", page.evaluate("() => document.documentElement.dataset.theme") != before)
        if name == "small-narrow-light":
            left = "id => document.getElementById(id).getBoundingClientRect().left"
            t.same("the hint above the curve begins at the left edge", page.evaluate(left, "hint"), page.evaluate(left, "curves-title"))
            page.locator("#plot").scroll_into_view_if_needed()
            box = page.locator("#plot").bounding_box()
            page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] / 3)
            settle(page)
            t.check("a tap on the curve shows its values", page.locator("#tip").is_visible())
            t.picture(page, "small-narrow-tapped")
        page.context.close()


# ---- all of it -------------------------------------------------------------------------------------------------

FIVE_MONTHS = {"bars": 3600, "minutes": 60, "hold": (6, 34), "rest": (3, 17), "seed": 11, "swing": 0.004, "luck": 0.07, "fee": 0.0004}
FIVE_YEARS = {"bars": 500_000, "minutes": 5, "hold": (1, 4), "rest": (1, 3), "seed": 5, "swing": 0.001, "luck": 0.01, "fee": 0.0}


def attempt(t, job, *given):
    """One job that fails must not keep the others from being tried."""
    try:
        job(t, *given)
    except Exception:
        t.check(job.__name__, False, traceback.format_exc(limit=-3))


def part_small(t, folder):
    small, page = json.loads((folder / "small.json").read_text(encoding="utf-8")), t.open(folder / "small.json", 1280, 900)
    for job in (try_figures, try_list, try_curve, try_trade, try_digits, try_keys):
        attempt(t, job, page, small)


def part_files(t, folder):
    small = make_report(**FIVE_MONTHS)
    attempt(t, try_wrong_files, folder, small)
    attempt(t, try_dropping, small)


def part_other_reports(t, folder):
    attempt(t, try_other_reports, folder, make_report(**FIVE_MONTHS), make_report(**FIVE_MONTHS, version="1.16.0"))


def part_warnings(t, folder):
    attempt(t, try_warnings, folder, json.loads((folder / "small.json").read_text(encoding="utf-8")))


def part_large(t, folder):
    path = folder / "large.json"
    attempt(t, try_large, path, json.loads(path.read_text(encoding="utf-8")))


def part_empty(t, folder):
    attempt(t, try_empty)


def part_wide(t, folder):
    attempt(t, try_sizes, folder, WIDE)


def part_narrow(t, folder):
    attempt(t, try_sizes, folder, NARROW)


def run(part, folder, pictures, kind):
    """One part in a browser of its own: how much was right and what was wrong."""
    begun = time.monotonic()
    with sync_playwright() as playwright:
        browser = getattr(playwright, kind).launch()
        t = Try(browser, pictures)
        attempt(t, part, folder)
        browser.close()
    print(f"{part.__name__}: {time.monotonic() - begun:.0f} s", flush=True)
    return t.right, t.wrong


def main():
    words = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    words.add_argument("--pictures", type=Path, default=Path("pictures"), help="folder for the pictures (default: pictures)")
    words.add_argument("--browser", choices=("chromium", "firefox", "webkit"), default="chromium", help="the browser to try it in (default: chromium)")
    given = words.parse_args()
    pictures = given.pictures
    pictures.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as name, ProcessPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pool:
        folder = Path(name)
        for file, wanted in (("small.json", FIVE_MONTHS), ("large.json", FIVE_YEARS)):
            (folder / file).write_text(json.dumps(make_report(**wanted), separators=(",", ":")), encoding="utf-8")
        # The large report is timed, so nothing else runs beside it. The other parts run side by side.
        results = [pool.submit(run, part_large, folder, pictures, given.browser).result()]
        rest = (part_small, part_files, part_other_reports, part_warnings, part_empty, part_wide, part_narrow)
        results += [waiting.result() for waiting in [pool.submit(run, part, folder, pictures, given.browser) for part in rest]]
    wrong = [line for _, lines in results for line in lines]
    print(f"{sum(right for right, _ in results)} right, {len(wrong)} wrong, pictures in {pictures}")
    for line in wrong:
        print(f"  {line}")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
