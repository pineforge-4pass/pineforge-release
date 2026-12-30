#!/usr/bin/env python3
r"""A receiver for the orders of pineforge-live: it hands each order to act() in the order in which the run made them.

Orders that leave at one moment can arrive the other way round: the exit and the entry of a turn, or an entry and its own
stop when both are met in one bar. It listens on this machine alone, and every message is checked by its signature before
it is written down.

We have never tested pineforge-live with an order at a real broker. act() below only shows an order: nothing goes to
your broker until you have written it. What act() raises says what happens then:
  nothing      it comes back: that means THE WHOLE ORDER WAS FILLED, and the next one goes out. If your broker has filled only
               a part and the rest is given up, let act() end with `return Filled(units)`. The exits of such an entry close no
               more than what went in. If only a part of an exit was filled, the rest of your position is still open: the
               program tells you.
  Refused      your broker has said no. The program tells you and goes on with the next order. If it was an exit, your
               position may still be open: look there. If it was an entry, the exits of this entry are left out as well:
               your account never had what they close, so they could open a position the other way.
  NotSent      the order has certainly not left, the line is down for example: it is tried again every second.
  any other    NOBODY KNOWS WHETHER YOUR BROKER HAS THE ORDER, be it a line that broke or a slip behind the call. It is not
               sent again, nothing behind it goes out, no exit either, and the program tells you once a minute until you
               have looked and typed one of these beside it, in the same folder. Look, wait half a minute, or as long as
               your program and your broker can need, and look once more: some show an order late, and --again would send
               it a second time then.
                 python3 receiver.py --done DEPLOYMENT NUMBER         the broker has it: go on with the next one
                 python3 receiver.py --done DEPLOYMENT NUMBER UNITS   it has filled only so many units of it
                 python3 receiver.py --again DEPLOYMENT NUMBER        it hasn't: send it once more
                 python3 receiver.py --leave DEPLOYMENT NUMBER        it hasn't, and you don't want it any more
               The same when this program is ended while act() runs, and is started again. For exits EXITS_GO_AGAIN below
               can change that.
If your broker takes an order number of yours and refuses the same one a second time, give it the message's event_id (it has
64 signs; the first 32 will do). A new ledger on the same history file has the same event_ids as the old one, and they would
be refused: with another ending behind the address (see A RUN THAT YOU BEGIN ANEW) they are new ones.

Start it with the word that signs your messages, and behind it the run with the same one (first: mkdir -m 700 FOLDER). With a
routes file "secret_env": "MY_WEBHOOK_SECRET" stands in that file, and the address too:
  MY_WEBHOOK_SECRET='a long word of your own' python3 receiver.py [address:port]        without an address 127.0.0.1:8787
  MY_WEBHOOK_SECRET='a long word of your own' pineforge-live run ... --ledger FILE --control-dir FOLDER \
      --webhook-url http://127.0.0.1:8787 --allow-insecure-http --webhook-secret-env MY_WEBHOOK_SECRET
Do you start the run with `bash live.sh`, as in lesson 6? Then write --network host -e MY_WEBHOOK_SECRET behind
`docker run --rm -i` in it: inside the container 127.0.0.1 is the container itself, and without the first word no order
arrives here.
  python3 receiver.py --unsigned [address:port]        for a run that signs nothing: then whoever reaches it can send orders
  python3 receiver.py --after DEPLOYMENT NUMBER        for a run that is going on: your account has had its orders up to this number
DEPLOYMENT is the run's own name: this program shows it when the first order of a run comes.
A RUN THAT YOU BEGIN ANEW: do it by steps 3 and 5 of https://github.com/pineforge-4pass/pineforge-engine/issues/1810, for with
a new ledger alone every order since the end of your history comes once more. It counts from 1 again, so write another ending
behind the address in its line, such as http://127.0.0.1:8787/2: to this program that is another run. Without it a run begun
anew inside the same bar has the old one's name, and its first orders are taken for ones that were here already.
AS SOON AS YOU HAVE STOPPED THE OLD RUN, before you look into your account, type this in a second window, in this folder, with
the old run's name, all its 64 signs:
  python3 receiver.py --after DEPLOYMENT 999999
What of the old run still waits here never goes out then. Without it, it goes out as soon as a missing one comes or your
broker's line is back, also when you have compared your account already, and beside the new run's orders.
Several runs can send to one receiver. A second one needs a folder of its own: in the same folder it doesn't start.
It needs every order of a run: if the rules of a routes file send some of them elsewhere, it waits for them for good.
An order that didn't arrive shows when the next one comes. IF IT WAS THE LAST ONE NOTHING SHOWS IT, and your account stays
as it is. So let this go on beside the run, with the same word: every minute it sends once more whatever has failed.
Only with pineforge-live 2.0.2-repaired, https://github.com/pineforge-4pass/pineforge-engine/releases/tag/live-2.0.2-repaired :
with the program of 2.0.2 each call stays in the ledger, and after some days orders leave seconds late. With 2.0.2 take `sleep 3600`.
  while sleep 60; do pineforge-live redeliver --ledger FILE --deployment DEPLOYMENT --target default --failed-only --control-dir FOLDER; done
If you want to deal a missing order by hand, type this FIRST, with its number, and deal it then:
  python3 receiver.py --after DEPLOYMENT NUMBER
This program leaves the order out then when the loop sends it, and goes on with those behind it. Without that word your
account has it twice.
IS IT AN ENTRY, AND DOES ITS EXIT WAIT HERE ALREADY? Then don't deal it by hand, for the exit goes out as soon as you have
typed that word, ahead of your entry. Have it sent again instead, and both go out in their order.
(pineforge-live actions --ledger FILE --after 0   shows each order with its number, and whether it is an entry or an exit: "leg")
The orders are kept in orders.db, in the folder in which you start it, those of all runs that send here. Leave it there. Only for
a trial without real orders, and if no other run sends here: take it away to try the same run again.
"""
import hashlib, hmac, json, math, os, sqlite3, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Set it to True if your broker refuses a second order with the same number, or takes `reduce_only`: then an exit of which
# nobody knows goes again by itself until the broker answers. An entry always waits for you. Without either, a second exit can
# open a position the other way; with `reduce_only` alone, the exit of a part can close more than its part.
EXITS_GO_AGAIN = False
SECONDS_BETWEEN = 5   # two tries of such an exit


class Refused(Exception):
    pass


class NotSent(Exception):
    pass


class Filled:
    def __init__(self, units):
        self.units = float(units)


def act(message):
    """Your broker's call. An order that was missing and comes later goes out here at once, and so do those behind it, at
    whatever price there is then. How old is it? message["timestamp"] is the time of its price, in milliseconds:
      age = time.time() - message["timestamp"] / 1000
    If you want no old entry, refuse it here (if order["leg"] == "entry" and age > ...: raise Refused("too old")), but never
    an exit: those that belong to an entry that was refused are left out by themselves.
    With --mode bars an order of 2.0.2 is a whole chart bar old whenever it comes, so take more than that.
    Give the call a time limit: as long as it runs, nothing behind it goes out. If you let it ask your broker whether an
    order is there already: some show it only seconds later, so ask for a while, not once."""
    order = message["order"]
    print("order", message["sequence"], order["action"], order["contracts"], message["symbol"], "reduce only" if order["reduce_only"] else "", flush=True)


def cry(text):
    """a mail, a message to your phone: whatever wakes you"""
    print(time.strftime("%H:%M:%S"), text, file=sys.stderr, flush=True)


book = sqlite3.connect("orders.db", isolation_level=None, check_same_thread=False, timeout=30)
at_work = sqlite3.connect("act.lock", isolation_level=None, timeout=2)   # held while act() can run: a word that is typed waits for what comes back from it. The lock goes when the program ends, however it ends
one_at_a_time, news, said, tried, acting, word = threading.RLock(), threading.Event(), {}, {}, [], os.environ.get("MY_WEBHOOK_SECRET", "").encode()


ANEW = ("stop it, and begin anew once more by steps 3 and 5 of https://github.com/pineforge-4pass/pineforge-engine/issues/1810, with another ending behind the address, such as /2 (or /3, if it had /2). "
        "Leave this program and its orders.db as they are: the numbers of your other runs stand there, too")


def typed_as(run, number):
    return f"python3 receiver.py --after {run} {number}"


def what_it_is(message, units):
    """in front of whatever is said about an order: a phone often shows the first words alone. The units are those that act() was given: the exit of a part closes less than its message says"""
    order, moment = message["order"], message.get("timestamp")
    return f"{order['action'].upper()} {units:.12g} {message.get('symbol', '')}, {order['leg']}" + (f", price of {time.strftime('%d %b %H:%M', time.gmtime(moment / 1000))} UTC" if moment else "")


def hour(moment):
    return time.strftime("%d %b %H:%M:%S", time.localtime(moment))   # with its day: a message can stand over a night


NO_WAY_BACK = "it leaves out every later order of this name, and there is no way back"


def tell(text, about=None):
    """at once, and then once a minute as long as it is so"""
    if time.time() - said.get(about or text, 0) >= 60:
        said[about or text] = time.time()
        threading.Thread(target=try_to_cry, args=(text,), daemon=True).start()   # beside the orders: a mail that hangs holds none of them up


def try_to_cry(text):
    try:
        cry(text)
    except Exception as error:   # your cry() has failed: at least this machine's screen has it
        print(text, "| and cry() has failed:", repr(error), file=sys.stderr, flush=True)


def ask(question, *values):
    try:
        with one_at_a_time:
            return book.execute(question, values).fetchall()
    except sqlite3.Error as error:
        tell(f"orders.db in {os.getcwd()} can't be read or written, nothing goes out until it can: {error}", "orders.db")
        raise


ask("create table if not exists orders (run text, number integer, body text, state text, came real, primary key (run, number))")
# What your account still has of an entry that went in only in part, or not at all. Of every other entry it has what the run says.
# An entry and its exits have the same `entry_incarnation`.
ask("create table if not exists parts (run text, entry integer, units real, primary key (run, entry))")
for a_run, a_body in ask("select run, body from orders where state = 'refused' and body <> ''"):   # an orders.db of this program's first form has no parts
    if json.loads(a_body)["order"]["leg"] == "entry":
        ask("insert or ignore into parts values (?, ?, 0)", a_run, json.loads(a_body)["order"].get("entry_incarnation"))


def there(run, order):
    """how many units of this order can be filled: an exit closes no more than what is left of its entry"""
    left = ask("select units from parts where run = ? and entry = ?", run, order.get("entry_incarnation")) if order["leg"] == "exit" else []
    return min(order["contracts"], left[0][0]) if left else order["contracts"]


def settle(run, number, state, order, filled):
    """writes down what has become of an order, and in the same moment what your account has of its entry"""
    with one_at_a_time:
        ask("begin immediate")
        try:
            if order["leg"] == "exit":
                ask("update parts set units = max(0, round(units - ?, 9)) where run = ? and entry = ?", filled, run, order.get("entry_incarnation"))
            elif filled < order["contracts"]:
                ask("insert or replace into parts values (?, ?, ?)", run, order.get("entry_incarnation"), filled)
            ask("update orders set state = ? where run = ? and number = ?", state, run, number)
            ask("commit")
        except BaseException:
            book.rollback()
            raise


def act_in_turn():
    for (run,) in ask("select distinct run from orders where state in ('waiting', 'sending', 'another')"):
        if ask("select 1 from orders where run = ? and state = 'another'", run):
            tell(f"RUN {run} HAS BEGUN ANEW under its old name: an order has come with a number that is kept here, and it is another one. Nothing of this name goes out any more; your other runs here go on. This run's first orders may be missing in your account: {ANEW}. "
                 f"This message ends when you type, in {os.getcwd()}: {typed_as(run, 999999)}", (run, "another"))
            continue
        while True:
            number = ask("select coalesce(max(number), 0) + 1 from orders where run = ? and state in ('done', 'refused')", run)[0][0]
            row = ask("select body, state, came from orders where run = ? and number = ?", run, number)
            if not row:   # the next number isn't there: either all are done, or one is missing
                first, since = ask("select min(number), min(came) from orders where run = ? and state = 'waiting' and number > ?", run, number)[0]
                if first and time.time() - since > 20:
                    came = ask("select came from orders where run = ? and number = ?", run, first)[0][0]
                    tell(f"order {number} of run {run} is missing, the later ones wait for it. HAVE YOU BEGUN THIS RUN ANEW SINCE ORDER {first} CAME, AT {hour(came)}, WITH A NEW LEDGER? Then type, in {os.getcwd()}: {typed_as(run, 999999)}   (else these go out beside the new run's; {NO_WAY_BACK}). "
                         f"HAS YOUR ACCOUNT HAD THIS RUN'S ORDERS UP TO {first - 1} ALREADY, by another program or by hand? Then type: {typed_as(run, first - 1)}   (those that wait go out then; with a higher number those up to it are left out). "
                         f"IF NEITHER IS SO, have the missing one sent again: pineforge-live redeliver --ledger FILE --deployment {run} --target default --failed-only --control-dir FOLDER   (type it in the folder of the run's ledger; FILE is what stands behind --ledger in the run's line, FOLDER what stands behind --control-dir; a run without --control-dir has to be stopped first, and this line goes without it; if your routes send that order elsewhere, it never comes)", (run, number, "missing"))
                break
            message, state = json.loads(row[0][0]), row[0][1]
            again, an_exit = EXITS_GO_AGAIN and message["order"]["reduce_only"], message["order"]["leg"] == "exit"
            if state == "sending" and not again:
                which = what_it_is(message, there(run, message["order"]))
                tell(f"ORDER {number}, {which}, which came here at {hour(row[0][2])}: NOBODY KNOWS WHETHER YOUR BROKER HAS IT, and nothing behind it goes out, no exit either. (Only if you have begun this run anew AFTER that moment, with a new ledger, nothing but the last sentence here is for you.) Look there, wait half a minute, or as long as your program and your broker can need, and look once more, for some show an order late. "
                     f"Then type, in {os.getcwd()}: python3 receiver.py --done {run} {number}   if it has it (and the units behind it, if only a part was filled), or --again {run} {number}   if it hasn't, or --leave {run} {number}   if it hasn't and you don't want it any more. "
                     f"NONE OF THESE THREE IF YOU HAVE BEGUN THIS RUN ANEW SINCE THIS ORDER CAME, WITH A NEW LEDGER: then {typed_as(run, 999999)}   ({NO_WAY_BACK})", (run, number, "nobody knows"))
                break
            if state == "sending" and time.time() - tried.get(run, 0) < SECONDS_BETWEEN:
                break
            by_hand = f"DON'T DEAL IT BY HAND BESIDE THIS, it would go out as well: type this first, in {os.getcwd()}: {typed_as(run, number)}   (or with 999999, if you have begun this run anew since this order came, with a new ledger: {NO_WAY_BACK})"
            order, units = message["order"], there(run, message["order"])
            if units <= 0:
                tell(f"order {number} of run {run} is left out: it is an exit, and your account has nothing of its entry: that was refused, or what went in is closed already")
                settle(run, number, "refused", order, 0)
                continue
            if units < order["contracts"]:
                print(f"order {number} of run {run} closes {units:.12g} units and not {order['contracts']:.12g}: no more is left of what went in", flush=True)
                order["contracts"] = units
            ask("update orders set state = 'sending' where run = ? and number = ?", run, number)   # written down before it leaves
            tried[run] = time.time()
            acting[:] = [tried[run], f"order {number} of run {run}"]
            filled = 0
            try:
                answer = act(message)
                filled = answer.units if isinstance(answer, Filled) else units
                if math.isclose(filled, units):   # parts that are added up: 0.1 + 0.2 is a little more than 0.3 here
                    filled = units
                if not 0 <= filled <= units:
                    raise ValueError(f"act() says that {filled:.12g} units of an order of {units:.12g} were filled")
                state = "done"
                if an_exit and filled < units:
                    tell(f"{units - filled:.12g} UNITS OF YOUR POSITION ARE STILL OPEN: only {filled:.12g} of the {units:.12g} units of order {number} of run {run}, an exit, were filled")
            except Refused as error:
                no = "THE BROKER SAYS NO TO AN EXIT, YOUR POSITION MAY STILL BE OPEN" if an_exit else "the broker says no to an entry; its exits are left out as well, so don't deal it by hand"
                tell(f"{no}: order {number} of run {run}: {error}")
                state = "refused"
            except NotSent as error:
                tell(f"order {number} of run {run} has not left, I try again every second, the later ones wait: {error}. {by_hand}", (run, number, "not sent"))
                state = "waiting"
            except Exception as error:
                tell(f"order {number} of run {run}: act() has failed{f', this exit goes again every {SECONDS_BETWEEN} seconds' if again else ''}: {error!r}{'. ' + by_hand if again else ''}", (run, number, "failed"))
                state = "sending"
            acting.clear()
            if state in ("waiting", "sending"):
                ask("update orders set state = ? where run = ? and number = ?", state, run, number)
                break   # the next look is a second away
            settle(run, number, state, order, filled)


def watch():
    while True:
        time.sleep(5)
        now = tuple(acting)   # a copy: act_in_turn() clears it meanwhile
        if now and time.time() - now[0] > 60:
            tell(f"act() has been busy with {now[1]} for a minute and more: nothing behind it goes out. If it doesn't come back, end this program and start it again: then it asks you about this order", now[1])


class Receiver(BaseHTTPRequestHandler):
    timeout = 10   # a line that opens and says nothing is closed

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if word and not hmac.compare_digest((self.headers.get("X-PineForge-Signature") or "").encode(), b"sha256=" + hmac.new(word, body, hashlib.sha256).hexdigest().encode()):
            tell("a message without the right signature: I leave it. Does the run have the same word?")
            return self.answer(401)
        message, body = json.loads(body), body.decode()
        run, number, _ = message["deployment"], message["sequence"], (message["order"]["leg"], message["order"]["reduce_only"])
        with one_at_a_time:
            last = ask("select coalesce(max(number), 0) from orders where run = ? and state in ('done', 'refused')", run)[0][0]
            kept = ask("select body, came from orders where run = ? and number = ?", run, number)
            another = ask("select 1 from orders where run = ? and state = 'another'", run)
            if kept and kept[0][0] and kept[0][0] != body and not another:   # a new ledger: these orders belong to another run than those that are done
                another = ask("insert or replace into orders values (?, -1, '', 'another', ?)", run, time.time()) or True   # --after may have made a "done" of an older one
            new = not ask("select 1 from orders where run = ?", run)
            if not another and not kept and number > last:   # what isn't above the last one done has been acted on: the run may send it again
                ask("insert into orders values (?, ?, ?, 'waiting', ?)", run, number, body, time.time())   # kept before the 200 goes out
        if another:
            news.set()
            return self.answer(409)
        if number <= last and not (kept and kept[0][0]):
            tell(f"run {run}: orders from before your --after come once more, I leave them out. HAVE YOU BEGUN THE RUN ANEW, WITH A NEW LEDGER AND THE SAME ADDRESS? Then its first orders are left out as well: {ANEW}")
        elif kept:   # word for word the one that is here already: a try again, or a run begun anew inside the same bar, which has the old one's name
            print(f"order {number} of run {run} has come once more, word for word: it goes out only once", flush=True)
            if number == 1 and time.time() - kept[0][1] > 60:   # a try again comes within seconds
                tell(f"ORDER 1 OF RUN {run} HAS COME ONCE MORE, {(time.time() - kept[0][1]) / 60:.0f} minutes behind the first time, and I leave it out. HAVE YOU BEGUN THE RUN ANEW, WITH A NEW LEDGER AND THE SAME ADDRESS? Then it has the old one's name, and your account lacks this order: {ANEW}")
        self.answer(200)
        news.set()
        if new:
            print(f"the first order of a run that is new here; its DEPLOYMENT is {run}", flush=True)

    def answer(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *words):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads, request_queue_size = True, 128


def typed(what, run, number, filled=None):
    """what a person types while the program runs: both read the same orders.db"""
    try:
        at_work.execute("begin exclusive")   # until this word is written down
    except sqlite3.OperationalError:
        sys.exit("act() is still busy with an order: wait until it has come back, or end the program first, then type this again")
    if what == "--after":
        known = ask("select 1 from orders where run = ? limit 1", run)
        if number >= 999999 and not known:
            sys.exit(f"NOTHING OF RUN {run} WAITS HERE, AND NOTHING IS TAKEN BACK: none of its orders has ever come into the orders.db in {os.getcwd()}. Is this the receiver's own folder, and is the name whole, with all its 64 signs? "
                     f"Runs that are known here: {', '.join(name for (name,) in ask('select distinct run from orders')) or 'none'}")
        if ask("select 1 from orders where run = ? and state = 'another'", run) and number < 999999:
            sys.exit(f"run {run} has begun anew under its old name, so its numbers stand here twice and none of them helps: {ANEW}. Then type: {typed_as(run, 999999)}")
        last = ask("select max(came) from orders where run = ? and body != ''", run)[0][0]
        with one_at_a_time:
            ask("begin immediate")   # an order that comes meanwhile waits for the whole of it
            if number >= 999999:   # nothing of this name any more: with its bodies gone none of its orders is "another one"
                ask("delete from orders where run = ? and state = 'another'", run)
                ask("update orders set body = '' where run = ?", run)
            ask("insert or ignore into orders values (?, ?, '', 'done', 0)", run, number)
            ask("update orders set state = 'done' where run = ? and number <= ?", run, number)
            ask("commit")
        if not known:   # right in front of a run that goes on; else the wrong folder or the wrong name
            print(f"No order of run {run} has come here yet. That is right if you put this program in front of a run that goes on; if not, look at the folder and at the name: else nothing is held back")
        print(f"run {run}: its orders up to {number} count as done, in the orders.db in {os.getcwd()}")
        if number >= 999999 and last:
            ago = time.time() - last
            print(f"Nothing of this name goes out any more, and there is no way back. Its last order came {f'{ago:.0f} seconds' if ago < 120 else f'{ago / 60:.0f} minutes'} ago. IS THIS THE RUN THAT GOES ON NOW? Then {ANEW}")
        return
    row = ask("select body from orders where run = ? and number = ? and state = 'sending'", run, number)
    if not row:
        sys.exit(f"order {number} of run {run} isn't one of which nobody knows, by the orders.db in {os.getcwd()}")
    if what == "--again":
        ask("update orders set state = 'waiting' where run = ? and number = ?", run, number)
        return print(f"order {number} of run {run} goes out once more, as soon as this program runs")
    order = json.loads(row[0][0])["order"]
    units = there(run, order)
    if what == "--done" and (filled or 0) > units:
        sys.exit(f"order {number} of run {run} was one of {units:.12g} units")
    units = units if filled is None else filled
    settle(run, number, "done" if what == "--done" else "refused", order, 0 if what == "--leave" else units)
    print(f"order {number} of run {run} " + ("is left out for good" if what == "--leave" else f"counts as filled, with {units:.12g} units") + ": the next one goes out")


def main(words):
    if len(words) == 3 and words[0] in ("--after", "--done", "--again", "--leave") and words[2].isdigit():
        return typed(words[0], words[1], int(words[2]))
    if len(words) == 4 and words[0] == "--done" and words[2].isdigit() and words[3].replace(".", "", 1).isdigit():
        return typed(words[0], words[1], int(words[2]), float(words[3]))
    where = [w for w in words if w != "--unsigned"]
    address, _, port = (where[0] if where else "127.0.0.1:8787").rpartition(":")
    if len(where) > 1 or not port.isdigit():
        sys.exit(__doc__)
    if not word and "--unsigned" not in words:
        sys.exit("MY_WEBHOOK_SECRET is empty: give the word that your run signs with, or --unsigned")
    alone = sqlite3.connect("orders.lock", isolation_level=None, timeout=0)   # two of these over one orders.db would send orders twice. The lock goes when the program ends, however it ends
    try:
        alone.execute("begin exclusive")
    except sqlite3.OperationalError:
        sys.exit(f"another receiver runs in {os.getcwd()}: let your runs all send to that one, or start this one in a folder of its own")
    server = Server((address or "127.0.0.1", int(port)), Receiver)
    waits = ask("select count(*) from orders where state in ('waiting', 'sending')")[0][0]
    print(f"I listen on {address or '127.0.0.1'}:{port}, the orders are kept in {os.path.join(os.getcwd(), 'orders.db')}, {waits} of them wait", flush=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=watch, daemon=True).start()
    while True:   # behind each message, and once a second
        try:
            at_work.execute("begin exclusive")
            try:
                act_in_turn()
            finally:
                at_work.rollback()
        except sqlite3.Error as error:   # ask() has told it already, or somebody keeps act.lock: the next look is a second away
            tell(f"nothing goes out at the moment, I try again every second: {error}", "orders.db")
        news.wait(1)
        news.clear()


if __name__ == "__main__":
    main(sys.argv[1:])
