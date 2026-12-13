import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
import contextlib
import io
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "maa-daily/scripts"))
import drain_sanity as drain
import medicine_sanity
sys.path.pop(0)


def event(kind, **values):
    return drain.MARKER + kind + " " + json.dumps({"taskchain": "Fight", "taskid": 1, **values}) + "\n"


def probe_body(stage="AP-5", score=0.925990, mutate=lambda rows: None):
    rows = [(drain.STAGES.get(stage, "VerifyStage"), {"text": stage, "score": score, "rect": [924, 82, 85, 27]}),
            ("StagePage", {"text": "开始行动", "score": 0.999989, "rect": [1126, 645, 104, 26]}),
            ("Sanity", {"text": "205/205", "score": 0.999925, "rect": [1141, 25, 118, 30]}),
            ("SanityConfirm", {"text": "205/205", "score": 0.999925, "rect": [1141, 25, 118, 30]})]
    mutate(rows)
    body = event("TaskChainStart", taskchain="Custom")
    for node, match in rows:
        body += event("SubTaskCompleted", taskchain="Custom", first=[drain.PREFIX + drain.STAGES.get(stage, "VerifyStage")], details={
            "task": node, "action": "DoNothing", "algorithm": "OcrDetect", "result": match})
        if node.startswith("Sanity"):
            body += (f"OcrDetect MaaDailyCheck@{node} [{{ text: {match['text']}, "
                     f"rect: [ 1141, 25, 118, 30 ], score: {match['score']} }}]\n")
    return body + event("TaskChainCompleted", taskchain="Custom")


class DrainTests(unittest.TestCase):
    def setUp(self):
        from fake_cli import dry
        self.enterContext(patch.object(drain, "run_dry", side_effect=dry))

    def failed_fight_body(self):
        return (event("TaskChainStart") +
                event("SubTaskError", subtask="RecognizeDrops", why="drop recognition error") +
                event("SubTaskExtraInfo", what="SanityBeforeStage",
                      details={"current_sanity": 25, "max_sanity": 205, "report_time": "2026-09-18 22:54:17"}) +
                event("SubTaskExtraInfo", what="FightTimes", details={"times_finished": 5, "finished": True}) +
                event("TaskChainCompleted"))

    def test_failed_fight_retains_observation_without_authorizing_continuation(self):
        with tempfile.TemporaryDirectory() as directory:
            report = self.report(directory, self.failed_fight_body())
            def fight(params):
                drain.check_fight(report, "LS-6", 5)
            observe = unittest.mock.Mock(return_value=205)
            result = drain.run_daily(observe, fight, None, unittest.mock.Mock(), lambda r: None,
                                     policy={"mode": "off", "medicine_expire_days": 1},
                                     cost=36, maximum=10, max_phases=5, max_runs=100)
            self.assertEqual(result["status"], "stopped")
            self.assertEqual(result["completed_runs"], 0)
            self.assertIsNone(result["remaining_sanity"])
            self.assertEqual(observe.call_count, 1)
            obs = result["battle_observation"]
            self.assertEqual(obs["observed_completed_runs"], 5)
            self.assertEqual(obs["latest_sanity"]["current"], 25)
            self.assertEqual(obs["drop_status"], "failed")
            self.assertFalse(obs["usable_for_planning"])
            self.assertEqual(result["phases"][-1]["battle_observation"], obs)

    def test_observation_rejects_corrupt_ambiguous_or_unfinished_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            for body in (self.failed_fight_body().replace('"finished": true', '"finished": false'),
                         self.failed_fight_body() + event("TaskChainCompleted", taskid=2),
                         self.failed_fight_body() + event("SubTaskExtraInfo", what="FightTimes",
                                                         details={"times_finished":6,"finished":True}),
                         self.failed_fight_body().replace('"current_sanity": 25', '"current_sanity": -1'),
                         self.failed_fight_body().replace('"times_finished": 5', '"times_finished": -1')):
                self.assertIsNone(drain.fight_observation(self.report(directory, body))["observed_completed_runs"])
            report = self.report(directory, self.failed_fight_body())
            Path(report["evidence"]["log_file"]).write_text('changed')
            self.assertEqual(drain.fight_observation(report)["status"], "unknown")
            self.assertIsNone(drain.fight_observation(report)["latest_sanity"])

    def test_medicine_failure_preserves_observations_but_never_tails(self):
        with tempfile.TemporaryDirectory() as directory:
            report = self.report(directory, self.failed_fight_body())
            fight, check = unittest.mock.Mock(), unittest.mock.Mock()
            def recover(params):
                raise drain.FightUnverified("invalid_or_failed_callback", report)
            result = drain.run_daily(lambda: 205, fight, recover, check, lambda r: None,
                                     policy={"mode": "use_and_drain", "medicine_expire_days": 1},
                                     cost=36, maximum=10, max_phases=5, max_runs=100)
            self.assertEqual(result["battle_observation"]["observed_completed_runs"], 5)
            self.assertEqual(result["status"], "stopped")
            fight.assert_not_called()
            check.assert_not_called()

    def run_loop(self, readings, cost=30, maximum=10, failure=False, **bounds):
        sequence = iter(readings)
        fights, saved = [], []
        def fight(params):
            fights.append(params)
            if failure:
                raise ValueError("failed_fight")
        result = drain.drain(lambda: next(sequence), fight, lambda r: saved.append(copy.deepcopy(r)),
                             cost=cost, maximum=maximum, max_phases=bounds.get("max_phases", 5),
                             max_runs=bounds.get("max_runs", 100))
        return result, fights, saved

    def test_zero_and_below_cost_never_fight(self):
        for sanity in (0, 13, 29):
            result, fights, _ = self.run_loop([sanity])
            self.assertEqual(result["status"], "completed")
            self.assertEqual(fights, [])

    def test_tail_and_bulk_reobserve(self):
        result, fights, saved = self.run_loop([943, 103, 7], cost=12)
        self.assertEqual([(p["series"], p["times"]) for p in fights], [(10, 70), (8, 8)])
        self.assertEqual(result["completed_runs"], 78)
        self.assertEqual(result["remaining_sanity"], 7)
        self.assertEqual(saved[-1]["status"], "completed")
        for params in fights:
            self.assertEqual([params[k] for k in ("medicine", "stone", "medicine_expire_days")], [0, 0, 0])
        result, fights, _ = self.run_loop([205, 25])
        self.assertEqual(len(fights), 1)
        self.assertEqual(fights[0]["series"], 6)

    def test_stop_on_failure_no_progress_and_budgets(self):
        for readings, options, reason in [([205], {"failure": True}, "failed_fight"),
                ([205, 205], {"max_phases": 1}, "phase_budget_exceeded"),
                ([943], {"cost": 12, "max_runs": 10}, "run_budget_exceeded"),
                ([943, 103], {"cost": 12, "max_phases": 1}, "phase_budget_exceeded")]:
            result, fights, _ = self.run_loop(readings, **options)
            self.assertEqual(result["status"], "stopped")
            self.assertEqual(result["reason"], reason)
            self.assertLessEqual(len(fights), 1)

    def test_navigation_uses_guarded_native_fight_and_prepared_skips(self):
        for stage in ("AP-5", "1-7", "PR-D-2", "TO-5"):
            tasks = drain.navigation_tasks(stage, "home")
            self.assertEqual([t["type"] for t in tasks], ["Fight"])
            self.assertEqual(tasks[0]["params"]["stage"], stage)
            self.assertEqual(tasks[0]["params"]["times"], 1)
            self.assertTrue(all(tasks[0]["params"][k] == 0 for k in ("medicine", "medicine_expire_days", "stone")))
            self.assertEqual(drain.navigation_tasks(stage, "prepared"), [])
        for stage in ("Annihilation", "1-7@StartButton1", "H10-1-Hard", "../../x"):
            with self.assertRaises(ValueError):
                drain.navigation_tasks(stage)

    def test_auto_navigation_routes_simulated_screens_without_home_roundtrip(self):
        nodes = json.loads((ROOT / "maa-daily/assets/drain-sanity/tasks.json").read_text(encoding="utf-8"))
        # Simulates matched nodes, not image recognition; verifies the resource's actual edges.
        for route in (["NavMenuOpen", "NavMenuEntry", "NavConfirm", "NavTerminal"],
                      ["NavMenuEntry", "NavTerminal"], ["NavHomeTerminal", "NavTerminal"],
                      ["NavTerminal"], ["NavReadyVerifyAP5"]):
            name = drain.PREFIX + "NavVerifyAP5"
            for match in route:
                target = drain.PREFIX + match
                self.assertIn(target, nodes[name]["next"])
                name = target
            self.assertEqual(nodes[name]["next"], [])
        entry = nodes[drain.PREFIX + "NavVerifyAP5"]
        self.assertNotIn(drain.PREFIX + "NavConfirm", entry["next"])
        self.assertTrue(all(nodes[n]["algorithm"] != "JustReturn" for n in entry["next"]))

    def test_navigation_requires_native_stop_and_completed_stage_navigation(self):
        def body(action="Stop", stage_done=True):
            return (event("TaskChainStart") +
                    (event("SubTaskCompleted", subtask="StageNavigationTask", details={}) if stage_done else "") +
                    event("SubTaskStart", details={"task": "FightBegin", "action": action}) +
                    event("TaskChainCompleted"))
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(drain.read_navigation(self.report(directory, body()), "1-7"), "prepared")
            for text in (body("DoNothing"), body(stage_done=False),
                         body() + event("SubTaskExtraInfo", what="UseMedicine"),
                         body() + event("SubTaskStart", details={"task": "StartButton2", "action": "ClickSelf"})):
                with self.assertRaises(ValueError):
                    drain.read_navigation(self.report(directory, text), "1-7")

    def test_default_cli_never_starts_battle_without_independent_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(drain, "Runtime") as factory, \
                    patch.object(drain, "read_probe", side_effect=ValueError("sanity_unverified")), \
                    patch("medicine_sanity.preflight"), contextlib.redirect_stdout(io.StringIO()):
                runtime = factory.return_value
                runtime.artifacts.finish.return_value = {"warnings": []}
                runtime.output, runtime.reports = Path(directory), []
                runtime.run.return_value = self.report(directory,
                    event("TaskChainStart") + event("SubTaskCompleted", subtask="StageNavigationTask") +
                    event("SubTaskStart", details={"task": "FightBegin", "action": "Stop"}) +
                    event("TaskChainCompleted"))
                self.assertEqual(drain.main(["run", "--stage", "1-7", "--profile", "test",
                                            "--output-dir", directory]), 2)
                calls = runtime.run.call_args_list
                self.assertEqual([c.args[1] for c in calls], ["navigation", "probe"])
                self.assertTrue(calls[0].kwargs["navigation"])
                self.assertEqual(calls[1].args[0][0]["type"], "Custom")

    def test_auto_navigation_failure_does_not_probe_or_retry(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(drain, "Runtime") as factory, \
                patch("medicine_sanity.preflight"), \
                contextlib.redirect_stdout(io.StringIO()):
            runtime = factory.return_value
            runtime.artifacts.finish.return_value = {"warnings": []}
            runtime.output = Path(directory)
            runtime.reports = [{"report_file": str(Path(directory) / "navigation.json")}]
            runtime.run.side_effect = ValueError("runner_failed: 1")
            self.assertEqual(drain.main(["run", "--stage", "AP-5", "--profile", "test",
                                        "--output-dir", directory]), 2)
            self.assertEqual(runtime.run.call_count, 1)
            self.assertEqual(runtime.run.call_args.args[1], "navigation")
            result = json.loads((runtime.output / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "stopped")
            self.assertEqual(result["reason"], "runner_failed: 1")
            self.assertEqual(result["failed_phase"], "navigation")
            self.assertEqual(result["process_report_files"], [str(Path(directory) / "navigation.json")])
            self.assertIsNone(result["remaining_sanity"])
            self.assertEqual(result["end_at"], "unknown")
            self.assertNotIn("completed_runs", result)

    def test_preflight_failure_is_persisted_without_navigation(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(drain, "Runtime") as factory, \
                patch("medicine_sanity.preflight", side_effect=ValueError("resource_missing")), \
                contextlib.redirect_stdout(io.StringIO()):
            runtime = factory.return_value
            runtime.output, runtime.reports = Path(directory), []
            runtime.artifacts.finish.return_value = {"warnings": []}
            self.assertEqual(drain.main(["run", "--stage", "LS-6", "--profile", "test"]), 2)
            runtime.run.assert_not_called()
            result = json.loads((runtime.output / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result["reason"], "resource_missing")
            self.assertEqual(result["failed_phase"], "preflight")

    def test_result_write_failure_keeps_original_error_in_stdout(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(drain, "Runtime") as factory, \
                patch("medicine_sanity.preflight", side_effect=ValueError("resource_missing")), \
                patch.object(drain, "write_json", side_effect=OSError("read_only")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            runtime = factory.return_value
            runtime.output, runtime.reports = Path(directory), []
            runtime.artifacts.finish.return_value = {"warnings": []}
            self.assertEqual(drain.main(["run", "--stage", "LS-6", "--profile", "test"]), 2)
            result = json.loads(output.getvalue())
            self.assertEqual(result["reason"], "resource_missing")
            self.assertEqual(result["result_write_error"], "read_only")

    def test_old_deployment_rejected_before_any_game_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "resource/tasks").mkdir(parents=True)
            nodes = json.loads((ROOT / "maa-daily/assets/daily-checks/tasks.json").read_text(encoding="utf-8"))
            nodes.pop(drain.PREFIX + "SanityConfirm")
            nodes.update({k: v for k, v in json.loads((ROOT / "maa-daily/assets/drain-sanity/tasks.json").read_text(encoding="utf-8")).items()
                          if not k.startswith(drain.PREFIX + "Nav")})
            (root / "resource/tasks/tasks.json").write_text(json.dumps(nodes), encoding="utf-8")
            with patch.object(drain.subprocess, "run", return_value=drain.subprocess.CompletedProcess([], 0, str(root))) as run:
                with self.assertRaisesRegex(ValueError, "probe_resource_missing_or_changed"):
                    drain.Runtime("maa", "test", root / "output")
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0], ["maa", "dir", "config", "--batch"])
            self.assertFalse((root / "output").exists())

    def test_failed_tail_does_not_report_stale_sanity_or_completed_runs(self):
        readings = iter([445, 85])
        calls = []
        def fight(params):
            calls.append(params)
            if len(calls) == 2:
                raise ValueError("runner_failed: 75")
        result = drain.drain(lambda: next(readings), fight, lambda r: None,
                             cost=36, maximum=10, max_phases=3, max_runs=12)
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["completed_runs"], 10)
        self.assertIsNone(result["remaining_sanity"])
        self.assertEqual(result["last_known_sanity"], 85)
        self.assertEqual(result["phases"][-1]["status"], "unverified")
        self.assertEqual(len(calls), 2)

    def test_runner_failure_keeps_error_report_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tasks").mkdir()
            runtime = object.__new__(drain.Runtime)
            runtime.maa, runtime.profile = "maa", "test"
            runtime.config, runtime.output, runtime.reports = root, root, []
            def execute(command, **kwargs):
                if "--report-file" in command:
                    target = Path(command[command.index("--report-file") + 1])
                    target.write_text(json.dumps({"evidence": {
                        "internal_error_lines": [12], "subtask_error_lines": [15]}}), encoding="utf-8")
                    return drain.subprocess.CompletedProcess(command, 75)
                return drain.subprocess.CompletedProcess(command, 0)
            with patch.object(drain.subprocess, "run", side_effect=execute) as run:
                with self.assertRaisesRegex(ValueError, "runner_failed: 75"):
                    runtime.run([{"type": "Fight", "params": {}}], "fight")
                self.assertEqual(run.call_count, 2)
            record = json.loads((root / "processes.json").read_text(encoding="utf-8"))["processes"][0]
            self.assertEqual(record["runner_exit_code"], 75)
            self.assertEqual(record["internal_error_lines"], [12])
            self.assertEqual(record["subtask_error_lines"], [15])

    def report(self, directory, body):
        path = Path(directory) / "asst.log"
        data = body.encode()
        path.write_bytes(data)
        return {"wrapper_exit_code": 0, "child_exit_code": 0, "evidence": {
            "state": "bounded", "before_size": 0, "after_size": len(data),
            "log_file": str(path), "interval_sha256": hashlib.sha256(data).hexdigest()}}

    def test_fight_requires_matching_stage_and_positive_exact_completion(self):
        body = event("TaskChainStart") + event("SubTaskExtraInfo", what="FightTimes", details={"times_finished": 6})
        body += event("SubTaskExtraInfo", what="StageDrops", details={"stage": {"stageCode": "AP-5"}, "stars": 3, "drops": []})
        body += event("TaskChainCompleted")
        with tempfile.TemporaryDirectory() as directory:
            report = self.report(directory, body)
            drain.check_fight(report, "AP-5", 6)
            for stage, count in (("CE-6", 6), ("AP-5", 7)):
                with self.assertRaises(ValueError):
                    drain.check_fight(report, stage, count)
            report = self.report(directory, body.replace('"times_finished": 6', '"times_finished": 0'))
            with self.assertRaises(ValueError):
                drain.check_fight(report, "AP-5", 6)
            report = self.report(directory, body + event("SubTaskError"))
            with self.assertRaises(ValueError):
                drain.check_fight(report, "AP-5", 6)

    def test_probe_checks_actual_stage_and_actions(self):
        body = probe_body()
        with tempfile.TemporaryDirectory() as directory:
            report = self.report(directory, body)
            self.assertEqual(drain.read_probe(report, "AP-5"), 205)
            for changed in (body.replace('"text": "AP-5"', '"text": "CE-6"'),
                            body.replace('"action": "DoNothing"', '"action": "ClickSelf"')):
                with self.assertRaises(ValueError):
                    drain.read_probe(self.report(directory, changed), "AP-5")

    def test_joint_probe_rejects_each_missing_or_conflicting_signal(self):
        changes = [lambda r: r[0][1].update(text="AP-4", score=1),
                   lambda r: r[0][1].update(text="AP-", score=1),
                   lambda r: r[0][1].update(score=float("nan")),
                   lambda r: r[0][1].update(rect=[20, 82, 85, 27]),
                   lambda r: r[1][1].update(text="开始推演"),
                   lambda r: r[1][1].update(rect=[1126, 500, 104, 26]),
                   lambda r: r[3][1].update(text="204/205"),
                   lambda r: r[3][1].update(rect=[10, 25, 118, 30]),
                   lambda r: r.pop(1), lambda r: r.reverse(), lambda r: r.append(r[0])]
        with tempfile.TemporaryDirectory() as directory:
            for index, mutate in enumerate(changes):
                with self.subTest(index=index), self.assertRaises(ValueError):
                    drain.read_probe(self.report(directory, probe_body(mutate=mutate)), "AP-5")
            for stage, score in (("AP-5", 0.925990), ("CE-6", 0.997455), ("LS-6", 0.998928)):
                self.assertEqual(drain.read_probe(self.report(directory, probe_body(stage, score)), stage), 205)

    def test_native_matched_probe_accepts_scores_without_extra_cutoff(self):
        # Real AP-5/TL-7 observations plus low-score variants. Text and geometry,
        # callbacks and repeated numbers must still agree at every score.
        with tempfile.TemporaryDirectory() as directory:
            for stage in ("AP-5", "TL-7", "1-7"):
                for score in (0.0, 0.5, 0.843049, 0.925990, 1.0):
                    def mutate(rows):
                        for _, match in rows:
                            match["score"] = score
                    with self.subTest(stage=stage, score=score):
                        report = self.report(directory, probe_body(stage, mutate=mutate))
                        self.assertEqual(drain.read_probe(report, stage), 205)

    def test_probe_rejects_invalid_score_metadata_and_numeric_conflicts(self):
        with tempfile.TemporaryDirectory() as directory:
            for index in range(4):
                for score in (True, None, "0.99", -0.1, 1.01, float("nan"), float("inf")):
                    with self.subTest(index=index, score=score), self.assertRaises(ValueError):
                        body = probe_body(mutate=lambda rows: rows[index][1].update(score=score))
                        drain.read_probe(self.report(directory, body), "AP-5")
            for value in ("205", "205/0", "205/1001", "205/2O5", "-1/205"):
                def mutate(rows):
                    for _, match in rows[2:]:
                        match["text"] = value
                with self.subTest(text=value), self.assertRaises(ValueError):
                    drain.read_probe(self.report(directory, probe_body(mutate=mutate)), "AP-5")

    def test_wrong_cost_never_constructs_runtime_or_navigates(self):
        for stage in ("LS-6", "CE-6"):
            with patch.object(drain, "Runtime") as runtime, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(drain.main(["run", "--stage", stage, "--cost", "30", "--start-at", "home",
                                             "--profile", "test", "--output-dir", "unused"]), 2)
                runtime.assert_not_called()

    def test_runtime_dry_run_failure_never_starts_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tasks").mkdir()
            runtime = object.__new__(drain.Runtime)
            runtime.maa, runtime.profile = "maa", "test"
            runtime.config, runtime.output, runtime.reports = root, root, []
            with patch.object(drain.subprocess, "run", side_effect=drain.subprocess.CalledProcessError(1, "dry-run")) as run:
                with self.assertRaises(drain.subprocess.CalledProcessError):
                    runtime.run(drain.navigation_tasks("AP-5", "home"), "navigation")
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0][-1], "--dry-run")
            task = json.loads(next((root / "tasks").glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(task["tasks"], drain.navigation_tasks("AP-5", "home"))


if __name__ == "__main__":
    unittest.main()
