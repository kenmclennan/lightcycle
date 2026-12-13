import io
import os
import unittest
from contextlib import redirect_stderr
from unittest import mock

from lightcycle import cli
from lightcycle.domain.work.worker_permissions import WORKER_VERBS, worker_permitted
from lightcycle.render import worker_refusal_message


class TestWorkerPermitted(unittest.TestCase):
    def test_every_worker_verb_permitted_regardless_of_flags(self):
        for v in WORKER_VERBS:
            self.assertTrue(worker_permitted(v, {"title": "x"}), v)

    def test_every_forbidden_set_field_individually_forbids_set(self):
        for field in (
            "title", "description", "project", "workflow", "backlog", "label", "step", "unset",
            "caused_by", "found_by",
        ):
            flags = {"state": "waiting", field: "x"}
            self.assertFalse(worker_permitted("set", flags), field)

    def test_set_with_state_waiting_and_no_forbidden_field_permitted(self):
        self.assertTrue(worker_permitted("set", {"state": "waiting"}))

    def test_set_with_non_waiting_state_forbidden(self):
        self.assertFalse(worker_permitted("set", {"state": "active"}))

    def test_set_with_state_backlogged_forbidden(self):
        self.assertFalse(worker_permitted("set", {"state": "backlogged"}))

    def test_set_with_no_state_key_forbidden(self):
        self.assertFalse(worker_permitted("set", {}))

    def test_hold_and_release_are_refused_for_a_worker(self):
        self.assertFalse(worker_permitted("hold", {}))
        self.assertFalse(worker_permitted("release", {}))

    def test_workflow_set_is_refused_for_a_worker(self):
        self.assertFalse(worker_permitted("workflow", {"sub": "set", "origin": "acme"}))

    def test_workflow_check_dir_is_still_permitted(self):
        self.assertTrue(worker_permitted("workflow", {"sub": "check", "dir": "/d"}))

    def test_workflow_list_is_permitted_for_a_worker(self):
        self.assertTrue(worker_permitted("workflow", {"sub": "list"}))

    def test_config_read_is_permitted_for_a_worker(self):
        self.assertTrue(worker_permitted("config", {"edit": False}))

    def test_config_edit_is_refused_for_a_worker(self):
        self.assertFalse(worker_permitted("config", {"edit": True}))

    def test_config_with_unparsed_flags_is_refused_for_a_worker(self):
        self.assertFalse(worker_permitted("config", {}))

    def test_config_write_subcommands_are_refused_for_a_worker(self):
        for sub in ("set", "unset", "add", "remove"):
            self.assertFalse(worker_permitted("config", {"edit": False, "sub": sub}), sub)
        self.assertTrue(worker_permitted("config", {"edit": False, "sub": "get"}))
        self.assertTrue(worker_permitted("config", {"edit": False, "sub": None}))

    def test_config_set_parsed_from_real_argv_is_refused_for_a_worker(self):
        from lightcycle import cli
        flags = cli._config_flags(["set", "max-agents", "3"])
        self.assertFalse(worker_permitted("config", flags))
        self.assertTrue(worker_permitted("config", cli._config_flags(["get", "max-agents"])))
        self.assertTrue(worker_permitted("config", cli._config_flags([])))

    def test_a_verb_outside_worker_verbs_and_not_set_never_permitted(self):
        self.assertFalse(worker_permitted("rm", {"state": "waiting"}))
        self.assertFalse(worker_permitted("halt", {"note": ["x"]}))


class TestWorkerPermittedAttach(unittest.TestCase):
    def test_attach_repo_forbidden(self):
        self.assertFalse(worker_permitted("attach", {"type": "repo"}))

    def test_attach_resolves_forbidden(self):
        self.assertFalse(worker_permitted("attach", {"type": "resolves"}))

    def test_attach_resolved_by_forbidden(self):
        self.assertFalse(worker_permitted("attach", {"type": "resolved-by"}))

    def test_attach_of_every_step_used_type_permitted(self):
        for t in (
            "spec", "spec-amendment", "comments-handled", "checks-run", "pr", "branch", "stack", "reflection",
        ):
            self.assertTrue(worker_permitted("attach", {"type": t}), t)

    def test_attach_without_a_type_key_permitted(self):
        self.assertTrue(worker_permitted("attach", {}))

    def test_attach_type_comparison_is_exact(self):
        self.assertTrue(worker_permitted("attach", {"type": "Repo"}))


class TestWorkerRefusalMessage(unittest.TestCase):
    def test_message_lists_all_eight_verbs(self):
        self.assertIn(
            "claim, done, show, attach, retro, backlog, search, peek, guidance, guidance-dir, guidance-check, guidance-conventions, review-yield, set --state waiting",
            worker_refusal_message("rm"),
        )

    def test_message_is_derived_from_worker_verbs_not_a_separate_string(self):
        with mock.patch(
            "lightcycle.domain.work.worker_permissions.WORKER_VERBS", ("claim", "done")
        ):
            self.assertIn(
                "permitted: claim, done, set --state waiting", worker_refusal_message("rm")
            )

    def test_attach_message_names_the_forbidden_type_and_says_attach_is_otherwise_permitted(self):
        msg = worker_refusal_message("attach")
        self.assertIn("type repo, resolves, resolved-by", msg)
        self.assertIn("attach is otherwise permitted", msg)

    def test_attach_message_is_derived_from_the_forbidden_type_tuple(self):
        with mock.patch(
            "lightcycle.domain.work.worker_permissions.ATTACH_FORBIDDEN_TYPES", ("repo", "resolves")
        ):
            self.assertIn("type repo, resolves", worker_refusal_message("attach"))

    def test_message_for_other_verbs_is_unchanged_by_the_forbidden_type_tuple(self):
        with mock.patch(
            "lightcycle.domain.work.worker_permissions.ATTACH_FORBIDDEN_TYPES", ("repo", "resolves")
        ):
            self.assertNotIn("resolves", worker_refusal_message("rm"))



class TestGuidanceVerbsPermittedToWorkers(unittest.TestCase):
    def test_guidance_is_a_worker_verb(self):
        self.assertTrue(worker_permitted("guidance", {}))


class TestPurgeIsNotAWorkerVerb(unittest.TestCase):
    def test_workflow_purge_is_refused_for_a_worker(self):
        self.assertFalse(worker_permitted("workflow", {"sub": "purge", "origin": "acme"}))


class _LiveWorkerConfig:
    def is_worker(self):
        return True

    def is_live_home(self):
        return True

    def reconcile_config(self, seed_paths):
        pass


class _LiveWorkerContainer:
    config = _LiveWorkerConfig()

    def registered_seed_paths(self):
        return []


class TestWorkerGateOnTheEntryPoint(unittest.TestCase):
    def run_main(self, *argv):
        command = "cmd_" + argv[0].replace("-", "_")
        err = io.StringIO()
        original = cli._container
        self.addCleanup(cli.set_container, original)
        with mock.patch.object(cli, "Container", _LiveWorkerContainer):
            with mock.patch.object(cli, command, return_value=0) as dispatched:
                with redirect_stderr(err):
                    rc = cli.main(list(argv))
        return rc, err.getvalue(), dispatched.called

    def test_refused_commands_never_reach_their_handler(self):
        for argv in (
            ("rm", "X"),
            ("init",),
            ("set", "X", "--parent", "Y"),
            ("config", "--edit"),
            ("workflow", "add", "https://example.invalid/x"),
            ("attach", "X", "repo", "a/b"),
        ):
            with self.subTest(argv=argv):
                rc, err, dispatched = self.run_main(*argv)
                self.assertEqual((rc, dispatched), (1, False))
                self.assertIn("workers may not", err)
                self.assertIn(argv[0], err)

    def test_permitted_commands_reach_their_handler(self):
        for argv in (
            ("show", "X"),
            ("workflow", "check", "--dir", "/d"),
            ("workflow", "list"),
            ("config",),
            ("attach", "X", "spec", "s"),
        ):
            with self.subTest(argv=argv):
                rc, err, dispatched = self.run_main(*argv)
                self.assertEqual((rc, err, dispatched), (0, "", True))

    def test_a_worker_is_refused_upgrade_before_any_container_is_built(self):
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"LC_WORKER": "1"}):
            with mock.patch.object(cli, "cmd_upgrade") as upgrade:
                with redirect_stderr(err):
                    rc = cli.main(["upgrade", "--check"])

        self.assertEqual((rc, upgrade.called), (1, False))
        self.assertIn("workers may not run 'upgrade'", err.getvalue())


if __name__ == "__main__":
    unittest.main()
