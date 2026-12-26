#!/usr/bin/env python3
"""An upload that breaks off leaves an empty name on the release page, in the state "starter".

GitHub can't serve that name and refuses another upload of it until it is deleted. Both jobs that have to pass it, the
one that finishes a release and the one that takes it back, are started here as their workflows start them, on a page
that answers as GitHub does. The real store runs; none of the other tests' stand-ins for it does.

What half a file says depends on when it is laid. Before the act: nothing was done yet, and the next run lays it anew.
  release-manifest.json, release-aliases-before.json   no name has moved
  delivery-attempt-<consumer>-<n>.json                 the finishing job was red, so nothing was sent
Behind the act, and the finishing job sees by itself that it has happened:
  release-ready.json                each run goes over the whole release again and moves nothing twice
  delivery-failed-<consumer>.json   the three attempts stand there, so there is no fourth
  delivery-attempt-released-*, delivery-failed-release-*   without it the attempt counts as used, never as unsent
  release-status-*                  the report is written once more
Its name alone is enough: release-rejected.json.
Behind the act of another job, where nobody here can see what has happened: it stays an error, as does each new name.
  release-candidate.json, delivery-<consumer>.json, delivery-redelivered-*, consumer-*, facts-consumer-*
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

MANIFEST, MARK = "release-manifest.json", "release-rejected.json"
BEFORE, READY = "release-aliases-before.json", "release-ready.json"
SETTINGS = {
    "RELEASE_READY_CONSUMERS": "application", "RELEASE_COMPUTE_FIRST_PAIR": "", "GITHUB_RUN_ATTEMPT": "1",
    "RELEASE_READY_EXCLUDE": ",".join(role for role in contract.ROLES if role != "application"),
    "FACTS_WEB_DISPATCH_ENABLED": "false", "FACTS_LICENSE_DISPATCH_ENABLED": "false",
}


class Page(FinalizeClient):
    """The hub's release pages. `breaks` holds the names whose next upload breaks off."""

    def __init__(self, *manifests):
        super().__init__(*manifests)
        self.rows, self.content, self.deleted, self.breaks = [], {}, [], set()
        self.numbers, self.at_second_look = itertools.count(101), None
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
        """A whole file; without bytes, the name that a broken upload leaves behind."""
        asset = {"id": next(self.numbers), "name": name, "state": state if raw is None else "uploaded"}
        self.row(tag)["assets"].append(asset)
        self.content[asset["id"]] = raw
        return asset

    def pages(self, route):
        assert route == f"repos/{contract.HUB}/releases", route
        return copy.deepcopy(self.rows)

    def api(self, route, *, method="GET", data=None):
        prefix = f"repos/{contract.HUB}/releases/"
        if not route.startswith(prefix):
            return super().api(route)
        number = int(route.rpartition("/")[2])
        if not route.startswith(prefix + "assets/"):
            row = next(row for row in self.rows if row["id"] == number)
            row.update(data or {})
            return copy.deepcopy(row)
        row, asset = self.find(number)
        if method == "DELETE":
            row["assets"].remove(asset)
            self.deleted.append((row["tag_name"], asset["name"], number, asset["state"]))
            return None
        if self.at_second_look:
            self.at_second_look(asset)
        return copy.deepcopy(asset)

    def find(self, number):
        for row in self.rows:
            for asset in row["assets"]:
                if asset["id"] == number:
                    return row, asset
        raise artifacts.ArtifactNotFound("artifact request failed (HTTP 404)")

    def request(self, url, *, method="GET", data=None, **_):
        parts = urlsplit(url)
        if method == "GET":
            _, asset = self.find(int(parts.path.rpartition("/")[2]))
            if asset["state"] != "uploaded":
                raise artifacts.ArtifactNotFound("artifact request failed (HTTP 404)")
            return self.content[asset["id"]]
        assert method == "POST" and parts.netloc == "uploads.github.com", url
        tag = next(row["tag_name"] for row in self.rows if row["id"] == int(parts.path.split("/")[-2]))
        name = parse_qs(parts.query)["name"][0]
        if name in self.states(tag):
            raise artifacts.RequestError("artifact request failed (HTTP 422)")
        if name in self.breaks:
            self.breaks.remove(name)
            self.lay(tag, name)
            raise artifacts._TransientRequestError("artifact request failed (HTTP 502)", "HTTP 502")
        self.lay(tag, name, data)
        return b"{}"


class HalfUploadTests(unittest.TestCase):
    def setUp(self):
        npm = patch.object(pipeline, "npm", side_effect=lambda client, pin, inventory: {
            **pin, "npm_version": pin["version"],
            "npm_integrity": fixture_manifest()["versions"]["codegen"]["npm_integrity"]})
        npm.start()
        self.addCleanup(npm.stop)
        self.fresh()

    def fresh(self):
        """1.6.0 is finished. 1.8.0 has its candidate and is to be finished next."""
        self.older, self.newer = fixture_manifest("1.6.0"), fixture_manifest("1.8.0")
        self.newer["image"]["digest"] = "sha256:" + "a" * 64
        self.page, self.registry, self.run_id = Page(self.older, self.newer), MemoryRegistry(), 700
        self.good, self.new = self.older["image"]["digest"], self.newer["image"]["digest"]
        self.assertEqual(self.finish("v1.6.0"), (True, ""))
        self.assertEqual(self.registry.tags["latest"], self.good)

    def finish(self, tag=""):
        """The finishing job: whether it was green, and what it said."""
        self.run_id += 1
        said = io.StringIO()
        checker = SimpleNamespace(client=self.page, require_tag=lambda *_: None, require_commit=lambda *_: None)
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(said), redirect_stderr(said), \
                patch.dict(os.environ, {**SETTINGS, "GITHUB_RUN_ID": str(self.run_id)}), \
                patch.object(pipeline, "Registry", return_value=self.registry), \
                patch.object(pipeline, "report_issue"):
            output = Path(folder) / "deliveries.json"
            try:
                proof.finalize(checker, tag, str(output))
                green = True
            except contract.Invalid:
                green = False
            self.sent = contract.decode(output.read_bytes())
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

    def break_off(self, name, job):
        """The job runs into a broken upload of this file and is red. The number of what it left behind."""
        self.page.breaks.add(name)
        self.assertFalse(job()[0])
        self.assertEqual(self.page.states("v1.8.0")[name], "starter")
        return self.page.number("v1.8.0", name)

    def test_the_finishing_job_lays_the_file_anew_at_its_next_run(self):
        for name in (MANIFEST, BEFORE, READY, "delivery-attempt-application-1.json"):
            with self.subTest(name=name):
                self.fresh()
                number = self.break_off(name, self.finish)
                green, said = self.finish()
                self.assertTrue(green)
                self.assertEqual(set(self.page.states("v1.8.0").values()), {"uploaded"})
                self.assertEqual(self.page.deleted, [("v1.8.0", name, number, "starter")])
                self.assertIn(f"v1.8.0: deleted what the broken upload of {name} (asset {number}) had left", said)
                self.assertEqual(self.registry.tags["latest"], self.new)
                self.assertFalse(self.page.row("v1.8.0")["draft"])
                manifest = self.page.content[self.page.number("v1.8.0", MANIFEST)]
                self.assertEqual(contract.payload(manifest)["image"]["digest"], self.new)
                before = self.page.content[self.page.number("v1.8.0", BEFORE)]
                self.assertEqual(contract.decode(before), {"latest": self.good, "1.8": None})

    def test_a_status_file_that_nobody_lays_again_stops_no_later_run(self):
        number = self.break_off("release-status-702-1.json", self.finish)
        green, said = self.finish()
        self.assertTrue(green)
        self.assertIn("release-status-703-1.json", self.page.states("v1.8.0"))
        self.assertEqual((self.page.states("v1.8.0")["release-status-702-1.json"], self.page.deleted), ("starter", []))
        self.assertNotIn(str(number), said)  # it is in no list that this job reads

    def test_half_of_what_another_job_lays_stays_an_error_and_sends_nothing_again(self):
        """Half a note says that the consumer has accepted. Read as missing, three attempts later it would have failed."""
        for name in ("delivery-application.json", "delivery-redelivered-application-9.json",
                     "consumer-application-1-1.json", "a-name-that-nobody-has-thought-of.json"):
            with self.subTest(name=name):
                self.fresh()
                self.assertTrue(self.finish()[0])
                self.assertEqual(self.sent, [{"consumer": "application", "tag": "v1.8.0", "attempt": 1}])
                self.page.lay("v1.8.0", name)
                before = self.page.states("v1.8.0")
                if name.startswith("a-name"):  # no job reads it, so nobody stops; it isn't passed either
                    store = pipeline.Store(self.page)
                    store.mends = True
                    with self.assertRaisesRegex(contract.Invalid, "invalid hub asset metadata"):
                        store.read(self.page.row("v1.8.0"), name)
                    continue
                with patch.object(pipeline, "age_minutes", return_value=61):
                    for _ in range(3):
                        self.assertFalse(self.finish()[0])
                        self.assertEqual(self.sent, [])
                self.assertEqual((self.page.states("v1.8.0"), self.page.deleted), (before, []))

    def test_a_consumer_is_given_up_after_three_attempts_and_not_sent_a_fourth(self):
        """The note of that breaks off, and the next run lays it from the three attempts that stand there."""
        with patch.object(pipeline, "age_minutes", return_value=61):
            for attempt in (1, 2, 3):
                self.assertTrue(self.finish()[0])
                self.assertEqual([entry["attempt"] for entry in self.sent], [attempt])
            number = self.break_off("delivery-failed-application.json", self.finish)
            self.assertEqual(self.sent, [])
            self.assertTrue(self.finish()[0])
        self.assertEqual((self.sent, self.page.states("v1.8.0")["delivery-failed-application.json"]), ([], "uploaded"))
        self.assertEqual(self.page.deleted, [("v1.8.0", "delivery-failed-application.json", number, "starter")])

    def test_an_attempt_whose_release_broke_off_counts_as_used(self):
        """The clean-up behind a red run says that an attempt was never sent. Half of that is read to the safe side."""
        self.finish()
        self.page.lay("v1.8.0", f"delivery-attempt-released-application-1-{self.run_id}-1.json")
        with patch.object(pipeline, "age_minutes", return_value=61):
            self.assertTrue(self.finish()[0])
        self.assertEqual(self.sent, [{"consumer": "application", "tag": "v1.8.0", "attempt": 2}])
        self.assertEqual(self.page.deleted, [])

    def test_a_broken_mark_stops_its_own_release_and_no_other(self):
        self.finish()
        self.assertEqual(self.registry.tags["latest"], self.new)
        number = self.break_off(MARK, self.take_back)
        self.assertEqual(self.registry.tags["latest"], self.new)
        green, said = self.finish()
        self.assertTrue(green)
        self.assertIn(f"v1.8.0: the upload of {MARK} (asset {number}) broke off, it holds nothing; "
                      "the release counts as rejected all the same", said)
        self.assertEqual((self.registry.tags["latest"], self.page.deleted), (self.good, []))

    def test_the_taking_back_lays_a_broken_mark_anew(self):
        self.finish()
        number = self.break_off(MARK, self.take_back)
        green, said = self.take_back()
        self.assertTrue(green)
        self.assertEqual(said[-1], "::notice::taken back: `latest` stands on 1.6.0 again; "
                                   "`1.8` had no image before it and still points to the rejected one")
        self.assertIn(f"::warning::v1.8.0: deleted what the broken upload of {MARK} (asset {number}) had left; "
                      "the whole file takes its place", said)
        mark = contract.decode(self.page.content[self.page.number("v1.8.0", MARK)])
        manifest = contract.payload(self.page.content[self.page.number("v1.8.0", MANIFEST)])
        self.assertEqual((mark["event_id"], mark["reason"]), (manifest["event_id"], "rollback"))
        self.assertEqual((self.registry.tags["latest"], self.page.deleted),
                         (self.good, [("v1.8.0", MARK, number, "starter")]))

    def test_a_release_that_broke_off_on_its_way_can_be_taken_back_and_stays_back(self):
        """The finishing job passes the half file by itself now, so only the mark still stops such a release."""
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

    def test_any_other_broken_file_does_not_touch_the_taking_back(self):
        for tag, name in (("v1.8.0", READY), ("v1.6.0", "release-status-1-1.json")):
            with self.subTest(name=name):
                self.fresh()
                if tag == "v1.8.0":
                    self.break_off(name, self.finish)
                else:
                    self.finish()
                    self.page.lay(tag, name)
                self.assertTrue(self.take_back()[0])
                self.assertEqual((self.registry.tags["latest"], self.page.deleted), (self.good, []))

    def test_nothing_that_is_whole_and_nothing_of_another_release_is_deleted(self):
        store, row = pipeline.Store(self.page), self.page.row("v1.8.0")
        store.mends = True
        for tag in ("v1.6.0", "v1.8.0"):
            self.page.lay(tag, "delivery-attempt-application-9.json")
        with redirect_stderr(io.StringIO()):
            store.put(row, "delivery-attempt-application-9.json", b"{}\n")
        self.assertEqual([entry[:2] for entry in self.page.deleted], [("v1.8.0", "delivery-attempt-application-9.json")])
        self.assertEqual(self.page.states("v1.6.0")["delivery-attempt-application-9.json"], "starter")

        def finished_by_now(asset):
            asset["state"], self.page.content[asset["id"]] = "uploaded", b"whole\n"

        self.page.deleted.clear()
        self.page.lay("v1.8.0", READY)
        self.page.at_second_look = finished_by_now
        with self.assertRaisesRegex(contract.Invalid, "already exists with different bytes"):
            store.put(row, READY, b"other\n")
        store.put(row, READY, b"whole\n")
        self.assertEqual((self.page.states("v1.8.0")[READY], self.page.deleted), ("uploaded", []))

    def test_a_half_candidate_and_a_state_that_github_does_not_release_stay_an_error(self):
        """The candidate is publish.yml's to lay. Only of "starter" GitHub says that it can be deleted."""
        for name, state in ((contract.CANDIDATE, "starter"), (MANIFEST, "open")):
            with self.subTest(name=name):
                self.fresh()
                row = self.page.row("v1.8.0")
                row["assets"] = [asset for asset in row["assets"] if asset["name"] != name]
                self.page.lay("v1.8.0", name, state=state)
                green, said = self.finish()
                self.assertFalse(green)
                self.assertNotIn("counts as not there", said)
                self.assertEqual((self.page.states("v1.8.0")[name], self.page.deleted), (state, []))
                self.assertEqual(self.registry.tags["latest"], self.good)

    def test_every_other_job_stops_at_a_half_file_as_before(self):
        self.page.lay("v1.8.0", READY)
        store, row = pipeline.Store(self.page), self.page.row("v1.8.0")
        for job in (lambda: store.read(row, READY), lambda: store.put(row, READY, b"{}\n")):
            with self.assertRaisesRegex(contract.Invalid, "invalid hub asset metadata"):
                job()
        self.assertIn(READY, [asset["name"] for asset in store.get("v1.8.0")["assets"]])
        self.assertEqual(self.page.deleted, [])


if __name__ == "__main__":
    unittest.main()
