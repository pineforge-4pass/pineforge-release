#!/usr/bin/env python3
"""Reject a ready release and restore only its recorded moving aliases. Delete no file that holds anything.

Green: every name that had an image before this release is off the rejected image again. Red: one of
them is not, or the program broke off before it came to the names. Its last line says which it was.
"""
import argparse
import os
import sys

from release_artifacts import Client
from release_contract import ASSET, Invalid, Pending, canonical, decode, payload, require
from release_pair import parse
from release_pipeline import BEFORE, REJECTED as MARK, Registry, Store, now, report_issue, run_link

UNREADABLE = "unreadable"  # in a digest's place, when the registry gave no answer
FAILURES = (Invalid, Pending, ValueError, KeyError, OSError)


class Unchanged(Invalid):
    """It broke off before its first writing."""


def recorded(store, tag):
    """The release, its event, and the image behind each moving name before it. Reads only.

    Where the upload of the manifest or of those names broke off, the finishing job had moved no moving name yet, so
    there is none to restore. The release still gets its mark, or that job would finish it at its next run.
    """
    row = store.get(tag)
    raw = store.read(row, ASSET)
    if raw is None and store.half(row, ASSET):
        return row, None, {}
    require(raw is not None, "rollback requires a finalized manifest")
    event = payload(raw)
    before = store.read(row, BEFORE)
    if before is None and store.half(row, BEFORE):
        return row, event, {}
    require(before is not None, "rollback has no prior alias evidence")
    before = decode(before)
    require(set(before) <= {"latest", ".".join(event["release_version"].split(".")[:2])}, "unexpected rollback alias")
    return row, event, before


def version_of(store, digest):
    """The release that has this image, for the sentence alone: not knowing it never stops a rollback."""
    try:
        rows = [row for row in store.releases() if any(asset["name"] == ASSET for asset in row["assets"])]
        for row in sorted(rows, key=lambda row: parse(row["tag_name"]), reverse=True):
            if decode(store.read(row, ASSET))["image"]["digest"] == digest:
                return row["tag_name"].removeprefix("v")
    except (*FAILURES, TypeError):
        pass
    return "the image before (" + digest[:19] + ")"


def restore(registry, alias, good, rejected):
    """Where the name stands in the end. It is moved only while it still stands on the rejected image."""
    stands = registry.digest(alias)
    if good is not None and stands == rejected:
        registry.point(alias, good)  # it reads the name back itself
        return good
    return stands


def rollback(client, store, registry, tag):
    """What has happened, in one sentence, and the names that should be back and are not."""
    try:
        row, event, before = recorded(store, tag)
    except FAILURES as error:
        raise Unchanged("the release, its manifest or its names cannot be read") from error
    if not store.read(row, MARK):  # there is none, or its upload broke off
        mark = {"timestamp": now(), "reason": "rollback", "run_id": int(os.environ["GITHUB_RUN_ID"])}
        store.put(row, MARK, canonical({**mark, "event_id": event["event_id"]} if event else mark))
    rejected = event["image"]["digest"] if event else None
    back, missing, elsewhere, new = [], [], [], {}
    for alias, good in before.items():
        try:
            stands = restore(registry, alias, good, rejected)
        except FAILURES:
            stands = UNREADABLE  # the other name is still tried
        if stands not in (None, UNREADABLE, rejected):
            (back if stands == good else elsewhere).append(alias)  # superseded: never move a newer alias
        elif good is None:
            new[alias] = stands  # deletion is forbidden, so a new name stays
        else:
            missing.append(alias)
    seen = {rejected: " and still points to the rejected one", None: " and doesn't exist",
            UNREADABLE: "; where it stands now couldn't be read"}
    words = [f"`{alias}` is NOT back and may still point to the rejected image" for alias in missing]
    words += [f"`{alias}` stands on {version_of(store, before[alias])} again" for alias in back]
    words += [f"`{alias}` already points to another image and was left alone" for alias in elsewhere]
    words += [f"`{alias}` had no image before it{seen[stands]}" for alias, stands in new.items()]
    sentence = ("NOT taken back: " if missing else "taken back: ") + "; ".join(words or ["it had moved no name"])
    pulls = "".join(f" Whoever pulls `{alias}` gets the rejected image until the next release of that series."
                    for alias, stands in new.items() if stands == rejected)
    try:
        report_issue(client, row["tag_name"], f"Release {row['tag_name'].removeprefix('v')}: rejected / rollback",
                     "Fan-out stopped. " + sentence + "." + pulls
                     + " Fixed releases, manifests, candidates, source assets and tags were preserved.\n\n" + run_link())
    except FAILURES:
        print("::warning::the incident could not be written; the names stand as the last line says")
    return sentence, missing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    client = Client()
    store = Store(client)
    store.mends = True
    try:
        sentence, missing = rollback(client, store, Registry(), args.tag)
    except Unchanged:
        print("::error::rollback broke off before its first step: nothing was changed", file=sys.stderr)
        return 1
    except FAILURES:
        print(f"::error::rollback broke off at its mark, {MARK}: no name was moved; start it again", file=sys.stderr)
        return 1
    if missing:
        print(f"::error::{sentence}. Start it again: a name that is back is left alone", file=sys.stderr)
        return 1
    print("::notice::" + sentence)
    return 0


if __name__ == "__main__":
    sys.exit(main())
