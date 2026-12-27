"""The page that shows a report, viewer/report.html.

PageTest reads the file as text: it is small, asks nothing of the internet and can be read in both themes.
FunctionsTest runs the page's own functions in node on small reports. Every expected value is worked out by
hand from the numbers of the report beside it.

    python3 -m unittest discover -s tests -p 'test_release_report_viewer.py' -v
"""
import html
import json
import re
import shutil
import subprocess
import unittest
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PAGE = REPO / "viewer" / "report.html"
SIZE_LIMIT = 150_000
OUR_PAGES = "https://github.com/pineforge-4pass/"
POLICY = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:"

MINUS, DASH = "\u2212", "\u2013"


def moment(text):
    """A time in UTC as the report writes it, in milliseconds."""
    return int(datetime.fromisoformat(text + "+00:00").timestamp() * 1000)


def trade(n, side, entry, leave, pnl, **more):
    return {"n": n, "side": side, "entry_time": moment(f"2026-01-05 {entry}"), "exit_time": moment(f"2026-01-05 {leave}"),
            "entry_price": 100.25, "exit_price": 101.5, "qty": 10.0, "pnl": pnl, "pnl_pct": 1.5, "max_runup": 40.0,
            "max_drawdown": 5.0, "commission": 1.0, "open_at_end": False, **more}


def report(version="2.0.0", **more):
    """Six hours of an account that starts with 1,000. Three trades are closed, a fourth is open at the end.

    Closed: won 38, lost 22 and one came out even, so 16 in all, one winner of three, 38/22 as profit factor.
    The curve rises to 1,060 at noon and falls to 1,000 an hour later: 60 is its deepest drawdown."""
    hours = zip(range(9, 15), (1000.0, 1040.0, 1010.0, 1060.0, 1000.0, 1030.0), (0.0, 40.0, 10.0, 0.0, -20.0, 12.0))
    document = {
        "engine": "pineforge",
        "input": {"ohlcv": "/in/ohlcv.csv", "bars": 24, "first_time": "2026-01-05 09:00 UTC", "last_time": "2026-01-05 14:45 UTC"},
        "applied_inputs": {"Fast length": "8"},
        "applied_overrides": {"default_qty_value": "10"},
        "applied_runtime": {"input_tf": "", "input_tf_seconds": 900, "script_tf": "60", "script_tf_seconds": 3600, "script_tf_ratio": 4},
        "summary": {"total_trades": 3, "wins": 1, "losses": 1, "win_rate_pct": 33.3333, "net_pnl": 16.0,
                    "avg_trade": 5.333333333333333, "best_trade": 38.0, "worst_trade": -22.0, "max_drawdown": -22.0, "bars_processed": 24},
        "trades": [trade(1, "long", "09:00", "10:00", 38.0), trade(2, "short", "10:00", "11:00", -22.0),
                   trade(3, "long", "11:00", "12:00", 0.0), trade(4, "long", "13:00", "14:00", 12.0, open_at_end=True)],
        "metrics": {
            "all": {"num_trades": 3, "num_wins": 1, "num_losses": 1, "num_even": 1, "percent_profitable": 33.333333333333336,
                    "net_profit": 16.0, "net_profit_pct": 1.6, "gross_profit": 38.0, "gross_loss": 22.0,
                    "profit_factor": 1.7272727272727273, "avg_trade": 5.333333333333333, "avg_trade_pct": 0.52, "avg_loss": 22.0},
            "longs": {"num_trades": 2, "num_wins": 1, "num_losses": 0, "num_even": 1, "net_profit": 38.0, "net_profit_pct": 3.8, "avg_loss": None},
            "shorts": {"num_trades": 1, "num_wins": 0, "num_losses": 1, "num_even": 0, "net_profit": -22.0, "net_profit_pct": -2.2, "avg_loss": 22.0},
            "equity": {"max_equity_drawdown": 72.5, "max_equity_drawdown_pct": 6.84, "sharpe_tv": None},
        },
        "equity_curve": [{"time_ms": moment(f"2026-01-05 {hour:02}:00"), "equity": equity, "open_profit": gain} for hour, equity, gain in hours],
        "fingerprint": {"provenance": {"engine": {"version_string": version}, "strategy": {"initial_capital": 1000.0}}},
    }
    document.update(more)
    return document


def without(document, *keys):
    return {key: value for key, value in document.items() if key not in keys}


class Tags(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.found = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.found.append((tag, dict(attrs)))


class PageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = PAGE.read_text(encoding="utf-8")
        cls.tags = Tags(cls.text).found
        cls.style = "\n".join(re.findall(r"<style>(.*?)</style>", cls.text, re.S))
        cls.script = "\n".join(re.findall(r"<script[^>]*>(.*?)</script>", cls.text, re.S))

    def test_the_page_stays_small(self):
        self.assertLess(PAGE.stat().st_size, SIZE_LIMIT)

    def test_the_page_loads_nothing(self):
        """No tag, no style and no line of script names something to load; the browser refuses it as well."""
        for tag, attributes in self.tags:
            self.assertNotIn(tag, {"iframe", "object", "embed", "img", "audio", "video", "source", "base", "form"})
            for name in attributes.keys() & {"src", "srcset", "data", "action", "formaction", "poster", "ping", "background"}:
                self.fail(f"<{tag}> loads something through {name}")
            if tag == "link":
                self.assertEqual(attributes, {"rel": "icon", "href": "data:,"})
        for word in ("@import", "url(", "image-set("):
            self.assertNotIn(word, self.style)
        for word in ("fetch(", "XMLHttpRequest", "WebSocket", "EventSource", "sendBeacon", "import(", "importScripts", "Worker", "location."):
            self.assertNotIn(word, self.script)
        policies = [attributes["content"] for tag, attributes in self.tags if attributes.get("http-equiv") == "Content-Security-Policy"]
        self.assertEqual(policies, [POLICY])
        self.assertLess(self.text.index("Content-Security-Policy"), self.text.index("<script"), "the rule has to stand before the first script")

    def test_the_page_keeps_nothing(self):
        for word in ("localStorage", "sessionStorage", "indexedDB", ".cookie", "caches.", "showSaveFilePicker"):
            self.assertNotIn(word, self.script)

    def test_every_address_leads_to_our_own_pages(self):
        addresses = re.findall(r"(?i)\b(?:https?|wss?|ftp):[^\s\"'`<>]+", self.text)
        self.assertTrue(addresses)
        for address in addresses:
            self.assertTrue(address.startswith(OUR_PAGES), address)
        self.assertEqual(re.findall(r"[\"'`(=]//\w[^\s\"'`<>]*", self.text), [], "an address without a scheme")

    def test_the_command_is_the_one_of_the_front_page(self):
        command = html.unescape(re.search(r'<code id="command">(.*?)</code>', self.text, re.S).group(1))
        self.assertIn(command, (REPO / "README.md").read_text(encoding="utf-8"))

    def test_the_front_page_says_where_the_page_is(self):
        place = PAGE.relative_to(REPO).as_posix()
        self.assertIn(f"https://raw.githubusercontent.com/pineforge-4pass/pineforge-release/main/{place}",
                      (REPO / "README.md").read_text(encoding="utf-8"))

    def test_text_and_lines_stand_out_in_both_themes(self):
        """4.5 to 1 for text and 3 to 1 for lines and marks, as WCAG 2 asks for."""
        def colours(start):
            block = self.style[self.style.index(start):]
            return dict(re.findall(r"--([\w-]+):\s*(#[0-9a-f]{6})\b", block[:block.index("\n}")]))

        def light(colour):
            parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            red, green, blue = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in parts]
            return .2126 * red + .7152 * green + .0722 * blue

        day = colours(":root {")
        text = [(ink, ground) for ink in ("ink", "ink-2", "gain", "loss") for ground in ("paper", "wash")]
        text += [("ink", "picked"), ("ink-2", "picked"), ("gain", "picked"), ("loss", "picked"), ("paper", "pine"), ("paper", "ember")]
        text += [(ink, "band") for ink in ("band-ink", "band-ink-2", "band-gain", "band-loss")]
        text += [("trouble-ink", "trouble"), ("resin-ink", "resin")]
        marks = [("pine", "paper"), ("ember", "paper"), ("mark-edge", "paper"), ("focus", "paper"), ("focus", "wash")]
        for theme, palette in (("light", day), ("dark", {**day, **colours(':root[data-theme="dark"] {')})):
            for least, pairs in ((4.5, text), (3, marks)):
                for front, back in pairs:
                    with self.subTest(theme=theme, front=front, back=back):
                        low, high = sorted((light(palette[front]), light(palette[back])))
                        self.assertGreaterEqual((high + .05) / (low + .05), least)


class FunctionsTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.node = shutil.which("node")
        if self.node is None:
            self.fail("node is missing: without it the page's own functions cannot be tried")

    def run_in_page(self, body, given=None):
        """What `body` returns. It sees the page's functions as Core and the values handed in as given."""
        core = re.search(r'<script id="core">(.*?)</script>', PAGE.read_text(encoding="utf-8"), re.S).group(1)
        script = (f"{core}\nconst given = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
                  f"process.stdout.write(JSON.stringify((() => {{ {body} }})()));")
        done = subprocess.run([self.node, "-e", script], input=json.dumps(given), text=True, encoding="utf-8", capture_output=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def figures(self, document, exact=False):
        rows = self.run_in_page("const m = Core.model(given.document); return Core.figures(m, Core.formats(m, given.exact));",
                                {"document": document, "exact": exact})
        return {row["id"]: row for row in rows}

    def said(self, document, function):
        return self.run_in_page(f"const m = Core.model(given); return Core.{function}(m, Core.formats(m, false));", document)

    # ---- reading ---------------------------------------------------------------------------------

    def test_each_kind_of_file_is_told_apart(self):
        whole = json.dumps(report())
        files = {
            "": "empty", " \n": "empty", "timestamp,open\n1,2\n": "not-json", whole[:400]: "cut", "[1, 2]": "not-ours", '{"engine": "other"}': "not-ours",
            '{"engine":"pineforge","validation_only":true}': "no-results", '{"engine":"pineforge","error":"line 3: no such name"}': "stopped",
            whole: "report", '{"engine":"pineforge","trades":[]}': "report",
        }
        kinds = self.run_in_page("return given.map(text => { const r = Core.read(text); return r.ok ? 'report' : r.kind; });", list(files))
        self.assertEqual(kinds, list(files.values()))

    def test_a_stopped_run_gives_its_error_and_code(self):
        line = '{"engine":"pineforge","error":"line 3: no such name","code":"transpile_failed","args":{}}\n'
        self.assertEqual(self.run_in_page("return Core.read(given);", line),
                         {"ok": False, "kind": "stopped", "error": "line 3: no such name", "code": "transpile_failed"})

    def test_a_report_among_messages_is_found(self):
        got = self.run_in_page("const r = Core.read(given); return [r.ok, r.messages, r.report.summary.net_pnl];",
                               f"reading prices\n{json.dumps(report())}\ndone {{in 2 s}}\n")
        self.assertEqual(got, [True, True, 16])

    def test_each_wrong_file_gets_a_sentence_and_an_advice(self):
        kinds = ["empty", "not-json", "cut", "not-ours", "no-results", "stopped", "too-large", "unreadable", "strange"]
        texts = self.run_in_page("return given.map(kind => Core.explain(kind, 'mine.json', 6e8));", kinds)
        for kind, text in zip(kinds, texts):
            with self.subTest(kind=kind):
                self.assertRegex(text["title"], r"\w.*\.$")
                self.assertRegex(text["advice"], r"\w.*\.$")
        self.assertEqual(texts[6]["title"], "mine.json has 600 MB, more than a browser can read as one text.")

    def test_the_long_lists_are_let_go(self):
        got = self.run_in_page("const m = Core.model(given); return [m.points.length, m.rows.length, m.report.equity_curve, m.report.trades];", report())
        self.assertEqual(got, [6, 4, [], []])

    def test_a_point_without_a_number_is_left_out_and_named(self):
        document = report()
        document["equity_curve"][2]["equity"] = None
        got = self.run_in_page("const m = Core.model(given); return [Array.from(m.points.equity), Core.notes(m, false)];", document)
        self.assertEqual(got, [[1000, 1040, 1060, 1000, 1030], ["1 point of the curve without a time or a value was left out."]])

    # ---- the head --------------------------------------------------------------------------------

    def test_the_head_says_what_was_run(self):
        self.assertEqual(self.said(report(), "facts"),
                         "24 bars of 15 minutes from /in/ohlcv.csv, 2026-01-05 09:00 to 2026-01-05 14:45 UTC. "
                         "The strategy ran on bars of 1 hour made from them. 3 closed trades, 1 more still open at the end.")
        window = {"first_data_ms": moment("2026-01-05 10:00"), "last_data_ms": moment("2026-01-05 14:45")}
        self.assertIn("Trades, curve and figures cover 2026-01-05 10:00 to 2026-01-05 14:45 UTC.",
                      self.said(report(report_window={"window": window}), "facts"))
        self.assertEqual(self.run_in_page("return Core.settings(given);", report()),
                         {"inputs": [["Fast length", "8"]], "overrides": [["default_qty_value", "10"]]})

    def test_timeframes_have_plain_names(self):
        names = {("15", 0): "15 minutes", ("", 3600): "1 hour", ("240", 0): "4 hours", ("D", 0): "1 day", ("1D", 0): "1 day",
                 ("30S", 0): "30 seconds", ("W", 0): "1 week", ("M", 0): "1 month", ("", 0): ""}
        self.assertEqual(self.run_in_page("return given.map(([text, seconds]) => Core.timeframe(text, seconds));", list(names)), list(names.values()))

    # ---- the figures -----------------------------------------------------------------------------

    def test_the_figures_are_those_of_the_file(self):
        got = {name: (row["text"], row["note"], row["tone"]) for name, row in self.figures(report()).items()}
        self.assertEqual(got, {
            "net": ("+16.00", "+1.60% of the starting capital", "gain"),
            "fall": ("72.50", "open losses counted, at most 6.84% below a peak", ""),
            "trades": ("3", "2 long, 1 short, 1 more still open at the end", ""),
            "winners": ("33.33%", "1 of 3", ""),
            "factor": ("1.73", "won 38.00, lost 22.00", ""),
            "best": ("+38.00", "", "gain"),
            "worst": (f"{MINUS}22.00", "", "loss"),
            "average": ("+5.33", "+0.52% of its entry value", "gain"),
            "sharpe": (DASH, "needs two monthly returns that differ", ""),
        })

    def test_the_numbers_in_a_note_lead_back_to_the_file(self):
        self.assertEqual(self.figures(report())["factor"]["parts"], ["won ", {"path": "metrics.all.gross_profit", "value": 38, "text": "38.00"},
                                                                     ", lost ", {"path": "metrics.all.gross_loss", "value": 22, "text": "22.00"}])

    def test_every_digit_can_be_shown(self):
        got = self.figures(report(), exact=True)
        self.assertEqual([got[name]["text"] for name in ("net", "winners", "factor", "average")],
                         ["16", "33.333333333333336%", "1.7272727272727273", "5.333333333333333"])

    def test_the_best_and_the_worst_trade_are_found_in_the_list(self):
        got = self.figures(report())
        self.assertEqual((got["best"]["trade"], got["worst"]["trade"]), (0, 1))

    def test_a_run_without_a_closed_trade_says_so(self):
        none = dict.fromkeys(("percent_profitable", "profit_factor", "avg_trade"))
        document = report(trades=[], summary={"total_trades": 0, "net_pnl": 0.0, "best_trade": None, "worst_trade": None})
        document["metrics"]["all"] = {"num_trades": 0, "net_profit_pct": 0.0, **none}
        got = self.figures(document)
        self.assertEqual({(got[name]["text"], got[name]["note"]) for name in ("winners", "factor", "best", "worst", "average", "sharpe")},
                         {(DASH, "no closed trade")})
        self.assertEqual(got["net"]["text"], "0.00")

    def test_reports_of_version_1_say_that_open_trades_count(self):
        document = report("1.16.0")
        document["summary"]["total_trades"] = document["metrics"]["all"]["num_trades"] = 4
        document["metrics"]["longs"]["num_trades"] = 3
        self.assertEqual(self.figures(document)["trades"]["note"], "3 long, 1 short, 1 of them still open at the end")
        self.assertEqual(self.figures(without(document, "trades"))["trades"]["note"], "3 long, 1 short, with those still open at the end")
        self.assertEqual(self.said(document, "tradesNote"), "1 trade was still open when the prices ended. Its exit is only the last price, "
                         "but reports of this version count it in every total.")

    def test_an_older_report_shows_what_it_has(self):
        document = without(report(), "metrics", "equity_curve", "fingerprint")
        document["trades"] = [without(row, "max_runup", "max_drawdown", "commission", "open_at_end") for row in document["trades"][:3]]
        got = self.figures(document)
        self.assertEqual((got["fall"]["text"], got["fall"]["note"]), ("22.00", "from closed trades"))
        self.assertEqual((got["factor"]["text"], got["factor"]["note"]), (DASH, "not in this file"))
        self.assertEqual(got["winners"]["text"], "33.33%")
        self.assertEqual(self.said(document, "tradesNote"),
                         "This older report does not give the greatest gain on the way, the greatest loss on the way and the fee of a trade.")
        self.assertIn("no metrics", self.run_in_page("return Core.notes(Core.model(given), false)[0];", document))

    def test_long_and_short_stand_side_by_side(self):
        tables = self.said(report(), "statistics")
        rows = {row["name"]: [(cell["text"], cell["share"], cell["why"]) for cell in row["cells"]] for row in tables["sides"] + tables["account"]}
        self.assertEqual(rows["Net profit"], [("+16.00", "+1.60%", ""), ("+38.00", "+3.80%", ""), (f"{MINUS}22.00", f"{MINUS}2.20%", "")])
        self.assertEqual(rows["Average loser"], [("22.00", "", ""), (DASH, "", "no loser"), ("22.00", "", "")])
        self.assertEqual(rows["Deepest drawdown"], [("72.50", "6.84%", "")])

    def test_lists_that_were_written_apart_are_named(self):
        document = without(report(), "trades", "equity_curve")
        document["report_sink"] = {"path": "/out/report.pfsink", "counts": {"T": 1234, "E": 5000}}
        got = self.run_in_page("return ['trades', 'equity_curve'].map(key => Core.absent(given, key));", document)
        self.assertEqual([part["title"] for part in got], ["The trades are not in this file.", "The account curve is not in this file."])
        self.assertIn("The run wrote them apart, to /out/report.pfsink (1,234 trades).", got[0]["advice"])
        self.assertIn("The run wrote it apart, to /out/report.pfsink (5,000 points).", got[1]["advice"])

    # ---- what the file warns of ------------------------------------------------------------------

    def warned(self, document):
        """[title, [line, ...]] of each group; a line is what stands ahead of its sentence and the sentence."""
        groups = self.run_in_page("return Core.warned(Core.model(given).report);", document)
        return [[group["title"], [[" ".join(filter(None, (line.get("place"), line.get("code"), line.get("extras")))), line.get("text", "")]
                                  for line in group["lines"]]] for group in groups]

    def test_what_the_file_warns_of_stands_in_order_and_once(self):
        """The sentence to read first is the hint of a warning, too. A warning without a hint shows its code."""
        cut = "The hours cut the night at midnight, so days end too early. Write 1500-0500."
        document = report(read_first=[cut], diagnostics={
            "warnings": [
                {"code": "symbol_facts_by_default", "args": {"facts": {"session": "24x7", "mintick": 0.01}, "hint": "give them in the file"}},
                {"code": "session_cut_at_midnight", "args": {"hint": cut, "write": "1500-0500"}},
                {"code": "quantity_step_missing", "args": {"default_qty_type": "cash"}},
                {"code": "request_bars_not_loaded", "args": {"hint": "hand in finer bars", "requested_tf": "5", "sec_id": 0}},
                {"code": "days_off", "args": {"session_holidays": [20260101, 20260119, 20260216, 20260403, 20260525, 20260619, 20260703],
                                              "time_ms": moment("2026-01-05 09:30")}}],
            "notes": ["The chart has no volume on any bar."],
            "converter_warnings": [
                {"code": "draws_only", "line": 12, "column": 1, "message": "plot() only draws.", "hint": None},
                {"code": "older_form", "line": 3, "column": 5, "message": "An older form.", "hint": "Use the new one.", "library": "someone/tools/2"}]})
        self.assertEqual(self.warned(document), [
            ["Read this before the figures", [["", cut]]],
            ["What the run warns of", [
                ["symbol_facts_by_default session: 24x7, mintick: 0.01", "give them in the file"],
                ["quantity_step_missing default_qty_type: cash", ""],
                ["request_bars_not_loaded requested_tf: 5", "hand in finer bars"],
                ["days_off session_holidays: 20260101 20260119 20260216 20260403 20260525 and 2 more, time_ms: 2026-01-05 09:30 UTC", ""]]],
            ["What the run notes", [["", "The chart has no volume on any bar."]]],
            ["What the converter warns of in the script", [
                ["Line 12 draws_only", "plot() only draws."], ["Line 3 of someone/tools/2 older_form", "An older form. Use the new one."]]]])

    def test_a_warning_of_the_converter_is_shown_once_wherever_it_stands(self):
        """It can stand in a list of its own, among the warnings of the run, or in both."""
        draws = {"line": 4, "column": 1, "message": "plot() only draws.", "hint": None}
        older = {"line": 7, "column": 5, "message": "An older form.", "hint": "Use the new one."}
        among = [{"code": "PF-W1", "args": draws}, {"code": "days_off", "args": {"hint": "name them", "line": 3}}, {"code": "PF-W2", "args": older}]
        apart = {"converter_warnings": [{"code": "PF-W1", **draws}, {"code": "PF-W2", **older}]}
        shown = [["What the run warns of", [["days_off line: 3", "name them"]]],
                 ["What the converter warns of in the script", [["Line 4 PF-W1", "plot() only draws."], ["Line 7 PF-W2", "An older form. Use the new one."]]]]
        for warnings, lists in ((among, {}), (among, apart), (among[1:2], apart), (among[:2], apart)):
            with self.subTest(among=len(warnings), apart=bool(lists)):
                self.assertEqual(self.warned(report(diagnostics={"warnings": warnings, **lists})), shown)

    def test_a_file_that_warns_of_nothing_shows_nothing(self):
        nothing = [report(), report(diagnostics={}), report(diagnostics={"warnings": [], "notes": [], "converter_warnings": []}, read_first=[]),
                   report(diagnostics=None, read_first="no list"), report(diagnostics={"warnings": [None, 3, "text", {}, {"args": 5}], "notes": [7, " "]})]
        self.assertEqual([self.warned(document) for document in nothing], [[]] * len(nothing))

    def test_a_run_without_a_trade_says_what_became_of_its_entries(self):
        first = moment("2026-01-05 10:00")
        unpaid = {"code": "entries_not_paid_for", "args": {"entries": 12, "of_entries": 12, "time_ms": first, "needed": 5000.0, "available": 1000.0, "hint": "h"}}
        small = {"code": "entries_below_smallest_quantity", "args": {"entries": 1, "time_ms": first, "quantity": 0.2, "smallest_quantity": 1.0, "hint": "h"}}
        no_money = ("The strategy gave entries, but the account could not pay for 12 of 12. The first one, on 2026-01-05 10:00 UTC, "
                    "needed 5,000.00 where 1,000.00 was free. Give it a smaller size or more capital.")
        too_small = ("The strategy gave an entry whose size came to less than the smallest quantity of the symbol, so it opened nothing. "
                     "The first one, on 2026-01-05 10:00 UTC, came to 0.2 where 1 is the least. Give it a larger size or more capital.")
        neither = ("No entry was filled on these prices. Look at the conditions of the strategy, at the size of its entries and at the "
                   "starting capital, or run it on more bars.")
        cases = [([unpaid], no_money), ([small], too_small), ([small, unpaid], f"{no_money} {too_small}"), ([], neither),
                 ([{"code": "entries_not_paid_for"}], "The strategy gave entries, but the account could not pay for them. Give it a smaller size or more capital."),
                 ([{"code": "entries_below_smallest_quantity", "args": {"entries": 3}}],
                  "The strategy gave 3 entries whose size came to less than the smallest quantity of the symbol, so they opened nothing. "
                  "Give it a larger size or more capital.")]
        for warnings, advice in cases:
            with self.subTest(warnings=[warning["code"] for warning in warnings]):
                got = self.run_in_page("return Core.absent(Core.model(given).report, 'trades');", report(trades=[], diagnostics={"warnings": warnings}))
                self.assertEqual(got, {"title": "This run made no trade.", "advice": advice})
        self.assertEqual(self.run_in_page("return Core.absent(given, 'trades').advice;", {"trades": []}), neither)

    # ---- the drawdown ----------------------------------------------------------------------------

    def test_the_drawdown_is_measured_from_the_highest_point_so_far(self):
        got = self.run_in_page("const d = Core.drawdown(Float64Array.from(given)); return [Array.from(d.depth), d.worst, d.from, d.at];",
                               [1000, 1040, 1010, 1060, 1000, 1030])
        self.assertEqual(got, [[0, 0, 30, 0, 60, 30], 60, 3, 4])

    def test_the_curve_is_held_against_the_figure_of_the_file(self):
        line = "The drawdown line has one point per bar. It is deepest on 2026-01-05 13:00, 60.00 below the peak of 2026-01-05 12:00."
        cases = {
            60.0: ("same", line),
            72.5: ("less", f"{line} The deepest drawdown of 72.50 was reached inside a bar, where the line has no point."),
            45.0: ("more", f"{line} The line takes an open trade's profit into its peaks, so it can fall further than the figure at the top: those 45.00 count from the highest point of the closed trades, as TradingView does."),
            None: ("alone", line),
        }
        for figure, (verdict, text) in cases.items():
            with self.subTest(figure=figure):
                document = report()
                document["metrics"]["equity"]["max_equity_drawdown"] = figure
                self.assertEqual(self.said(document, "fallNote"), {"verdict": verdict, "text": text})

    # ---- the list of trades ------------------------------------------------------------------------

    def test_trades_are_sorted_and_chosen(self):
        """The third trade has no profit in the file and stands last both ways, equal ones keep their order."""
        rows = [trade(1, "long", "09:00", "10:00", 5.0), trade(2, "short", "09:00", "10:00", -3.0), trade(3, "long", "09:00", "10:00", None),
                trade(4, "short", "09:00", "10:00", 5.0), trade(5, "long", "09:00", "10:00", 7.0, open_at_end=True)]
        asked = {("all", "n", False): [0, 1, 2, 3, 4], ("all", "pnl", False): [1, 0, 3, 4, 2], ("all", "pnl", True): [4, 0, 3, 1, 2],
                 ("long", "n", True): [4, 2, 0], ("short", "pnl", False): [1, 3], ("winners", "pnl", False): [0, 3], ("losers", "pnl", False): [1]}
        got = self.run_in_page("const t = Core.trades(given.rows); return given.asked.map(([keep, key, down]) => Array.from(Core.order(t, keep, key, down)));",
                               {"rows": rows, "asked": list(asked)})
        self.assertEqual(got, list(asked.values()))

    def test_prices_have_the_decimals_of_the_file(self):
        """Three averages in a hundred prices do not count; where most have endless decimals, six digits are shown."""
        lists = [[100.25, 100.5, 101], [1.25] * 97 + [1 / 3] * 3, [0.00012345, 0.0002], [], [100 / 3, 200 / 3]]
        self.assertEqual(self.run_in_page("return given.map(list => Core.places(list));", lists), [2, 2, 8, 0, 4])

    def test_the_number_with_the_most_digits_is_found(self):
        self.assertEqual(self.run_in_page("return Core.longest([1.5, -0.125, NaN, 1200]);"), -0.125)

    # ---- the curve -----------------------------------------------------------------------------------

    def test_thinning_keeps_first_lowest_highest_and_last_of_each_column(self):
        """Twelve points in three columns: the peak 9, a flat stretch, then the dip 0 and the peak 8."""
        got = self.run_in_page("return Core.thin(given.map((v, i) => i), given, 0, given.length, 0, 12, 3);", [1, 2, 9, 3, 4, 4, 4, 4, 5, 0, 8, 6])
        self.assertEqual(got, [0, 2, 3, 4, 7, 8, 9, 10, 11])

    def test_thinning_of_half_a_million_points_loses_no_peak(self):
        got = self.run_in_page("""
            const n = 500000, time = new Float64Array(n).map((v, i) => i), value = time.map(i => Math.sin(i / 9000));
            value[123456] = 5; value[345678] = -5;
            const kept = Core.thin(time, value, 0, n, 0, n, 1200);
            return [kept.length <= 4 * 1200, kept.includes(123456), kept.includes(345678), kept[0], kept[kept.length - 1]];""")
        self.assertEqual(got, [True, True, True, 0, 499999])

    def test_pointing_finds_the_nearest_point_and_a_narrow_peak(self):
        """At 21 it is 20. Between 10 and 20, with room for both, the value pointed at decides."""
        got = self.run_in_page("return given.map(([t, value, half]) => Core.nearest([0, 10, 20, 30, 40], [5, 1, 9, 5, 5], t, value, half));",
                               [[21, 0, 0], [26, 0, 1], [15, 1, 6], [15, 9, 6], [99, 5, 1], [-5, 5, 1]])
        self.assertEqual(got, [2, 3, 1, 2, 4, 0])

    def test_the_scale_has_round_steps(self):
        """Asked for are steps of 20, 0.25, 62.5, 100 and 250,000. The round step nearest to 62.5 is 50.
        10.05K is no shorter than 10,050, so it stays as it is; 10.1K is shorter than 10,100."""
        got = self.run_in_page("return given.map(([min, max, about]) => Core.ticks(min, max, about).map(t => t.text));",
                               [[0, 100, 5], [-0.5, 0.5, 4], [9900, 10150, 4], [9900, 10200, 3], [1000000, 1500000, 2]])
        self.assertEqual(got, [["0", "20", "40", "60", "80", "100"], [f"{MINUS}0.50", f"{MINUS}0.25", "0", "0.25", "0.50"],
                               ["9,900", "9,950", "10,000", "10,050", "10,100", "10,150"], ["9.9K", "10.0K", "10.1K", "10.2K"], ["1.00M", "1.25M", "1.50M"]])

    def test_the_time_axis_names_days_months_and_years(self):
        asked = [["2026-01-05 09:00", "2026-01-05 12:00", 3], ["2026-01-31 12:00", "2026-02-02 12:00", 4], ["2025-10-15 00:00", "2026-04-15 00:00", 6]]
        got = self.run_in_page("return given.map(([from, to, about]) => Core.timeTicks(from, to, about).map(t => t.text));",
                               [[moment(start), moment(end), about] for start, end, about in asked])
        self.assertEqual(got, [["5 Jan 09:00", "10:00", "11:00", "12:00"], ["12:00", "1 Feb", "12:00", "2 Feb", "12:00"],
                               ["Nov 2025", "Dec", "2026", "Feb", "Mar", "Apr"]])

    def test_numbers_and_times_are_written_for_people(self):
        got = self.run_in_page("""return [Core.fixed(-1234.5, 2), Core.fixed(-0.001, 2), Core.fixed(12, 0, true),
            Core.utc(given, 'day'), Core.utc(given, 'minute'), Core.utc(given, 'second')];""", moment("2026-01-05 09:30"))
        self.assertEqual(got, [f"{MINUS}1,234.50", "0.00", "+12", "2026-01-05", "2026-01-05 09:30", "2026-01-05 09:30:00"])


if __name__ == "__main__":
    unittest.main()
