#!/usr/bin/env python3
"""live/receiver.py is ended and started again in its worst moments, and its act() fails: each order goes out once and in turn.

Usage: live_receiver_scenes.py [path of receiver.py]. It sends the messages itself, on this machine; no broker, no pineforge-live."""
import atexit, hashlib, hmac, json, os, random, re, socket, sqlite3, subprocess, sys, tempfile, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RECEIVER = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "live" / "receiver.py"
WORD = "a word of this test"
MANY_ADDRESSES = sys.platform == "linux"   # a Mac has only 127.0.0.1
# the example as it is, with an act() that writes down which order it was given
START = """import importlib.util, os, sys, time
spec = importlib.util.spec_from_file_location("receiver", sys.argv[1])
receiver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(receiver)
def act(message):
    if message["order"]["contracts"] == 18 and not os.path.exists("line.txt"):
        raise receiver.NotSent("no line")
    if message["deployment"] != "test":
        with open("others.txt", "a") as file:
            file.write(f"{message['sequence']}\\n")
        return
    with open("acted.txt", "a") as file:
        file.write(f"{message['sequence']}\\n")
    with open("units.txt", "a") as file:
        file.write(f"{message['sequence']}:{message['order']['contracts']:g}\\n")
    while message["order"]["contracts"] in (17, 2.5) and not os.path.exists("back.txt"):
        time.sleep(0.02)
    if message["order"]["contracts"] in (40, 1234572):
        return receiver.Filled(5)
    if message["order"]["contracts"] == 41:
        return receiver.Filled(0)
    if message["order"]["contracts"] == 42:
        return receiver.Filled(43)
    if message["order"]["contracts"] == 0.3:
        return receiver.Filled(0.1 + 0.2)
    if message["order"]["contracts"] == 13:
        raise KeyError("a slip behind the broker's call")
    if message["order"]["contracts"] == 14:
        time.sleep(60)
    if message["order"]["contracts"] == 15 and len(open("acted.txt").read().split()) < 5:
        raise TimeoutError("no answer")
    if message["order"]["contracts"] == 16:
        raise receiver.Refused("no money")
receiver.act, receiver.SECONDS_BETWEEN = act, 0
receiver.EXITS_GO_AGAIN = "exits" in os.environ
if "hangs" in os.environ:
    receiver.cry = lambda text: time.sleep(60)
receiver.main(sys.argv[2:])
"""


class Running:
    def __init__(self, folder, *before, **switch):
        self.folder, self.switch = Path(folder), switch
        (self.folder / "start.py").write_text(START)
        self.address = "127.%d.%d.%d" % tuple(random.randrange(1, 255) for _ in range(3)) if MANY_ADDRESSES else "127.0.0.1"
        with socket.socket() as free:
            free.bind((self.address, 0))
            self.port = free.getsockname()[1]
        if before:
            self.type(*before)
        self.start()

    def start(self):
        self.one = subprocess.Popen([sys.executable, "start.py", str(RECEIVER), f"{self.address}:{self.port}"], cwd=self.folder, env={**os.environ, "MY_WEBHOOK_SECRET": WORD, **self.switch}, stdout=open(self.folder / "shown.txt", "a"),
                                    stderr=open(self.folder / "cries.txt", "a"))
        atexit.register(self.one.kill)
        until(lambda: self.answers(), "the receiver starts")

    def answers(self):
        try:
            socket.create_connection((self.address, self.port), 1).close()
            return True
        except OSError:
            return False

    def end(self):
        self.one.kill()
        self.one.wait()

    def type(self, *words, right=True):
        done = subprocess.run([sys.executable, "start.py", str(RECEIVER), *words], cwd=self.folder, capture_output=True, text=True)
        expect(done.returncode == 0, right, f"{' '.join(words)}: {done.stdout}{done.stderr}")
        return done.stdout + done.stderr

    def send(self, number, word=WORD, contracts=1, exit_of=None, signature=None, run="test"):
        """odd numbers are exits, each of the entry in front of it, even ones entries; or the exit of another entry"""
        side, an_exit = "sell" if (number - 1) // 2 % 2 == 0 else "buy", number % 2 == 1 or exit_of is not None
        body = json.dumps({"deployment": run, "sequence": number, "timestamp": number, "symbol": "TEST", "order": {
            "leg": "exit" if an_exit else "entry", "action": side, "contracts": contracts, "reduce_only": an_exit, "entry_incarnation": exit_of or number - number % 2 or 1}}).encode()
        signature = signature or "sha256=" + hmac.new(word.encode(), body, hashlib.sha256).hexdigest()
        request = urllib.request.Request(f"http://{self.address}:{self.port}/", body, {"X-PineForge-Signature": signature})
        try:
            return urllib.request.urlopen(request, timeout=10).status
        except urllib.error.HTTPError as error:
            return error.code
        except (urllib.error.URLError, ConnectionError):
            return "no answer"

    def done(self, state="done"):   # how many orders it has written down as done
        book = sqlite3.connect(f"file:{self.folder / 'orders.db'}?mode=ro", uri=True, timeout=10)
        try:
            return book.execute("select count(*) from orders where state = ?", (state,)).fetchone()[0]
        finally:
            book.close()

    def cries(self):
        return (self.folder / "cries.txt").read_text()

    def acted(self):
        file = self.folder / "acted.txt"
        return [int(line) for line in file.read_text().split()] if file.exists() else []

    def others(self):   # what has gone out of other runs
        file = self.folder / "others.txt"
        return [int(line) for line in file.read_text().split()] if file.exists() else []

    def units(self):   # number:units of each order that act() was given
        file = self.folder / "units.txt"
        return file.read_text().split() if file.exists() else []


def until(true, what):
    end = time.time() + 20
    while not true():
        if time.time() > end:
            sys.exit(f"FAILED: {what}")
        time.sleep(0.02)


def expect(got, want, what):
    if got != want:
        sys.exit(f"FAILED: {what}: {got}, expected {want}")


def ended_when_the_exit_comes(folder):
    run = Running(folder)
    expect([run.send(n) for n in range(1, 7)], [200] * 6, "the first six orders")
    until(lambda: run.done() == 6, "the first six orders are done")
    run.end()
    expect(run.send(7), "no answer", "order 7 meets a closed line")
    run.start()
    expect(run.send(8), 200, "order 8 in front of order 7")
    time.sleep(0.3)
    expect(run.acted(), [1, 2, 3, 4, 5, 6], "order 8 waits for order 7")
    expect(run.send(7), 200, "order 7 a second time")
    until(lambda: len(run.acted()) >= 8, "orders 7 and 8")
    expect(run.acted(), [1, 2, 3, 4, 5, 6, 7, 8], "each order once and in turn")
    run.end()


def ended_while_an_order_waits(folder):
    run = Running(folder)
    expect([run.send(n) for n in (1, 2, 3, 4, 5, 6, 8)], [200] * 7, "order 8 is answered and waits for order 7")
    until(lambda: run.done() == 6, "the first six orders are done")
    run.end()
    run.start()
    expect(run.send(7, "another word"), 401, "a message signed with another word")
    time.sleep(0.3)
    expect(run.acted(), [1, 2, 3, 4, 5, 6], "it is not written down, order 8 still waits")
    expect(run.send(7), 200, "order 7")
    until(lambda: len(run.acted()) >= 8, "orders 7 and 8")
    expect([run.send(7), run.send(8)], [200, 200], "both a second time")
    time.sleep(0.3)
    expect(run.acted(), [1, 2, 3, 4, 5, 6, 7, 8], "each order once and in turn")
    run.end()


def put_in_front_of_a_run_that_is_going_on(folder):
    run = Running(folder, "--after", "test", "7")
    expect([run.send(7), run.send(6), run.send(8)], [200, 200, 200], "orders 7 and 6 once more, then 8")
    until(lambda: run.done() == 2, "order 8")
    expect(run.acted(), [8], "only what lies behind order 7")
    expect(run.done("waiting"), 0, "orders 7 and 6 are left alone")
    until(lambda: "HAVE YOU BEGUN THE RUN ANEW, WITH A NEW LEDGER AND THE SAME ADDRESS?" in run.cries(), "it says that it leaves orders 7 and 6 out")
    expect(len(run.cries().splitlines()), 1, "and says it once")
    run.end()


def a_new_ledger(folder):
    run = Running(folder)
    expect([run.send(n) for n in (1, 2, 3)], [200] * 3, "three orders")
    until(lambda: run.done() == 3, "all three")
    expect([run.send(1, contracts=2), run.send(4), run.send(1)], [409] * 3, "number 1 comes with another order in it, then number 4: nothing of this run is taken any more")
    run.end()
    run.start()
    expect(run.send(5), 409, "the same when it is started again")
    time.sleep(0.3)
    expect(run.acted(), [1, 2, 3], "nothing goes out")
    until(lambda: "RUN test HAS BEGUN ANEW" in run.cries(), "it says so")
    expect([word in run.cries() for word in ("another ending behind the address", "--after test 999999", "take the orders.db")], [True, True, False], "and the way out, which leaves the other runs' numbers alone")
    run.end()


def after_typed_late(folder):
    run = Running(folder)
    expect([run.send(11), run.send(12)], [200, 200], "orders 11 and 12 of a run that began before")
    run.type("--after", "test", "12")
    expect(run.send(13), 200, "order 13")
    until(lambda: run.acted() == [13], "only what lies behind order 12")
    expect(run.done("waiting"), 0, "nothing is left waiting")
    run.end()


def exits_go_again_by_themselves(folder):
    run = Running(folder, exits="1")
    expect([run.send(1), run.send(2), run.send(3, contracts=15), run.send(4)], [200] * 4, "four orders, act() fails twice behind the third, an exit")
    until(lambda: run.done() == 4, "all four")
    expect(run.acted(), [1, 2, 3, 3, 3, 4], "the exit goes until the broker answers, then the entry behind it")
    run.end()


def nobody_knows(folder, contracts, how, after, **switch):
    run = Running(folder, **switch)
    silent = socket.create_connection((run.address, run.port))   # a line that opens and says nothing holds nobody up
    expect([run.send(1), run.send(2, contracts=contracts), run.send(3)], [200, 200, 200], "three orders, the second one goes wrong")
    until(lambda: run.acted() == [1, 2], "the broker has order 2")
    if contracts == 14:
        run.end()
        run.start()
    until(lambda: "NOBODY KNOWS" in run.cries(), "it says that nobody knows")
    expect([word in run.cries() for word in ("look once more", "--after test 999999")], [True, True], "that one look isn't enough, and what to type if the run was begun anew since")
    expect([word in run.cries() for word in (f"ORDER 2, SELL {contracts} TEST, entry, price of 01 Jan 00:00 UTC, which came here at ", "begun this run anew AFTER that moment", "SINCE THIS ORDER CAME", "there is no way back")], [True] * 4, "which order it is, since when the run would have to be new, and that 999999 can't be taken back")
    expect(bool(re.search(r"which came here at \d\d [A-Z][a-z]{2} \d\d:\d\d:\d\d: NOBODY KNOWS", run.cries())), True, "the hour with its day, for the message can stand over a night")
    text = run.cries()[run.cries().index("NOBODY KNOWS"):]
    expect(text.index("--done test 2") < text.index("--leave test 2") < text.index("--after test 999999"), True, "the three words for this order stand in front of the one for a run begun anew")
    expect(run.send(4), 200, "one more order, it looks at once")
    time.sleep(0.3)
    expect(run.acted(), [1, 2], "order 2 is not sent again, and nothing passes it")
    said = run.type(how, "test", "2")
    expect({"--done": f"counts as filled, with {contracts} units", "--again": "goes out once more", "--leave": "is left out for good"}[how] in said, True, f"{how} says that it has been taken")
    until(lambda: run.acted() == after, f"{how}: {after}")
    silent.close()
    run.end()


def act_fails_behind_the_order(folder):
    nobody_knows(folder, 13, "--done", [1, 2, 3, 4])


def an_entry_waits_with_the_switch_on(folder):
    nobody_knows(folder, 13, "--done", [1, 2, 3, 4], exits="1")


def ended_while_act_runs(folder):
    nobody_knows(folder, 14, "--again", [1, 2, 2])


def an_entry_that_nobody_wants_any_more(folder):
    nobody_knows(folder, 13, "--leave", [1, 2, 4])


def the_exits_of_a_refused_entry(folder):
    run = Running(folder)
    expect([run.send(1), run.send(2, contracts=16), run.send(3), run.send(4, exit_of=2), run.send(5, exit_of=1), run.send(6)], [200] * 6, "the broker refuses order 2, an entry; 3 and 4 are its exits, 5 is another entry's")
    until(lambda: run.done() == 3, "orders 1, 5 and 6")
    expect(run.acted(), [1, 2, 5, 6], "the exits of order 2 are left out, nothing else")
    until(lambda: run.cries().count("is left out") == 2, "it says it of both")
    expect("don't deal it by hand" in run.cries(), True, "and that nobody would close an entry that is dealt by hand now")
    run.end()


def a_cry_that_hangs(folder):
    run = Running(folder, hangs="1")
    expect([run.send(1), run.send(2, contracts=16), run.send(3), run.send(4)], [200] * 4, "the broker refuses order 2, and the mail about it hangs")
    until(lambda: run.acted() == [1, 2, 4], "order 4 doesn't wait for the mail")
    run.end()


def a_second_one_in_the_same_folder(folder):
    run = Running(folder)
    second = subprocess.Popen([sys.executable, "start.py", str(RECEIVER), f"{run.address}:0"], cwd=folder, env={**os.environ, "MY_WEBHOOK_SECRET": WORD}, stdout=subprocess.DEVNULL, stderr=open(run.folder / "second.txt", "w"))
    atexit.register(second.kill)
    until(lambda: second.poll() is not None, "the second one doesn't start")
    expect([second.returncode, "another receiver runs in" in (run.folder / "second.txt").read_text()], [1, True], "and says why")
    run.end()
    run.start()
    expect(run.send(1), 200, "the first one was ended by force, and starts again")
    run.end()


def after_typed_at_a_run_that_has_begun_anew(folder):
    run = Running(folder)
    expect([run.send(n) for n in (1, 2, 3)], [200] * 3, "three orders")
    until(lambda: run.done() == 3, "all three")
    expect([run.send(1, contracts=2), run.send(2, contracts=2)], [409] * 2, "a new ledger begins with other orders")
    expect([word in run.type("--after", "test", "1", right=False) for word in ("has begun anew", "999999", "take the orders.db")], [True, True, False], "--after says no, why, and what to type")
    expect(run.send(2, contracts=2), 409, "nothing of the new run is taken")
    time.sleep(0.3)
    expect(run.acted(), [1, 2, 3], "and nothing goes out")
    expect([run.send(n, run="other") for n in (1, 2)], [200, 200], "another run at the same receiver")
    until(lambda: run.others() == [1, 2], "it goes on")
    run.type("--after", "test", "999999")
    run.end()
    (run.folder / "cries.txt").write_text("")
    run.start()
    expect([run.send(3, contracts=2), run.send(4, contracts=2), run.send(1), run.send(3, run="other")], [200] * 4, "both runs once more, behind that word")
    until(lambda: run.others() == [1, 2, 3], "the other run goes on")
    until(lambda: "HAVE YOU BEGUN THE RUN ANEW, WITH A NEW LEDGER AND THE SAME ADDRESS?" in run.cries(), "it says that it leaves them out")
    time.sleep(1.2)
    expect([run.acted(), "HAS BEGUN ANEW" in run.cries()], [[1, 2, 3], False], "nothing of the old name goes out, and the message has ended")
    run.end()


def the_old_run_waits_here_while_a_new_one_begins(folder):
    for how, orders, comes in (("missing", ((1, 1), (3, 1), (4, 1)), "is missing"), ("nobody knows", ((1, 1), (2, 13), (3, 1)), "NOBODY KNOWS"), ("no line", ((1, 1), (2, 18), (3, 1)), "has not left")):
        there = Path(folder) / how
        there.mkdir()
        run = Running(there)
        expect([run.send(n, contracts=c) for n, c in orders], [200] * 3, f"{how}: three orders of the old run")
        until(lambda: run.done() == 1, f"{how}: the first one is done")
        if how == "missing":   # it says so behind twenty seconds: they have passed
            run.end()
            book = sqlite3.connect(there / "orders.db")
            book.execute("update orders set came = came - 60")
            book.commit()
            book.close()
            run.start()
        until(lambda: comes in run.cries(), f"{how}: it says so")
        expect(how == "no line" or "--after test 999999" in run.cries(), True, f"{how}: and what to type if the run was begun anew")
        expect(how != "missing" or "SINCE ORDER 3 CAME, AT " in run.cries(), True, "missing: since when the run would have to be new")
        before = run.acted()
        said = run.type("--after", "test", "999999")
        expect([word in said for word in ("count as done", "there is no way back", "Its last order came")], [True] * 3, f"{how}: what the word has done, and how old the run's last order is")
        (there / "line.txt").touch()
        expect([run.send(2), run.send(5), run.send(1, run="test-2"), run.send(2, run="test-2")], [200] * 4, f"{how}: the missing one comes, the line is back, the new run begins")
        until(lambda: run.others() == [1, 2], f"{how}: the new run's orders go out")
        time.sleep(1.2)
        expect(run.acted(), before, f"{how}: nothing of the old run beside them")
        run.end()


def dealt_by_hand_while_the_line_is_down(folder):
    run = Running(folder)
    expect([run.send(1), run.send(2, contracts=18), run.send(3)], [200] * 3, "the line is down at order 2")
    until(lambda: "has not left" in run.cries(), "it says so")
    expect([word in run.cries() for word in ("DON'T DEAL IT BY HAND", "--after test 2")], [True, True], "that it goes out by itself, and what to type first")
    run.type("--after", "test", "2")
    (run.folder / "line.txt").touch()
    until(lambda: run.acted() == [1, 3], "order 3 goes out, order 2 doesn't")
    time.sleep(1.2)
    expect(run.acted(), [1, 3], "nor later")
    run.end()


def the_word_in_another_folder_or_with_a_wrong_name(folder):
    here, elsewhere = Path(folder) / "here", Path(folder) / "elsewhere"
    here.mkdir()
    elsewhere.mkdir()
    run = Running(here)
    expect([run.send(1), run.send(2, contracts=18), run.send(3)], [200] * 3, "order 2 waits for the line")
    until(lambda: "has not left" in run.cries(), "it says so")
    said = run.type("--after", "tes", "999999", right=False)
    expect([word in said for word in ("NOTHING IS TAKEN BACK", "known here: test")], [True, True], "a sign too few: it says no, and which names it knows")
    run.folder = elsewhere
    (elsewhere / "start.py").write_text(START)
    said = run.type("--after", "test", "999999", right=False)
    expect([word in said for word in ("NOTHING IS TAKEN BACK", "receiver's own folder", "known here: none")], [True, True, True], "another folder: it says no")
    run.folder = here
    expect(run.done("waiting") + run.done("sending") >= 1, True, "order 2 waits still, as it said")
    run.type("--after", "test", "999999")
    (here / "line.txt").touch()
    time.sleep(1.5)
    expect(run.acted(), [1], "with the whole name in the right folder nothing goes out any more")
    run.end()


def the_same_order_once_more(folder):
    run = Running(folder)
    shown = lambda: (Path(folder) / "shown.txt").read_text()
    expect([run.send(1), run.send(2)], [200, 200], "two orders")
    until(lambda: run.done() == 2, "both")
    expect([run.send(2), run.send(1)], [200, 200], "both once more, word for word, within seconds")
    until(lambda: all(f"order {n} of run test has come once more" in shown() for n in (1, 2)), "the screen says so for each")
    expect("ONCE MORE" in run.cries(), False, "nobody is woken for a try again")
    run.end()
    book = sqlite3.connect(Path(folder) / "orders.db")
    book.execute("update orders set came = came - 3600")
    book.commit()
    book.close()
    run.start()
    expect([run.send(2), run.send(1)], [200, 200], "an hour later: a run begun anew inside the same bar has the old one's name, and its number 1 is the old one's to the letter")
    until(lambda: "ORDER 1 OF RUN test HAS COME ONCE MORE, 60 minutes behind the first time" in run.cries(), "somebody is woken")
    expect("another ending behind the address" in run.cries(), True, "and told what to do")
    expect(run.cries().count("ONCE MORE,"), 1, "once, and not for order 2")
    expect(run.acted(), [1, 2], "each has gone out once")
    run.end()


def a_signature_in_other_signs(folder):
    run = Running(folder)
    expect([run.send(1, signature="sha256=\u00e4\u00f6\u00fc"), run.send(1, signature="\u00ff")], [401, 401], "signatures with signs that none has")
    expect([run.send(1), run.send(2)], [200, 200], "the right ones behind them")
    until(lambda: run.acted() == [1, 2], "orders 1 and 2")
    run.end()


def only_a_part_of_an_entry_went_in(folder):
    run = Running(folder)
    expect([run.send(1), run.send(2, contracts=40), run.send(3, contracts=4), run.send(4, contracts=36), run.send(5, contracts=30, exit_of=2)], [200] * 5, "5 of the 40 units of order 2 went in; 3 and 5 are its exits, 4 is another entry")
    until(lambda: run.done() == 5, "all five")
    expect(run.units(), ["1:1", "2:40", "3:4", "4:36", "5:1"], "the exits close no more than what went in")
    run.end()
    run.start()
    expect([run.send(6, contracts=6, exit_of=2), run.send(7, contracts=36, exit_of=4), run.send(8, contracts=2)], [200] * 3, "one exit more of each of the two, behind a start")
    until(lambda: run.acted()[-1] == 8, "order 8")
    expect(run.units()[5:], ["7:36", "8:2"], "nothing of order 2 is left to close, the other entry is there as a whole")
    expect([run.send(9, contracts=2, exit_of=8), run.send(10, contracts=14), run.send(11, contracts=14, exit_of=10)], [200] * 3, "one entry more, and its exit")
    until(lambda: run.acted()[-1] == 10, "the broker has order 10")
    run.end()
    run.start()
    until(lambda: "ORDER 10, SELL 14 TEST, entry, " in run.cries(), "nobody knows how much of order 10 went in")
    run.type("--done", "test", "10", "13")
    until(lambda: "ORDER 11, " in run.cries(), "nor whether its exit did")
    expect("ORDER 11, BUY 13 TEST, exit, " in run.cries(), True, "it names the units that have left, not those of the message: these are what the broker shows")
    run.end()


def nothing_of_an_entry_went_in(folder):
    run = Running(folder)
    expect([run.send(1), run.send(2, contracts=41), run.send(3), run.send(4)], [200] * 4, "no unit of order 2 went in; 3 is its exit")
    until(lambda: run.acted() == [1, 2, 4], "the exit is left out")
    run.end()


def an_exit_that_is_filled_in_part(folder):
    run = Running(folder)
    expect([run.send(1), run.send(2, contracts=1234572), run.send(3, contracts=1234572), run.send(4)], [200] * 4, "5 units of order 2, an entry, are filled, and 5 of order 3, its exit")
    expect([run.send(6, contracts=2000000), run.send(5, contracts=1234572, exit_of=4), run.send(7, contracts=1234572)], [200] * 3, "orders 5 and 7 are exits as well, and 5 of their 1234572 units are filled")
    until(lambda: run.acted() == [1, 2, 3, 4, 5, 6, 7], "all seven")
    until(lambda: run.cries().count("1234567 UNITS OF YOUR POSITION ARE STILL OPEN") == 2, "it says of both what is still open")
    expect(len(run.cries().splitlines()), 2, "and nothing of order 3, for no more of order 2 went in")
    run.end()


def more_than_was_asked_for(folder):
    run = Running(folder)
    expect([run.send(1), run.send(2, contracts=42), run.send(3)], [200] * 3, "act() says 43 of 42 units")
    until(lambda: "NOBODY KNOWS" in run.cries(), "that can't be: a person has to look")
    run.type("--done", "test", "2", "7")
    until(lambda: run.acted() == [1, 2, 3], "then the exit goes")
    expect(run.send(5, contracts=30, exit_of=2), 200, "one exit more of the 7 units that the person has named")
    expect(run.send(4), 200, "and the entry in front of it")
    until(lambda: run.acted()[-1] == 5, "order 5")
    expect(run.units(), ["1:1", "2:42", "3:1", "4:1", "5:6"], "it closes what is left of them")
    run.end()


def parts_that_add_up_to_the_whole(folder):
    run = Running(folder)
    expect([run.send(1), run.send(2, contracts=0.3), run.send(3, contracts=0.3)], [200] * 3, "orders 2 and 3 are filled in two parts, 0.1 and 0.2, which make a little more than 0.3")
    expect(run.send(4), 200, "order 4")
    until(lambda: run.acted() == [1, 2, 3, 4], "each counts as filled")
    expect([run.cries(), run.units()[1:3]], ["", ["2:0.3", "3:0.3"]], "and nobody is called")
    run.end()


def typed_while_act_runs(folder):
    run = Running(folder)
    expect([run.send(1), run.send(2, contracts=17), run.send(3)], [200] * 3, "act() is busy with order 2, an entry; 3 is its exit")
    until(lambda: run.acted() == [1, 2], "act() has order 2")
    expect("still busy" in run.type("--leave", "test", "2", right=False), True, "--leave says no, and why")
    (run.folder / "back.txt").touch()
    until(lambda: run.acted() == [1, 2, 3], "act() comes back, order 2 went in: its exit goes out")
    run.end()


def an_exit_typed_as_done_while_act_runs(folder):
    run = Running(folder)
    expect([run.send(1), run.send(2, contracts=40), run.send(3, contracts=2.5), run.send(5, contracts=30, exit_of=2)], [200] * 4, "5 units of order 2 went in, act() is busy with order 3, which closes 2.5 of them; order 5 closes the rest")
    until(lambda: run.acted() == [1, 2, 3], "act() has order 3")
    expect("still busy" in run.type("--done", "test", "3", right=False), True, "--done says no, and why")
    (run.folder / "back.txt").touch()
    expect(run.send(4), 200, "the entry between them")
    until(lambda: run.acted() == [1, 2, 3, 4, 5], "all five")
    expect(run.units(), ["1:1", "2:40", "3:2.5", "4:1", "5:2.5"], "the units of order 3 are taken off once")
    run.end()


def typed_between_the_end_and_the_next_start(folder):
    run = Running(folder)
    expect([run.send(1), run.send(2, contracts=14), run.send(3)], [200] * 3, "act() is busy with order 2 for a minute")
    until(lambda: run.acted() == [1, 2], "act() has order 2")
    run.end()
    run.type("--done", "test", "2")
    run.start()
    until(lambda: run.acted() == [1, 2, 3], "the word has been taken, order 3 goes out")
    run.end()


def somebody_keeps_the_lock(folder):
    run = Running(folder)
    expect(run.send(1), 200, "order 1")
    until(lambda: run.acted() == [1], "order 1 goes out")
    lock = sqlite3.connect(Path(folder) / "act.lock", isolation_level=None, timeout=10)
    lock.execute("begin exclusive")
    expect(run.send(2), 200, "order 2 comes while a typed word hangs and keeps act.lock")
    until(lambda: "nothing goes out" in run.cries(), "it says that nothing goes out")
    expect(run.acted(), [1], "and nothing does")
    lock.close()
    until(lambda: run.acted() == [1, 2], "the lock is let go: order 2 goes out")
    run.end()


def a_book_of_the_first_form(folder):
    run = Running(folder)
    expect([run.send(1), run.send(2, contracts=16), run.send(3)], [200] * 3, "the broker refuses order 2, an entry")
    until(lambda: run.done("refused") == 2, "its exit is left out")
    run.end()
    book = sqlite3.connect(Path(folder) / "orders.db")   # the first form kept the orders alone
    for table in [name for (name,) in book.execute("select name from sqlite_master where type = 'table' and name <> 'orders'")]:
        book.execute(f"drop table {table}")
    book.commit()
    book.close()
    run.start()
    expect([run.send(4), run.send(5, exit_of=2), run.send(6)], [200] * 3, "one exit more of the refused entry, behind the start with this form")
    until(lambda: run.acted() == [1, 2, 4, 6], "it is left out as well")
    run.end()


SCENES = (ended_when_the_exit_comes, ended_while_an_order_waits, put_in_front_of_a_run_that_is_going_on, a_new_ledger, after_typed_late, act_fails_behind_the_order, ended_while_act_runs, exits_go_again_by_themselves,
          an_entry_waits_with_the_switch_on, an_entry_that_nobody_wants_any_more, the_exits_of_a_refused_entry, a_cry_that_hangs, a_second_one_in_the_same_folder, after_typed_at_a_run_that_has_begun_anew,
          a_signature_in_other_signs, only_a_part_of_an_entry_went_in, nothing_of_an_entry_went_in, an_exit_that_is_filled_in_part, more_than_was_asked_for, parts_that_add_up_to_the_whole, typed_while_act_runs,
          an_exit_typed_as_done_while_act_runs, typed_between_the_end_and_the_next_start, somebody_keeps_the_lock, a_book_of_the_first_form, the_old_run_waits_here_while_a_new_one_begins, dealt_by_hand_while_the_line_is_down, the_word_in_another_folder_or_with_a_wrong_name, the_same_order_once_more)


def play(scene):
    with tempfile.TemporaryDirectory() as folder:
        scene(folder)
    return f"{scene.__name__}: right"


with ThreadPoolExecutor(len(SCENES) if MANY_ADDRESSES else 1) as pool:   # side by side, each with an address of its own
    for line in pool.map(play, SCENES):
        print(line)
