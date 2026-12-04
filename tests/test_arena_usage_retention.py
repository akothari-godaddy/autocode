"""Arena's public observations and interrupted attempt recovery."""

import contextlib
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import autocode_arena as arena
import autocode_arena_store as arena_store
from autocode_taskrun import TaskRun, TaskRunError

from tests.test_arena import ArenaFixture


def cost(reported=None, *, estimated=None, inherited=None, spent, running=None, complete=False):
    return {
        "reported_usd": reported,
        "estimated_usd": estimated,
        "inherited_usd": inherited,
        "spent_usd": spent,
        "running_usd": running,
        "complete": complete,
    }


def spend(reported=None, *, estimated=None, unlabelled=None, known, complete=False):
    return {
        "reported_usd": reported,
        "estimated_usd": estimated,
        "unlabelled_usd": unlabelled,
        "known_usd": known,
        "complete": complete,
    }


def usage(*stages):
    return {"accounting": {"attempts": [{"stage": stage} if isinstance(stage, str) else stage for stage in stages]}}


def view(status, *, need=None, **fields):
    return {"status": status, "needs": need, "done": status == "TASK_COMPLETE", **fields}


def checkpoint(run_dir):
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "state.json").write_text("{}\n")


def status_reply(argv, public_view):
    return subprocess.CompletedProcess(argv, 0, json.dumps({"view": public_view}), "")


def flag_path(argv, name):
    return Path(argv[argv.index(name) + 1])


class ScriptedApproval(TaskRun):
    """Run discovery and construction are real; all advancement is scripted."""

    before = view(
        "AWAITING_GOAL_APPROVAL",
        need={"kind": "approve_plan", "token": "exact"},
        cost=cost(0.8, spent=0.8),
    )
    after = view(
        "BUILDING",
        need={"kind": "continue"},
        cost=cost(1.1, estimated=0.2, spent=1.3),
        usage=usage("requirements_gather", "draft_plan", "builder"),
        delivery_timing={"human_wait_seconds": 5},
    )

    @classmethod
    def start(cls, workspace, brief, *, run_dir=None, **kwargs):
        saved = run_dir or workspace / ".autocode/runs/scripted"
        checkpoint(saved)
        return cls(workspace, saved)

    def advance_until_input(self):
        if getattr(self, "approved", False):
            raise KeyboardInterrupt
        return self.before

    def show_goal(self):
        return "Displayed benchmark plan"

    def approve_plan(self, token):
        if token != self.before["needs"]["token"]:
            raise AssertionError(f"unexpected approval token: {token!r}")
        self.approved = True
        return self.after


class UsageRetentionTests(ArenaFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        result = self.ingest()
        self.assertEqual(0, result.returncode, result.stderr)

    def run_attempt(self, cohort, *, approve=False):
        flags = ("--approve-benchmark-plans",) if approve else ()
        return self.call("run", "greeting", "--cohort", cohort, "--fixture", *flags)

    def assert_exit(self, code, result):
        self.assertEqual(code, result.returncode, result.stdout + result.stderr)

    def only_row(self, cohort):
        (row,) = self.store.rows(cohort)
        return row

    def insert_attempt(self, ident, *, cohort=None, verdict="RUNNING", run_name=None, saved=False):
        workspace = self.store.root / "attempts" / ident / "workspace"
        workspace.mkdir(parents=True)
        row = {
            "id": ident,
            "cohort": cohort or ident,
            "verdict": verdict,
            "workspace": str(workspace),
            "case_id": "greeting",
            "case_sha256": self.store.case("greeting")["sha256"],
            "version_sha256": ident,
            "execution_kind": "fixture",
            "options": ["--engine", "codex"],
            "plan_approval": "benchmark_automation",
        }
        if run_name:
            run_dir = workspace / ".autocode/runs" / run_name
            row["run_dir"] = str(run_dir)
            if saved:
                checkpoint(run_dir)
        self.store.insert(row)
        return row

    def scripted_interruption(self, cohort="killed", script=ScriptedApproval):
        with patch.object(arena, "TaskRun", script), self.assertRaises(KeyboardInterrupt):
            self.run_attempt(cohort, approve=True)
        return self.only_row(cohort)

    def assert_observation(self, row, public_view, source, *, expected_spend, model_calls):
        self.assertEqual(source, row["observed_from"])
        self.assertEqual(public_view["status"], row["observed_status"])
        self.assert_spend(expected_spend, row["spend"])
        self.assertEqual(model_calls, row["run_counts"]["model_calls"])
        self.assertEqual(public_view.get("usage"), row["usage"])
        self.assertEqual(public_view.get("delivery_timing"), row["delivery_timing"])

    def assert_spend(self, expected, actual):
        self.assertEqual(expected.keys(), actual.keys())
        for key, value in expected.items():
            if value is None or isinstance(value, bool):
                self.assertIs(actual[key], value, key)
            else:
                self.assertIsInstance(actual[key], (float, int), key)
                self.assertNotIsInstance(actual[key], bool, key)
                self.assertAlmostEqual(value, actual[key], places=8, msg=key)

    def test_ac1_killed_driver_keeps_last_seen_spend(self):
        def interrupted_start(argv, **kwargs):
            self.assertTrue(kwargs["advancing"])
            self.assertIn("--new-run-dir", argv)
            checkpoint(flag_path(argv, "--new-run-dir"))
            raise KeyboardInterrupt

        with (
            patch("autocode_taskrun.run_process", side_effect=interrupted_start) as start,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_attempt("killed", approve=True)
        start.assert_called_once()
        row = self.only_row("killed")
        destination = Path(row["workspace"]) / ".autocode/runs" / f"arena-{row['id']}"
        self.assertEqual("RUNNING", row["verdict"])
        self.assertEqual(str(destination), row["run_dir"])
        self.assertEqual(destination, flag_path(start.call_args.args[0], "--new-run-dir"))

        def status_child(argv, **kwargs):
            self.assertIn("--status", argv)
            self.assertEqual(destination, flag_path(argv, "--run-dir"))
            return status_reply(argv, view("AWAITING_GOAL_APPROVAL", cost=cost(0.2, spent=0.2)))

        with patch("autocode_taskrun.run_process", side_effect=status_child) as status:
            self.assert_exit(0, self.call("reconcile", row["id"]))
        status.assert_called_once()
        reconciliation = self.only_row("killed")["reconciliation"]
        self.assertEqual(str(destination), reconciliation["run_dir"])
        self.assertEqual(0.2, reconciliation["spend"]["reported_usd"])

        row = self.scripted_interruption("killed-after-approval")
        self.assertEqual("RUNNING", row["verdict"])
        self.assertEqual(str(TaskRun.runs_in(row["workspace"])[0]), row["run_dir"])
        self.assert_observation(
            row,
            ScriptedApproval.after,
            "approve_plan",
            expected_spend=spend(1.1, estimated=0.2, known=1.3),
            model_calls=3,
        )

    def test_ac2_error_rereads_status_view_once(self):
        first = view(
            "AWAITING_GOAL_APPROVAL",
            need={"kind": "approve_plan", "token": "t1"},
            cost={"reported_usd": 0.5, "spent_usd": 0.5, "complete": False},
        )
        approved = view("BUILDING", need={"kind": "continue"}, cost=cost(0.7, spent=0.7))
        reread = view(
            "BUILDING",
            cost=cost(1.25, estimated=0.3, spent=1.55, running=0.4),
            usage=usage("requirements_gather", "draft_plan", "plan_reviewer", "builder"),
            delivery_timing={"human_wait_seconds": 30},
        )

        for fails in (False, True):
            with self.subTest(reread_fails=fails):
                cohort = "timeout-no-status" if fails else "timeout"
                reads, final_writes = [], []
                store = self.store

                class TimedOutRun(ScriptedApproval):
                    before = first
                    after = approved

                    def advance_until_input(self):
                        if getattr(self, "approved", False):
                            raise TaskRunError("timed out", run_dir=self.run_dir)
                        return self.before

                    def status(self):
                        reads.append(self.run_dir)
                        if store.rows(cohort)[0]["verdict"] != "RUNNING":
                            raise AssertionError("status was read after finalization")
                        if fails:
                            raise TaskRunError("status unavailable")
                        return reread

                finish = arena_store.Store.finish

                def record_finish(store, row):
                    final_writes.append(dict(row))
                    return finish(store, row)

                with (
                    patch.object(arena, "TaskRun", TimedOutRun),
                    patch.object(arena_store.Store, "finish", record_finish),
                ):
                    result = self.run_attempt(cohort, approve=True)
                self.assert_exit(1, result)
                row = json.loads(result.stdout)
                self.assertEqual([Path(row["run_dir"])], reads)
                self.assertEqual("ERROR", row["verdict"])
                self.assertEqual([row], final_writes)
                self.assertEqual(row, self.only_row(cohort))
                if fails:
                    self.assertEqual("approve_plan", row["observed_from"])
                    self.assertEqual("BUILDING", row["observed_status"])
                    self.assert_spend(spend(0.7, known=0.7), row["spend"])
                    self.assertIsNone(row["intervention_seconds"])
                    self.assertIsNone(row["delivery_timing"])
                else:
                    self.assertEqual("BUILDING", row["runner_status"])
                    self.assertEqual(30, row["intervention_seconds"])
                    self.assert_observation(
                        row,
                        reread,
                        "error_reread",
                        expected_spend=spend(1.25, estimated=0.3, unlabelled=0.4, known=1.95),
                        model_calls=4,
                    )

    def test_ac3_reconcile_twice_records_usage_once_and_keeps_running(self):
        initial = self.scripted_interruption()
        self.insert_attempt("baseline", cohort="base", verdict="PASS")
        first = view("BUILDING", cost=cost(1.6, spent=1.6))
        second = view(
            "TASK_COMPLETE",
            cost=cost(2.1, spent=2.1, complete=True),
            usage=usage("requirements_gather", "draft_plan", "builder", "tester"),
            delivery_timing={"human_wait_seconds": 40},
        )
        for observed, summary in (
            (first, "$1.60 reported, partial"),
            (second, "$2.10 reported, complete"),
        ):
            with patch.object(TaskRun, "status", return_value=observed) as status:
                result = self.call("reconcile", initial["id"])
            status.assert_called_once()
            self.assert_exit(0, result)
            self.assertEqual(summary, json.loads(result.stdout)["summary"])
            self.assertEqual(observed["status"], self.only_row("killed")["reconciliation"]["observed_status"])

        row = self.only_row("killed")
        self.assertEqual("RUNNING", row["verdict"])
        record = row.pop("reconciliation")
        self.assertEqual(2.1, record["spend"]["reported_usd"])
        self.assertIs(record["spend"]["complete"], True)
        self.assertEqual("TASK_COMPLETE", record["observed_status"])
        self.assertEqual(4, record["run_counts"]["model_calls"])
        self.assertEqual(second["usage"], record["usage"])
        self.assertEqual(second["delivery_timing"], record["delivery_timing"])
        self.assertEqual("approve_plan", row["observed_from"])
        self.assertEqual(1.3, row["spend"]["known_usd"])
        self.assertEqual(initial, row)

        with patch.object(TaskRun, "status", side_effect=TaskRunError("status unavailable")) as status:
            failed = self.call("reconcile", row["id"])
        status.assert_called_once()
        self.assert_exit(2, failed)
        self.assertIn("arena error:", failed.stderr)
        self.assertEqual({**initial, "reconciliation": record}, self.only_row("killed"))
        self.assert_incomplete_comparison("killed")

    def test_ac4_reconcile_refuses_a_finished_attempt(self):
        row = self.insert_attempt("finished", verdict="ERROR", run_name="finished", saved=True)
        original = self.only_row("finished")
        with patch("autocode_taskrun.run_process") as child:
            result = self.call("reconcile", row["id"])
        self.assert_exit(2, result)
        self.assertIn("only a running attempt can be reconciled", result.stderr)
        child.assert_not_called()
        self.assertNotIn("reconciliation", self.only_row("finished"))
        self.assertEqual(original, self.only_row("finished"))

    def assert_incomplete_comparison(self, candidate):
        result = self.call("compare", "--baseline", "base", "--candidate", candidate)
        self.assert_exit(1, result)
        report = json.loads(result.stdout)
        self.assertEqual("REJECT", report["decision"])
        self.assertIn("greeting: incomplete evaluation", report["reasons"])

    def test_ac25_compare_cli_rejects_with_exit_1(self):
        self.insert_attempt("base", verdict="PASS")
        self.insert_attempt("cand")
        self.assert_incomplete_comparison("cand")

    def test_ac26_view_spend_counts_running_and_inherited_once(self):
        row = self.insert_attempt("pricing", run_name="saved", saved=True)
        examples = (
            (
                cost(1.0, spent=1.0, running=0.4),
                spend(1.0, unlabelled=0.4, known=1.4),
                "$1.40 known (reported $1.00, unlabelled $0.40), partial",
            ),
            (
                cost(1.4, spent=1.4, complete=True),
                spend(1.4, known=1.4, complete=True),
                "$1.40 reported, complete",
            ),
            (
                cost(1.0, inherited=0.3, spent=1.3, complete=True),
                spend(1.0, unlabelled=0.3, known=1.3, complete=True),
                None,
            ),
            (cost(spent=0.0), spend(known=None), "spend unknown, partial"),
            (cost(0.0, spent=0.0, complete=True), spend(0.0, known=0.0, complete=True), "$0 reported, complete"),
        )
        for public_cost, expected, summary in examples:
            with self.subTest(cost=public_cost):
                with patch.object(TaskRun, "status", return_value=view("BUILDING", cost=public_cost)):
                    result = self.call("reconcile", row["id"])
                self.assert_exit(0, result)
                self.assert_spend(expected, self.only_row("pricing")["reconciliation"]["spend"])
                if summary is not None:
                    self.assertEqual(summary, json.loads(result.stdout)["summary"])

    def test_ac27_run_counts_follow_run_metrics_rules(self):
        accounting = usage(
            "requirements_gather",
            "draft_plan",
            "builder",
            "builder",
            {"stage": "report_repair", "original_stage": "builder"},
            {"stage": "regression_proof", "runner_owned": True},
        )
        examples = (
            ({"usage": accounting}, dict(model_calls=5, builder_rounds=2, report_repairs=1)),
            ({"usage": usage()}, dict(model_calls=0, builder_rounds=0, report_repairs=0)),
            ({"usage": {}}, dict(model_calls=None, builder_rounds=None, report_repairs=None)),
        )
        row = self.insert_attempt("metrics", run_name="saved", saved=True)
        for fields, counts in examples:
            with self.subTest(fields=fields):
                with patch.object(TaskRun, "status", return_value=view("BUILDING", **fields)):
                    result = self.call("reconcile", row["id"])
                self.assert_exit(0, result)
                self.assertEqual(counts, self.only_row("metrics")["reconciliation"]["run_counts"])

        class CountedRun(ScriptedApproval):
            before = {**ScriptedApproval.before, "usage": accounting}

        with patch.object(arena, "TaskRun", CountedRun):
            self.assert_exit(2, self.run_attempt("counted"))
        self.assertEqual(examples[0][1], self.only_row("counted")["run_counts"])

    def test_ac44_reconcile_recovers_the_run_and_guards_the_write(self):
        public_view = view("BUILDING", cost=cost(0.4, spent=0.4))
        missing = self.insert_attempt("missing")
        only = Path(missing["workspace"]) / ".autocode/runs/only"
        checkpoint(only)
        empty = self.insert_attempt("empty")
        racing = self.insert_attempt("racing", run_name="saved", saved=True)
        reserved = self.insert_attempt("reserved", run_name="arena-reserved")
        destination = Path(reserved["run_dir"])
        destination.mkdir(parents=True)
        (destination / "launch.json").write_text('{"status":"reserved"}\n')

        def status_child(argv, **kwargs):
            self.assertIn("--status", argv)
            run_dir = flag_path(argv, "--run-dir")
            if run_dir == Path(racing["run_dir"]):
                self.store.finish({**racing, "verdict": "ERROR"})
            return status_reply(argv, public_view)

        with patch("autocode_taskrun.run_process", side_effect=status_child) as child:
            self.assert_exit(0, self.call("reconcile", missing["id"]))
            child.assert_called_once()
            self.assertEqual(only, flag_path(child.call_args.args[0], "--run-dir"))
            row = self.only_row("missing")
            self.assertEqual("RUNNING", row["verdict"])
            self.assertEqual(str(only), row["reconciliation"]["run_dir"])
            self.assertEqual(0.4, row["reconciliation"]["spend"]["reported_usd"])

            for unsaved in (empty, reserved):
                with self.subTest(unsaved=unsaved["id"]):
                    child.reset_mock()
                    original = self.only_row(unsaved["cohort"])
                    result = self.call("reconcile", unsaved["id"])
                    self.assert_exit(2, result)
                    self.assertIn("no run found for attempt", result.stderr)
                    child.assert_not_called()
                    self.assertNotIn("reconciliation", self.only_row(unsaved["cohort"]))
                    self.assertEqual(original, self.only_row(unsaved["cohort"]))

            child.reset_mock()
            result = self.call("reconcile", racing["id"])
            self.assert_exit(2, result)
            self.assertIn("only a running attempt can be reconciled", result.stderr)
            child.assert_called_once()
            row = self.only_row("racing")
            self.assertEqual("ERROR", row["verdict"])
            self.assertNotIn("reconciliation", row)

            checkpoint(destination)
            child.reset_mock()
            self.assert_exit(0, self.call("reconcile", reserved["id"]))
            child.assert_called_once()
            self.assertEqual(destination, flag_path(child.call_args.args[0], "--run-dir"))
            self.assertEqual(str(destination), self.only_row("reserved")["reconciliation"]["run_dir"])

    def test_ac45_view_read_before_continue_is_kept_when_relaunch_is_killed(self):
        observed = view(
            "BUILDING",
            need={"kind": "continue"},
            next_stage="builder",
            iteration=1,
            phase="build",
            cost=cost(0.6, spent=0.6),
            usage=usage("draft_plan", "builder"),
            delivery_timing={"human_wait_seconds": 12},
        )
        continuations = []

        def child_cli(argv, **kwargs):
            if "--status" in argv:
                return status_reply(argv, observed)
            if "--run-dir" not in argv:
                workspace = flag_path(argv, "--workspace")
                destination = (
                    flag_path(argv, "--new-run-dir") if "--new-run-dir" in argv else workspace / ".autocode/runs/legacy"
                )
                checkpoint(destination)
                observed["run_dir"] = str(destination)
                return subprocess.CompletedProcess(argv, 0, "", "")
            self.assertTrue(kwargs["advancing"])
            self.assertIn("--no-chat", argv)
            self.assertEqual(observed["run_dir"], str(flag_path(argv, "--run-dir")))
            continuations.append(self.only_row("cont"))
            raise KeyboardInterrupt

        with patch("autocode_taskrun.run_process", side_effect=child_cli), self.assertRaises(KeyboardInterrupt):
            self.run_attempt("cont", approve=True)
        self.assertEqual(1, len(continuations))
        row = self.only_row("cont")
        self.assertEqual("RUNNING", row["verdict"])
        self.assertEqual(12, row["intervention_seconds"])
        self.assertEqual(observed["run_dir"], row["run_dir"])
        self.assert_observation(row, observed, "status", expected_spend=spend(0.6, known=0.6), model_calls=2)
        self.assertEqual(row, continuations[0])


class StoreObservationLockTests(unittest.TestCase):
    def test_ac51_reconcile_and_progress_hold_the_write_lock_from_read_to_write(self):
        real_connect = sqlite3.connect
        running = {"id": "r1", "cohort": "c", "verdict": "RUNNING"}
        finished = {**running, "verdict": "ERROR"}
        observation = {"spend": spend(0.4, known=0.4)}

        with tempfile.TemporaryDirectory() as directory:
            for operation in ("reconcile", "progress"):
                with self.subTest(operation=operation):
                    store = arena_store.Store(Path(directory) / operation)
                    store.initialize()
                    store.insert(running)
                    writer_results = []

                    def after_select(cursor, values):
                        if "RUNNING" in values or any(
                            isinstance(value, str) and value.startswith("{") and json.loads(value) == running
                            for value in values
                        ):
                            with contextlib.closing(real_connect(store.database, timeout=0)) as other, other:
                                try:
                                    other.execute(
                                        "UPDATE attempts SET payload=? WHERE id=?",
                                        (arena_store.encode(finished), running["id"]),
                                    )
                                    other.commit()
                                except sqlite3.OperationalError as error:
                                    writer_results.append(str(error))
                                else:
                                    writer_results.append("committed")
                        return values

                    class HookedConnection(sqlite3.Connection):
                        def __init__(self, *args, **kwargs):
                            super().__init__(*args, **kwargs)
                            self.row_factory = after_select

                    def connect(*args, **kwargs):
                        return real_connect(*args, **kwargs, factory=HookedConnection)

                    with patch.object(arena_store.sqlite3, "connect", side_effect=connect):
                        if operation == "reconcile":
                            store.reconcile("r1", observation)
                        else:
                            store.progress({**running, **observation})
                    self.assertEqual(["database is locked"], writer_results)
                    (row,) = store.rows()
                    self.assertEqual("RUNNING", row["verdict"])
                    saved = row["reconciliation"] if operation == "reconcile" else row
                    self.assertEqual(0.4, saved["spend"]["reported_usd"])

            store = arena_store.Store(Path(directory) / "finished")
            store.initialize()
            store.insert(running)
            store.finish(finished)
            with self.assertRaisesRegex(arena_store.ArenaError, "only a running attempt can be reconciled"):
                store.reconcile("r1", observation)
            (row,) = store.rows()
            self.assertEqual("ERROR", row["verdict"])
            self.assertNotIn("reconciliation", row)
