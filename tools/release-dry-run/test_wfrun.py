#!/usr/bin/env python3
"""Focused expression, dummy-environment and fail-closed runner regressions."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import dry_run
import wfrun
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import release_pair as rp  # noqa: E402

# The job that notifies the consumers: one leg for each delivery the finalizer plans.
FINALIZER = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "release-finalize.yml"


class ExpressionTest(unittest.TestCase):
    def evaluate(self, expression, context=None):
        return wfrun.Expr(expression, context or {}).parse()

    def test_dynamic_consumer_secret_and_missing_values(self):
        expression = "matrix.consumer == 'offline' && 'pineforge-backtest-mcp' || secrets[matrix.repository_secret]"
        for consumer, secret, target in (
                ("offline", None, "pineforge-backtest-mcp"),
                ("hosted", "RELEASE_HOSTED_MCP_REPOSITORY", "release-fixture-hosted"),
                ("application", "RELEASE_APPLICATION_REPOSITORY", "release-fixture-application")):
            with self.subTest(consumer=consumer):
                context = {"matrix": {"consumer": consumer}, "secrets": dict(wfrun.DUMMY_REPOSITORY_SECRETS)}
                if secret:
                    context["matrix"]["repository_secret"] = secret
                self.assertEqual(self.evaluate(expression, context), target)
        self.assertEqual(self.evaluate(expression, {"matrix": {"consumer": "hosted"}, "secrets": {}}), "")
        self.assertEqual(self.evaluate("steps.missing.outputs.value"), "")
        self.assertEqual(self.evaluate("secrets['missing']", {"secrets": {}}), "")
        self.assertTrue(self.evaluate("steps.missing.outputs.value == ''"))
        self.assertTrue(self.evaluate("steps.missing.outputs.value == false"))
        self.assertEqual(wfrun.interpolate("value=${{ steps.missing.outputs.value }}", {}), "value=")

    def test_short_circuit_preserves_values_and_does_not_evaluate_json(self):
        self.assertIs(self.evaluate("false && fromJSON('invalid')"), False)
        self.assertIs(self.evaluate("true || fromJSON('invalid')"), True)
        self.assertEqual(self.evaluate("'offline' || (false && fromJSON('invalid'))"), "offline")
        self.assertEqual(self.evaluate("true && 'chosen' || 'fallback'"), "chosen")
        self.assertEqual(self.evaluate("true && '' || 'fallback'"), "fallback")
        self.assertEqual(self.evaluate("false || fromJSON('42')"), 42)
        with self.assertRaises(ValueError):
            self.evaluate("true && fromJSON('invalid')")

    def test_offline_role_does_not_lookup_a_secret(self):
        class UnreadableSecrets(dict):
            def get(self, key, default=None):
                raise AssertionError("offline role evaluated a secret")
        context = {"matrix": {"consumer": "offline"}, "secrets": UnreadableSecrets()}
        self.assertEqual(self.evaluate("matrix.consumer == 'offline' && 'pineforge-backtest-mcp' || "
                                       "secrets[matrix.repository_secret]", context), "pineforge-backtest-mcp")

    def test_unsupported_and_malformed_syntax_is_not_hidden(self):
        for expression in ("true || unknown()", "false && unknown()", "true ? 'a' : 'b'",
                           "secrets[", "contains('a' 'b')", "true || (false", "false && fromJSON('x',)"):
            with self.subTest(expression=expression), self.assertRaises(SyntaxError):
                self.evaluate(expression)


class EnvironmentTest(unittest.TestCase):
    # The two steps of the finalizer's notify-consumers job that a dry run executes: the check of the
    # job's target repository, and the App token scoped to it. The job's other steps read the hub's
    # releases and send the dispatch from Python over HTTP, which the shims do not model.
    GUARD = "Require one configured consumer repository"
    MINT = "Mint App token (scoped to one target)"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="wfrun-regression-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.state.mkdir()

    # Target configuration the consumer job must refuse (the missing one leaves the secret out).
    BAD_TARGETS = (("missing", None), ("empty", ""), ("owner/path", "fixture/target"),
                   ("multiline", "fixture\ntarget"))

    def delivery_workflow(self):
        """The finalizer's notify-consumers job with only the GUARD and MINT steps, written to a file.

        The job's condition, environment and both steps are the real ones, copied unchanged."""
        path = self.root / "delivery.yml"
        if not path.exists():
            spec = wfrun.yaml.load(FINALIZER.read_text(encoding="utf-8"), Loader=wfrun.yaml.BaseLoader)
            job = spec["jobs"]["notify-consumers"]
            job["steps"] = [step for step in job["steps"] if step.get("name") in (self.GUARD, self.MINT)]
            self.assertEqual([step["name"] for step in job["steps"]], [self.GUARD, self.MINT])
            path.write_text(wfrun.yaml.safe_dump({"jobs": {"notify-consumers": job}}, width=10 ** 6),
                            encoding="utf-8")
        return path

    def notify(self, consumer, **kwargs):
        """The leg of the notify-consumers job for CONSUMER, after a finalizer that planned its delivery."""
        matrix = {"consumer": consumer, "tag": "v1.0.0", "attempt": 1}
        result = wfrun.run_job(self.delivery_workflow(), "notify-consumers", event={},
                               repo="pineforge-4pass/pineforge-release", workdir=self.root, state=self.state,
                               event_name="schedule", ref="refs/heads/main", matrix=matrix,
                               needs={"finalize": {"result": "success",
                                                   "outputs": {"deliveries": json.dumps([matrix])}}},
                               echo=None, **kwargs)
        self.assertFalse(result.skipped, result.text())   # a skipped leg is "ok" and proves nothing
        return result

    @staticmethod
    def application_targets(value):
        """Dummy repository configuration whose application target is VALUE (None: not configured)."""
        return {} if value is None else {"RELEASE_APPLICATION_REPOSITORY": value}

    def actions(self):
        logfile = self.state / "actions.jsonl"
        return [json.loads(line) for line in logfile.read_text().splitlines()] if logfile.exists() else []

    def test_environment_never_supplies_repository_names_or_credentials(self):
        marker = "caller-value-must-not-enter"
        poison = {key: marker for key in (*wfrun.DUMMY_REPOSITORY_SECRETS, "GH_TOKEN", "GITHUB_TOKEN",
                                         "PINEFORGE_APP_ID", "PINEFORGE_APP_PRIVATE_KEY",
                                         "GOOGLE_APPLICATION_CREDENTIALS", "AWS_SECRET_ACCESS_KEY")}
        with patch.dict(os.environ, poison):
            self.assertFalse(set(poison) & set(wfrun.clean_env()))
            for consumer in ("hosted", "application"):
                result = self.notify(consumer)
                self.assertTrue(result.ok, result.text())
                self.assertNotIn(marker, result.text())
        # The token is scoped to the one target the job's environment names; the dispatch itself is
        # sent by scripts/release_pipeline.py with that token, so the mint is the call recorded here.
        mints = [entry for entry in self.actions() if entry.get("tool") == "actions/create-github-app-token"]
        self.assertEqual([entry["repositories"] for entry in mints],
                         ["release-fixture-hosted", "release-fixture-application"])
        self.assertTrue(all(entry["owner"] == "pineforge-4pass"
                            and entry["github_api_url"] == "https://api.github.com" for entry in mints))

    def test_missing_configuration_is_not_filled_from_environment(self):
        with patch.dict(os.environ, wfrun.DUMMY_REPOSITORY_SECRETS):
            result = self.notify("hosted", repository_secrets={})
        self.assertFalse(result.ok)
        self.assertEqual(result.failed_step, self.GUARD)
        self.assertFalse(self.actions())
        self.assertTrue(self.notify("offline", repository_secrets={}).ok)

    def test_application_with_a_bad_target_still_fails_before_the_token(self):
        for label, value in self.BAD_TARGETS:
            with self.subTest(target=label):
                result = self.notify("application", repository_secrets=self.application_targets(value))
                self.assertFalse(result.ok)
                self.assertEqual(result.failed_step, self.GUARD)
        self.assertFalse(self.actions())

    def test_dispatch_condition_is_evaluated_by_the_runner(self):
        """The legs run only after a finalizer that succeeded and planned at least one delivery."""
        spec = wfrun.yaml.load(FINALIZER.read_text(encoding="utf-8"), Loader=wfrun.yaml.BaseLoader)
        condition = spec["jobs"]["notify-consumers"]["if"]
        plan = json.dumps([{"consumer": "offline", "tag": "v1.0.0", "attempt": 1}])
        for result, deliveries, expected in (("success", plan, True), ("success", "[]", False),
                                             ("failure", plan, False), ("skipped", plan, False),
                                             ("cancelled", plan, False)):
            with self.subTest(finalize=result, deliveries=deliveries):
                context = {"needs": {"finalize": {"result": result, "outputs": {"deliveries": deliveries}}}}
                self.assertIs(wfrun.evaluate_if(condition, context), expected)
        self.assertIs(wfrun.evaluate_if(condition, {"needs": {}}), False)

    def test_credential_overrides_are_refused(self):
        with self.assertRaises(ValueError):
            self.notify("offline", repository_secrets={"GITHUB_TOKEN": "not-a-dummy"})

    def test_unknown_action_fails_instead_of_noop(self):
        workflow = self.root / "unsupported.yml"
        workflow.write_text("jobs:\n  check:\n    steps:\n      - uses: unknown/action@v1\n")
        result = wfrun.run_job(workflow, "check", event={}, repo="fixture/hub", workdir=self.root,
                               state=self.state, echo=None)
        self.assertFalse(result.ok)
        self.assertIn("unsupported action unknown/action@v1", result.text())

    def test_unknown_hostname_endpoint_and_api_forms_fail_closed(self):
        env = {**wfrun.clean_env(), "HARNESS_STATE": str(self.state)}
        shim = wfrun.SHIMS / "gh"
        endpoint = "repos/fixture/consumer/dispatches"
        for arguments in (("api", "--hostname", "example.invalid", endpoint),
                          ("api", "--hostname", "github.com", "repos/fixture/consumer/unknown"),
                          ("api", "--hostname", "github.com", endpoint, "--unknown"),
                          ("api", "--hostname", "github.com", endpoint, "-X", "DELETE")):
            with self.subTest(arguments=arguments):
                result = subprocess.run([str(shim), *arguments], env=env, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("unsupported", result.stderr)
        self.assertFalse(any(entry.get("action") == "dispatch" for entry in self.actions()))

    def test_api_fields_preserve_json_types_and_nested_objects(self):
        env = {**wfrun.clean_env(), "HARNESS_STATE": str(self.state)}
        for typed, raw in (("-F", "-f"), ("--field", "--raw-field")):
            with self.subTest(typed=typed):
                result = subprocess.run([str(wfrun.SHIMS / "gh"), "api", "--hostname", "github.com",
                                         "repos/fixture/consumer/dispatches",
                                         raw, "event_type=pineforge-release",
                                         typed, "client_payload[prerelease]=true",
                                         typed, "client_payload[run_id]=4242",
                                         typed, "client_payload[optional]=null",
                                         typed, "client_payload[nested][stable]=false",
                                         typed, "client_payload[offset]=-7",
                                         raw, "client_payload[raw_bool]=true",
                                         raw, "client_payload[raw_number]=4242",
                                         raw, "client_payload[raw_null]=null"],
                                        env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                call = self.actions()[-1]
                self.assertEqual(call.get("body"), {
                    "event_type": "pineforge-release", "client_payload": {
                        "prerelease": True, "run_id": 4242, "optional": None,
                        "nested": {"stable": False}, "offset": -7,
                        "raw_bool": "true", "raw_number": "4242", "raw_null": "null"}})

    def test_unmodeled_or_conflicting_fields_fail_without_dispatch(self):
        env = {**wfrun.clean_env(), "HARNESS_STATE": str(self.state)}
        for fields in (("-F", "missing-value"), ("-F",),
                       ("-F", "payload[]=value"), ("-F", "payload[broken=value"),
                       ("-F", "payload=@input.json"), ("-F", "payload={repo}"),
                       ("-f", "payload=value", "-F", "payload[nested]=true"),
                       ("-f", "payload[nested]=raw", "-F", "payload[nested]=true")):
            with self.subTest(fields=fields):
                result = subprocess.run([str(wfrun.SHIMS / "gh"), "api", "--hostname", "github.com",
                                         "repos/fixture/consumer/dispatches", *fields],
                                        env=env, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("unsupported", result.stderr)
        self.assertFalse(any(entry.get("action") == "dispatch" for entry in self.actions()))

    def test_long_equals_fields_and_gh_integer_conversion_boundaries(self):
        env = {**wfrun.clean_env(), "HARNESS_STATE": str(self.state)}
        result = subprocess.run([str(wfrun.SHIMS / "gh"), "api", "--hostname=github.com",
                                 "repos/fixture/consumer/dispatches",
                                 "--raw-field=event_type=pineforge-release",
                                 "--field=client_payload[leading_zero]=00042",
                                 "--field=client_payload[positive]=+7",
                                 "--field=client_payload[overflow]=9223372036854775808",
                                 "--field=client_payload[decimal]=1.5",
                                 "--raw-field=client_payload[empty]="],
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.actions()[-1]["body"], {
            "event_type": "pineforge-release", "client_payload": {
                "leading_zero": 42, "positive": 7, "overflow": "9223372036854775808",
                "decimal": "1.5", "empty": ""}})


class FanoutContractTest(unittest.TestCase):
    """What the finalizer's notify-consumers job promises for the whole fan-out."""

    def test_failure_policy_requires_explicit_false_before_any_consumer(self):
        """One consumer's failure must not cancel the others: GitHub's default is true, so false is explicit."""
        spec = wfrun.yaml.load(FINALIZER.read_text(encoding="utf-8"), Loader=wfrun.yaml.BaseLoader)
        self.assertEqual(spec["jobs"]["notify-consumers"]["strategy"].get("fail-fast"), "false")


class SyntheticEditTest(unittest.TestCase):
    """The harness edits copies of a workflow only where it finds exactly one target.

    The sample has the shape the replay's mutants edit: a step that decides and two steps that run
    only behind its guard. The helpers match text, so the sample needs no real workflow."""

    GUARD = "        if: steps.decide.outputs.go == 'true'\n"
    CONJUNCTION = '[ "$FIRST" = x ] && [ "$SECOND" = true ]'
    MUTANT = '[ "$FIRST" = x ] && [ "$SECOND" = never ]'
    TEXT = ("jobs:\n"
            "  fanout:\n"
            "    steps:\n"
            "      - name: Decide\n"
            "        id: decide\n"
            "        run: |\n"
            "          if " + CONJUNCTION + "; then echo go=false; else echo go=true; fi\n"
            "      - name: Send\n"
            + GUARD +
            "        run: echo send\n"
            "      - name: Report\n"
            + GUARD +
            "        run: echo report\n")

    def test_the_dispatch_guard_is_rewritten_in_place_not_duplicated(self):
        edited = dry_run.replace_in_step(self.TEXT, "Send", self.GUARD, "        if: false\n", "a skipped send")
        step = edited[edited.index("- name: Send"):edited.index("- name: Report")]
        self.assertEqual(step.count("\n        if:"), 1)
        self.assertEqual(step.count("\n        if: false\n"), 1)
        self.assertEqual(edited.count(self.GUARD), self.TEXT.count(self.GUARD) - 1)

    def test_the_decision_mutant_changes_only_its_conjunction(self):
        edited = dry_run.replace_in_step(self.TEXT, "Decide", self.CONJUNCTION, self.MUTANT, "a decision mutant")
        self.assertEqual(edited.count(self.MUTANT), 1)
        self.assertEqual(edited.count(self.CONJUNCTION), 0)
        self.assertEqual(edited.count(self.GUARD), self.TEXT.count(self.GUARD))

    def test_a_missing_or_repeated_target_is_a_harness_error(self):
        for label, text, step, old in (("a missing step", self.TEXT, "No such step", self.GUARD),
                                       ("a repeated step", self.TEXT + self.TEXT, "Send", self.GUARD),
                                       ("a missing guard", self.TEXT, "Send", "        if: no such guard\n"),
                                       ("a repeated target", self.TEXT, "Send", "\n")):
            with self.subTest(label), self.assertRaisesRegex(RuntimeError, "cannot inject"):
                dry_run.replace_in_step(text, step, old, "x", "a test edit")
        with self.assertRaisesRegex(RuntimeError, "cannot inject"):
            dry_run.replace_once(self.TEXT, "no such text", "x", "a test edit")
        with self.assertRaisesRegex(RuntimeError, "cannot inject"):
            dry_run.replace_once(self.TEXT + self.TEXT, "  fanout:\n", "x", "a test edit")


class HermeticReplayTest(unittest.TestCase):
    def test_step_writable_directories_stay_under_state_and_do_not_cache_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()
            workflow = root / "workflow.yml"
            workflow.write_text("jobs:\n  check:\n    steps:\n      - run: echo checked\n", encoding="utf-8")
            captured = []
            original = wfrun.Job.base_env
            def inspect_env(job):
                env = original(job)
                captured.append((env, job.ctx["runner"]["temp"]))
                return env
            with patch.object(wfrun.Job, "base_env", inspect_env):
                result = wfrun.run_job(workflow, "check", event={}, repo="fixture/repo",
                                       workdir=root, state=state, echo=None)
            self.assertTrue(result.ok, result.text())
            self.assertTrue(captured)
            for env, runner_temp in captured:
                for name in ("RUNNER_TEMP", "TMPDIR", "XDG_CACHE_HOME"):
                    self.assertTrue(Path(env[name]).is_relative_to(state), name)
                self.assertTrue(Path(runner_temp).is_relative_to(state))
                self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")

    def test_metadata_action_must_be_prepared_and_never_auto_cloned(self):
        with patch.object(dry_run.subprocess, "run") as run:
            with self.assertRaisesRegex(SystemExit, "--metadata-action"):
                dry_run.metadata_action(None, Path(__file__).resolve().parents[2])
            run.assert_not_called()

    def test_checked_target_and_arguments_use_the_real_expression_evaluator(self):
        # Release versions are stable or X.Y.Z-rc.N; the last candidate below the hpo cutoff is 1.6.0-rc.0.
        for version, target in (("1.5.9", ""), ("1.6.0-rc.0", ""),
                                (rp.HPO_PAIRING_FROM, "hpo"), ("1.6.1-rc.1", "hpo")):
            with self.subTest(version=version):
                outputs = rp.check(version, version, version, hpo=version)
                context = {"steps": {"pair": {"outputs": outputs}}}
                self.assertEqual(wfrun.interpolate("${{ steps.pair.outputs.target }}", context), target)
                self.assertEqual(wfrun.interpolate("${{ steps.pair.outputs.hpo_version_arg }}", context),
                                 f"HPO_VERSION={rp.hpo_version(version)}" if target else "")

    def test_hpo_release_fixtures_use_pep440_tags_assets_and_prerelease_flags(self):
        cases = (("1.6.0-rc.1", "1.6.0rc1", True), ("1.6.0-rc.12", "1.6.0rc12", True),
                 ("1.6.0", "1.6.0", False))
        with tempfile.TemporaryDirectory() as tmp:
            opts = SimpleNamespace(out=Path(tmp), checkout=Path(__file__).resolve().parents[2],
                                   metadata_action=None, verbose=False, describe="hpo spelling fixture")
            world = dry_run.World("hpo-spelling", opts, [])
            self.addCleanup(world.transcript.close)
            for semver, pep440, prerelease in cases:
                with self.subTest(semver=semver):
                    world.hpo_published(semver, digest="sha256:" + "a" * 64)
                    self.assertEqual(world.load("releases-pineforge-hpo.json")[0],
                                     {"tag_name": f"v{pep440}", "draft": False, "prerelease": prerelease})
                    metadata = world.load(f"release-pineforge-hpo-v{pep440}.json")
                    self.assertEqual(metadata["assets"][0]["name"], f"pineforge_hpo-{pep440}-py3-none-any.whl")
                    url = f"{dry_run.HPO_DL}/v{pep440}/pineforge_hpo-{pep440}-py3-none-any.whl"
                    self.assertEqual(world.load("http.json")[url]["status"], 200)

    def test_hpo_shim_routes_accept_only_pep440_artifact_spellings(self):
        cases = (("1.6.0rc1", True), ("1.6.0rc12", True), ("1.6.0", True),
                 ("1.6.1a1", True), ("1.6.1b2", True), ("1.6.0-rc.1", False),
                 ("1.6.0rc01", False), ("1.6.0.post1", False))
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            env = {"PATH": os.environ.get("PATH", os.defpath), "HARNESS_STATE": str(state),
                   "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(state)}
            for version, modeled in cases:
                with self.subTest(version=version):
                    url = f"{dry_run.HPO_DL}/v{version}/pineforge_hpo-{version}-py3-none-any.whl"
                    result = subprocess.run([str(wfrun.SHIMS / "curl"), "-sSIL", "-o", "/dev/null",
                                             "-w", "%{http_code}", url], env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, modeled, result.stderr)
                    self.assertEqual(result.stdout, "404" if modeled else "000")
                    metadata = {"tag_name": f"v{version}", "assets": []}
                    (state / f"release-pineforge-hpo-v{version}.json").write_text(json.dumps(metadata))
                    result = subprocess.run([str(wfrun.SHIMS / "gh"), "api",
                                             f"repos/pineforge-4pass/pineforge-hpo/releases/tags/v{version}"],
                                            env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, modeled, result.stderr)
                    if modeled:
                        self.assertEqual(json.loads(result.stdout), metadata)

    def test_local_release_fixtures_have_real_version_trees_and_tag_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            opts = SimpleNamespace(out=Path(tmp), checkout=Path(__file__).resolve().parents[2],
                                   metadata_action=None, verbose=False, describe="local release fixture")
            world = dry_run.World("local-fixture", opts, [])
            self.addCleanup(world.transcript.close)
            before = world.show("main", "README.md")
            world.record_tag("1.5.9")
            self.assertEqual(world.show("main", "VERSION"), "1.5.9")
            self.assertEqual(world.pins("v1.5.9", include_hpo=True), ("1.5.9", "1.5.9", None))
            self.assertEqual(world.show("main", "README.md"), before)
            version = rp.HPO_PAIRING_FROM
            world.record_tag(version, version, tagged=False)
            self.assertEqual(world.show("main", "VERSION"), version)
            self.assertNotIn(f"v{version}", world.tags())
            self.assertEqual(world.subject("main"),
                             f"chore(release): v{version} — engine {version} + codegen {version} + hpo {version}")
            world.record_tag(version, version)
            self.assertEqual(world.pins(f"v{version}", include_hpo=True), (version,) * 3)


if __name__ == "__main__":
    unittest.main()
