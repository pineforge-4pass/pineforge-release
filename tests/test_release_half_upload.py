#!/usr/bin/env python3
"""An upload that breaks off leaves a file on the release page that nobody sees.

GitHub names it neither in the release nor in the list of releases, only in the list of the release's own files. RECORDED
holds GitHub's answers about such a draft, and the page here is held against them. The jobs that decide about a release
are started as their workflows start them, on that page; the real store runs, none of the other tests' stand-ins for it.

What a broken file means depends on its name:
  release-rejected.json             somebody has begun to stop the release: it counts as rejected
  delivery-<consumer>.json, delivery-redelivered-<consumer>-<n>.json
                                    the consumer has been sent to: it waits for a person, the others go on
  release-manifest.json, release-aliases-before.json, release-ready.json, release-status-*,
  delivery-attempt-*, delivery-failed-*
                                    the finishing job lays it, before the act or where it sees the act by itself: anew
  consumer-*                        the next receipts run lays it anew
  any other name                    nobody here can say what is missing: the release stops, by itself
"""
from __future__ import annotations

import copy
import io
import itertools
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.client import IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
import release_artifacts as artifacts  # noqa: E402
import release_contract as contract  # noqa: E402
import release_main_proof as proof  # noqa: E402
import release_pipeline as pipeline  # noqa: E402
import release_rollback as rollback  # noqa: E402
from test_release_binding import FinalizeClient, MemoryRegistry, candidate, fixture_manifest  # noqa: E402

# GitHub's answers of 27 December 2026 about a draft that was made for this: one file is whole, the upload of the other
# was cut off half way. All three belong to one moment; the names are made up.
WHOLE = {"id": 948938906, "name": "whole.json", "state": "uploaded", "size": 18,
         "digest": "sha256:c911d1fd4ef461e0df8f898170840dd5ad88c9cb1602408f6ef56f5b31b1f61c"}
HALF = {"id": 948938971, "name": "half.json", "state": "starter", "size": 400000000, "digest": None}
RECORDED = {"the release": [WHOLE], "the list of releases": [WHOLE], "the list of its files": [HALF, WHOLE]}
# A second upload under the broken name was taken, five times out of five (201). The whole file has a number of its own
# then, and the old number answers 404. A deletion by the old number answered 204. Others were refused (422).

MANIFEST, MARK = "release-manifest.json", "release-rejected.json"
BEFORE, READY = "release-aliases-before.json", "release-ready.json"
FILES = f"repos/{contract.HUB}/releases"


def settings(*consumers):
    return {
        "RELEASE_READY_CONSUMERS": ",".join(consumers), "RELEASE_COMPUTE_FIRST_PAIR": "", "GITHUB_RUN_ATTEMPT": "1",
        "RELEASE_READY_EXCLUDE": ",".join(role for role in contract.ROLES if role not in consumers),
        "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false",
        "GH_TOKEN": "", "HUB_TOKEN": "", "TARGET_REPOSITORY": "made-up", "GITHUB_ACTOR": "somebody",
    }


class Page(FinalizeClient):
    """The hub's release pages. `breaks` holds the names whose next upload breaks off. `refuses`: GitHub doesn't let a
    whole file take a broken one's place. `cut`: what the list of a release's own files answers instead."""

    def __init__(self, *manifests):
        super().__init__(*manifests)
        self.rows, self.content, self.deleted, self.sent, self.asked = [], {}, [], [], []
        self.breaks, self.refuses, self.cut, self.at_second_look = set(), False, None, None
        self.numbers = itertools.count(101)
        for manifest in manifests:
            tag = "v" + manifest["release_version"]
            self.rows.append({"id": len(self.rows) + 1, "tag_name": tag, "draft": True, "prerelease": False,
                              "created_at": "2026-10-16T00:00:00Z", "assets": []})
            self.lay(tag, contract.CANDIDATE, contract.canonical(candidate(manifest)))

    def row(self, tag):
        return next(row for row in self.rows if row["tag_name"] == tag)

    def states(self, tag):
        return {asset["name"]: asset["state"] for asset in self.row(tag)["assets"]}

    def number(self, tag, name):
        return next(asset["id"] for asset in self.row(tag)["assets"] if asset["name"] == name)

    def lay(self, tag, name, raw=None, state="starter"):
        """A whole file; without bytes, what a broken upload leaves behind."""
        asset = {"id": next(self.numbers), "name": name, "state": state if raw is None else "uploaded",
                 "size": 400000000 if raw is None else len(raw),
                 "digest": None if raw is None else "sha256:" + contract.sha256(raw)}
        self.row(tag)["assets"].append(asset)
        self.content[asset["id"]] = raw
        return asset["id"]

    @staticmethod
    def shown(row):
        return {**copy.deepcopy(row), "assets": [dict(a) for a in row["assets"] if a["state"] == "uploaded"]}

    def pages(self, route):
        self.asked.append(route)
        if route == FILES:
            return [self.shown(row) for row in self.rows]
        assert route.startswith(FILES + "/") and route.endswith("/assets"), route
        if self.cut:
            raise self.cut
        row = next(row for row in self.rows if row["id"] == int(route.split("/")[-2]))
        return copy.deepcopy(row["assets"][::-1])

    def api(self, route, *, method="GET", data=None):
        self.asked.append(route)
        if route == "repos/pineforge-4pass/made-up/dispatches":
            self.sent.append(data["event_type"])
            return None
        if route.startswith(f"repos/{contract.HUB}/actions/runs/"):
            return {"id": int(route.rpartition("/")[2]), "path": ".github/workflows/release-redeliver.yml",
                    "head_branch": "main", "status": "completed", "conclusion": "success"}
        if route.startswith(FILES + "/tags/"):
            return self.shown(self.row(route.rpartition("/")[2]))
        if not route.startswith(FILES + "/"):
            return super().api(route)
        number = int(route.rpartition("/")[2])
        if not route.startswith(FILES + "/assets/"):
            row = next(row for row in self.rows if row["id"] == number)
            row.update(data or {})
            return self.shown(row)
        row, asset = self.find(number)
        if method == "DELETE":
            row["assets"].remove(asset)
            self.deleted.append((row["tag_name"], asset["name"], number, asset["state"]))
            return None
        if self.at_second_look:
            self.at_second_look(asset)
        return dict(asset)

    def find(self, number):
        for row in self.rows:
            for asset in row["assets"]:
                if asset["id"] == number:
                    return row, asset
        raise artifacts.ArtifactNotFound("artifact request failed (HTTP 404)")

    def request(self, url, *, method="GET", data=None, **_):
        self.asked.append(url)
        parts = urlsplit(url)
        if method == "GET":
            _, asset = self.find(int(parts.path.rpartition("/")[2]))
            if asset["state"] != "uploaded":
                raise artifacts.ArtifactNotFound("artifact request failed (HTTP 404)")
            return self.content[asset["id"]]
        assert method == "POST" and parts.netloc == "uploads.github.com", url
        row = next(row for row in self.rows if row["id"] == int(parts.path.split("/")[-2]))
        name = parse_qs(parts.query)["name"][0]
        there = next((asset for asset in row["assets"] if asset["name"] == name), None)
        if there and (self.refuses or there["state"] == "uploaded"):
            raise artifacts.RequestError("artifact request failed (HTTP 422)")
        if there:
            row["assets"].remove(there)
        if name in self.breaks:
            self.breaks.remove(name)
            self.lay(row["tag_name"], name)
            raise artifacts._TransientRequestError("artifact request failed (HTTP 502)", "HTTP 502")
        self.lay(row["tag_name"], name, data)
        return b"{}"

    def download(self, url, _):
        tag, name = url.split("/")[-2:]
        return self.content[self.number(tag, name)]


class HalfUploadTests(unittest.TestCase):
    def setUp(self):
        npm = patch.object(pipeline, "npm", side_effect=lambda client, pin, inventory: {
            **pin, "npm_version": pin["version"],
            "npm_integrity": fixture_manifest()["versions"]["codegen"]["npm_integrity"]})
        npm.start()
        self.addCleanup(npm.stop)
        self.fresh()

    def fresh(self, *consumers, refuses=False):
        """1.6.0 is finished. 1.8.0 has its candidate and is to be finished next."""
        self.consumers = consumers or ("application",)
        self.older, self.newer = fixture_manifest("1.6.0"), fixture_manifest("1.8.0")
        self.newer["image"]["digest"] = "sha256:" + "a" * 64
        self.page, self.registry, self.run_id = Page(self.older, self.newer), MemoryRegistry(), 700
        self.good, self.new = self.older["image"]["digest"], self.newer["image"]["digest"]
        self.assertEqual(self.finish("v1.6.0"), (True, ""))
        self.assertEqual(self.registry.tags["latest"], self.good)
        self.page.refuses = refuses

    def finish(self, tag=""):
        """The finishing job: whether it was green, and what it said."""
        self.run_id += 1
        said = io.StringIO()
        checker = SimpleNamespace(client=self.page, require_tag=lambda *_: None, require_commit=lambda *_: None)
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(said), redirect_stderr(said), \
                patch.dict(os.environ, {**settings(*self.consumers), "GITHUB_RUN_ID": str(self.run_id)}), \
                patch.object(pipeline, "Registry", return_value=self.registry), \
                patch.object(pipeline, "report_issue") as incident:
            output = Path(folder) / "deliveries.json"
            try:
                proof.finalize(checker, tag, str(output))
                green = True
            except contract.Invalid:
                green = False
            self.planned = [(entry["consumer"], entry["attempt"]) for entry in contract.decode(output.read_bytes())]
        self.incidents = {call.args[1]: call.args[2] + "\n" + call.args[3] for call in incident.call_args_list}
        return green, said.getvalue()

    def take_back(self, tag="v1.8.0"):
        """The job that takes a release back: whether it was green, and its lines."""
        self.run_id += 1
        said = io.StringIO()
        with patch.dict(os.environ, {"GITHUB_RUN_ID": str(self.run_id)}), \
                patch.object(rollback, "Client", return_value=self.page), \
                patch.object(rollback, "Registry", return_value=self.registry), \
                patch.object(rollback, "report_issue"), redirect_stdout(said), redirect_stderr(said), \
                patch.object(sys, "argv", ["release_rollback.py", "--tag", tag]):
            code = rollback.main()
        return code == 0, said.getvalue().splitlines()

    def command(self, *words):
        """A command of release_pipeline.py on 1.8.0: whether it was green, and what it said."""
        self.run_id += 1
        said = io.StringIO()
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(said), redirect_stderr(said), \
                patch.dict(os.environ, {**settings(*self.consumers), "GITHUB_RUN_ID": str(self.run_id)}), \
                patch.object(pipeline, "Client", return_value=self.page), \
                patch.object(pipeline, "redelivery_dispatch",
                             side_effect=lambda _, target, data: self.page.sent.append(data["event_type"]) or 204):
            if words[0] != "redeliver-check":
                words += ("--output", str(Path(folder) / "out.json"))
            with patch.object(sys, "argv", ["release_pipeline.py", *words, "--tag", "v1.8.0"]):
                code = pipeline.main()
        return code == 0, said.getvalue()

    def send(self, consumer="application", attempt="1"):
        return self.command("dispatch", "--consumer", consumer, "--attempt", attempt)

    def break_off(self, name, job):
        """The job runs into a broken upload of this file and is red. The number of what it left behind."""
        self.page.breaks.add(name)
        self.assertFalse(job()[0])
        self.assertEqual(self.page.states("v1.8.0")[name], "starter")
        return self.page.number("v1.8.0", name)

    # The page itself

    def test_the_page_answers_as_github_did(self):
        self.page.lay("v1.6.0", "whole.json", b'{"made_up": true}\n')
        self.page.lay("v1.6.0", "half.json")
        number = self.page.row("v1.6.0")["id"]
        answers = {"the release": lambda: self.page.api(f"{FILES}/{number}")["assets"],
                   "the list of releases": lambda: next(row for row in self.page.pages(FILES) if row["id"] == number)["assets"],
                   "the list of its files": lambda: self.page.pages(f"{FILES}/{number}/assets")}
        for place, answer in answers.items():
            with self.subTest(place=place):
                self.assertEqual([{**asset, "id": 0} for asset in answer() if asset["name"] in ("whole.json", "half.json")],
                                 [{**asset, "id": 0} for asset in RECORDED[place]])
        store, half = pipeline.Store(self.page), self.page.number("v1.6.0", "half.json")
        with redirect_stderr(io.StringIO()) as said:
            self.assertEqual({name: asset["id"] for name, asset in store.broken(self.page.row("v1.6.0")).items()},
                             {"half.json": half})
            store.broken(self.page.row("v1.6.0"))
        self.assertEqual(said.getvalue().count(f"v1.6.0: the upload of half.json (file {half}) broke off"), 1)

    # What the finishing job lays itself

    def test_the_finishing_job_lays_its_own_files_anew(self):
        for refuses in (False, True):
            for name in (MANIFEST, BEFORE, READY, "delivery-attempt-application-1.json"):
                with self.subTest(name=name, refuses=refuses):
                    self.fresh(refuses=refuses)
                    number = self.break_off(name, self.finish)
                    green, said = self.finish()
                    self.assertTrue(green)
                    self.assertEqual(set(self.page.states("v1.8.0").values()), {"uploaded"})
                    self.assertEqual(self.page.deleted, [("v1.8.0", name, number, "starter")])
                    self.assertIn(f"v1.8.0: deleted what the broken upload of {name} (file {number}) had left", said)
                    self.assertEqual(self.registry.tags["latest"], self.new)
                    self.assertFalse(self.page.row("v1.8.0")["draft"])
                    self.assertEqual(self.planned, [("application", 1)])
                    manifest = self.page.content[self.page.number("v1.8.0", MANIFEST)]
                    self.assertEqual(contract.payload(manifest)["image"]["digest"], self.new)
                    before = self.page.content[self.page.number("v1.8.0", BEFORE)]
                    self.assertEqual(contract.decode(before), {"latest": self.good, "1.8": None})

    def test_a_status_file_that_nobody_lays_again_stops_no_later_run(self):
        self.break_off("release-status-702-1.json", self.finish)
        self.assertTrue(self.finish()[0])
        self.assertEqual(self.page.states("v1.8.0")["release-status-703-1.json"], "uploaded")
        self.assertEqual((self.page.states("v1.8.0")["release-status-702-1.json"], self.page.deleted), ("starter", []))

    def test_a_consumer_is_given_up_after_three_attempts_and_not_sent_a_fourth(self):
        """The note of that breaks off, and the next run lays it from the three attempts that stand there."""
        with patch.object(pipeline, "age_minutes", return_value=61):
            for attempt in (1, 2, 3):
                self.assertTrue(self.finish()[0])
                self.assertEqual(self.planned, [("application", attempt)])
            self.break_off("delivery-failed-application.json", self.finish)
            self.assertEqual(self.planned, [])
            self.assertTrue(self.finish()[0])
        self.assertEqual((self.planned, self.page.states("v1.8.0")["delivery-failed-application.json"]), ([], "uploaded"))

    def test_an_attempt_whose_release_broke_off_counts_as_used(self):
        """The clean-up behind a red run says that an attempt was never sent. Half of that is read to the safe side."""
        self.finish()
        self.page.lay("v1.8.0", f"delivery-attempt-released-application-1-{self.run_id}-1.json")
        with patch.object(pipeline, "age_minutes", return_value=61):
            self.assertTrue(self.finish()[0])
        self.assertEqual((self.planned, self.page.deleted), ([("application", 2)], []))

    # Half a mark is a stop

    def test_half_a_mark_stops_the_release_in_every_job_and_stays_where_it_is(self):
        self.finish()
        self.assertEqual((self.registry.tags["latest"], self.planned), (self.new, [("application", 1)]))
        number = self.break_off(MARK, self.take_back)
        green, said = self.finish()
        self.assertTrue(green)
        self.assertIn(f"v1.8.0: the upload of {MARK} (file {number}) broke off", said)
        self.assertIn("v1.8.0: somebody has begun to stop this release, so it counts as rejected", said)
        self.assertEqual((self.planned, self.registry.tags["latest"]), ([], self.good))
        checker = SimpleNamespace(client=self.page, require_tag=lambda *_: None, require_commit=lambda *_: None)
        with redirect_stderr(io.StringIO()), self.assertRaises(proof.ProofError):
            proof.require_delivery(checker, "v1.8.0")
        self.assertFalse(self.send()[0])
        self.assertFalse(self.command("redeliver", "--consumer", "application")[0])
        self.assertEqual((self.page.sent, self.page.states("v1.8.0")[MARK], self.page.deleted), ([], "starter", []))

    def test_the_taking_back_lays_a_broken_mark_anew(self):
        for refuses in (False, True):
            with self.subTest(refuses=refuses):
                self.fresh(refuses=refuses)
                self.finish()
                number = self.break_off(MARK, self.take_back)
                self.assertEqual(self.registry.tags["latest"], self.new)
                green, said = self.take_back()
                self.assertTrue(green)
                self.assertEqual(said[-1], "::notice::taken back: `latest` stands on 1.6.0 again; "
                                           "`1.8` had no image before it and still points to the rejected one")
                mark = contract.decode(self.page.content[self.page.number("v1.8.0", MARK)])
                manifest = contract.payload(self.page.content[self.page.number("v1.8.0", MANIFEST)])
                self.assertEqual((mark["event_id"], mark["reason"]), (manifest["event_id"], "rollback"))
                self.assertEqual((self.registry.tags["latest"], self.page.deleted),
                                 (self.good, [("v1.8.0", MARK, number, "starter")]))

    def test_a_release_that_broke_off_on_its_way_can_be_taken_back_and_stays_back(self):
        """The finishing job lays the broken file anew by itself, so only the mark still stops such a release."""
        for name in (MANIFEST, BEFORE):
            with self.subTest(name=name):
                self.fresh()
                self.break_off(name, self.finish)
                green, said = self.take_back()
                self.assertTrue(green)
                self.assertEqual(said[-1], "::notice::taken back: it had moved no name")
                self.assertEqual(self.page.states("v1.8.0")[MARK], "uploaded")
                self.assertEqual("event_id" in contract.decode(self.page.content[self.page.number("v1.8.0", MARK)]),
                                 name == BEFORE)
                self.assertTrue(self.finish()[0])
                self.assertTrue(self.page.row("v1.8.0")["draft"])
                self.assertEqual((self.registry.tags["latest"], self.page.deleted), (self.good, []))

    def test_no_other_broken_file_keeps_a_release_from_being_taken_back(self):
        for tag, name in (("v1.8.0", READY), ("v1.8.0", "delivery-application.json"), ("v1.8.0", "sources.tar"),
                          ("v1.6.0", "release-status-1-1.json")):
            with self.subTest(name=name):
                self.fresh()
                self.finish()
                self.page.row(tag)["assets"] = [a for a in self.page.row(tag)["assets"] if a["name"] != name]
                self.page.lay(tag, name)
                self.assertTrue(self.take_back()[0])
                self.assertEqual((self.registry.tags["latest"], self.page.deleted), (self.good, []))

    # Half a note that a consumer has been sent to

    def test_half_a_delivery_note_makes_its_consumer_wait_and_no_other(self):
        for name in ("delivery-application.json", "delivery-redelivered-application-1.json"):
            with self.subTest(name=name):
                self.fresh("application", "web")
                self.assertTrue(self.finish()[0])
                self.assertEqual(sorted(self.planned), [("application", 1), ("web", 1)])
                number = self.page.lay("v1.8.0", name)
                with patch.object(pipeline, "age_minutes", return_value=61):
                    for attempt in (2, 3):
                        green, said = self.finish()
                        self.assertTrue(green)  # the sending job runs only behind a green one
                        self.assertEqual(self.planned, [("web", attempt)])
                        self.assertIn("v1.8.0: nothing is sent to application again: the note of a delivery to it "
                                      f"broke off (file {number})", said)
                        if attempt == 2:
                            self.assertRegex(self.incidents["v1.8.0"], rf"- application: failed .*\(file {number}\)")
                            self.assertRegex(self.incidents["v1.8.0"], r"- web: pending\n")
                self.assertEqual((self.page.states("v1.8.0")[name], self.page.deleted), ("starter", []))

    def test_a_note_that_is_still_on_its_way_is_no_alarm(self):
        """An upload that runs looks like one that broke off, and the note is laid right behind the sending."""
        self.finish()
        self.page.lay("v1.8.0", "delivery-application.json")
        green, said = self.finish()
        self.assertEqual((green, self.planned, self.incidents), (True, [], {}))
        self.assertNotIn("nothing is sent to application again", said)

    def test_a_sending_job_that_starts_late_sends_nothing_behind_half_a_note(self):
        self.finish()
        number = self.page.lay("v1.8.0", "delivery-application.json")
        green, said = self.send()
        self.assertFalse(green)
        self.assertIn(f"v1.8.0: nothing is sent to application again: the note of a delivery to it broke off (file {number})",
                      said)
        self.assertEqual(self.page.sent, [])
        self.assertTrue(self.send("web")[0])
        self.assertEqual(self.page.sent, ["pineforge-release"])

    def test_a_person_sends_again_and_the_release_is_complete(self):
        self.finish()
        self.page.lay("v1.8.0", "delivery-application.json")
        with patch.object(pipeline, "age_minutes", return_value=61):
            self.assertTrue(self.finish()[0])
        self.assertIn("application: failed", self.incidents["v1.8.0"])
        self.assertEqual(self.command("redeliver", "--consumer", "application")[0], True)
        self.assertEqual(self.page.sent, ["pineforge-release"])
        self.assertTrue(self.finish()[0])
        self.assertEqual(self.planned, [])
        self.assertIn("Release 1.8.0: complete\n", self.incidents["v1.8.0"])

    def test_half_a_receipt_stops_only_the_sending_by_hand(self):
        self.finish()
        number = self.page.lay("v1.8.0", "consumer-application-1-1.json")
        self.assertTrue(self.finish()[0])
        self.assertEqual(self.planned, [])
        green, said = self.command("redeliver-check", "--consumer", "application")
        self.assertFalse(green)
        self.assertIn(f"v1.8.0: a receipt of application broke off (file {number})", said)

    # A name that nobody knows, and an answer that isn't whole

    def test_an_unknown_broken_file_stops_its_release_and_no_other(self):
        """Also one whose name begins as a delivery's notes do: somebody may add such a note later."""
        for name in ("sources.tar", "delivery-confirmed-application.json", "delivery-somebody-new.json"):
            with self.subTest(name=name):
                self.fresh()
                number = self.page.lay("v1.8.0", name)
                green, said = self.finish()
                self.assertFalse(green)
                self.assertIn(f"::error::v1.8.0: nothing is done with this release until the upload of {name} "
                              f"(file {number}) is whole or deleted", said)
                self.assertIn("readiness failed", self.incidents["v1.8.0"])
                self.assertEqual((self.planned, self.registry.tags["latest"]), ([], self.good))
                self.assertTrue(self.page.row("v1.8.0")["draft"])
                self.assertTrue(self.finish("v1.6.0")[0])
                self.page.row("v1.8.0")["assets"].pop()
                self.assertTrue(self.finish()[0])
                self.assertEqual(self.registry.tags["latest"], self.new)

    def test_without_the_whole_list_nothing_is_done(self):
        """A server error behind the client's own tries, a page that is cut, one that isn't JSON, a 404."""
        for cut in (artifacts._TransientRequestError("artifact request failed (HTTP 502)", "HTTP 502"),
                    IncompleteRead(b"[{"), contract.Invalid("invalid JSON"),
                    artifacts.ArtifactNotFound("artifact request failed (HTTP 404)")):
            with self.subTest(cut=type(cut).__name__):
                self.fresh()
                self.page.cut, before = cut, copy.deepcopy(self.page.rows)
                green, said = self.finish()
                self.assertFalse(green)
                self.assertIn("::error::v1.8.0: GitHub didn't give the whole list of its files", said)
                green, said = self.take_back()
                self.assertFalse(green)
                self.assertEqual(said[-1], "::error::rollback broke off before its first step: nothing was changed")
                self.assertEqual((self.page.rows, self.registry.tags["latest"]), (before, self.good))
                self.page.cut = None
                self.finish()
                self.page.cut = cut
                for words in (("dispatch", "--consumer", "application", "--attempt", "1"),
                              ("redeliver", "--consumer", "application")):
                    self.assertFalse(self.command(*words)[0])
                self.assertEqual(self.page.sent, [])

    # What stays as it was

    def test_nothing_that_is_whole_and_nothing_of_another_release_is_deleted(self):
        store, row, name = pipeline.Store(self.page), self.page.row("v1.8.0"), "delivery-attempt-application-9.json"
        for tag in ("v1.6.0", "v1.8.0"):
            self.page.lay(tag, name)
        with redirect_stderr(io.StringIO()):
            store.broken(row)
            store.put(row, name, b"{}\n")
        self.assertEqual([entry[:2] for entry in self.page.deleted], [("v1.8.0", name)])
        self.assertEqual(self.page.states("v1.6.0")[name], "starter")

        def finished_by_now(asset):
            asset["state"], self.page.content[asset["id"]] = "uploaded", b"whole\n"
            asset["digest"] = "sha256:" + contract.sha256(b"whole\n")

        self.page.deleted.clear()
        self.page.lay("v1.8.0", READY)
        self.page.at_second_look = finished_by_now
        for raw, refusal in ((b"other\n", True), (b"whole\n", False)):
            store = pipeline.Store(self.page)
            with redirect_stderr(io.StringIO()):
                store.broken(row)
            if refusal:
                with self.assertRaisesRegex(contract.Invalid, "already exists with different bytes"):
                    store.put(row, READY, raw)
            else:
                store.put(row, READY, raw)
        self.assertEqual((self.page.states("v1.8.0")[READY], self.page.deleted), ("uploaded", []))

    def test_publishing_and_receipts_lay_a_whole_file_in_the_place_of_a_broken_one(self):
        """They decide nothing by what is missing, so they don't ask, and they delete nothing."""
        for refuses in (False, True):
            for name in (contract.CANDIDATE, "consumer-application-1-1.json"):
                with self.subTest(name=name, refuses=refuses):
                    self.fresh(refuses=refuses)
                    self.page.row("v1.8.0")["assets"].clear()
                    self.page.lay("v1.8.0", name)
                    store, row = pipeline.Store(self.page), self.page.row("v1.8.0")
                    self.assertFalse(pipeline.candidate_exists(store, "v1.8.0"))
                    if refuses:
                        with self.assertRaisesRegex(contract.Invalid, "HTTP 422"):
                            store.put(row, name, b"{}\n")
                    else:
                        store.put(row, name, b"{}\n")
                    self.assertEqual((self.page.states("v1.8.0")[name], self.page.deleted),
                                     ("starter" if refuses else "uploaded", []))

    def test_one_more_request_for_each_release_that_a_job_handles(self):
        self.finish()
        self.page.asked.clear()
        self.assertTrue(self.finish()[0])
        lists = [route for route in self.page.asked if route.endswith("/assets")]
        self.assertEqual(sorted(lists), [f"{FILES}/1/assets", f"{FILES}/2/assets"])
        for job in (self.take_back, self.send, lambda: self.command("redeliver-check", "--consumer", "application")):
            self.page.asked.clear()
            job()
            self.assertEqual([route for route in self.page.asked if route.endswith("/assets")], [f"{FILES}/2/assets"])


if __name__ == "__main__":
    unittest.main()
