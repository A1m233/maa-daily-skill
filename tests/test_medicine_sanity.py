import copy
import contextlib
import io
import hashlib
import json
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "maa-daily/scripts"))
import medicine_sanity as med
from medicine_policy import inspect_recovery


def event(kind, **data):
    return "Assistant::append_callback | " + kind + " " + json.dumps(data) + "\n"


def report(directory, body):
    data = body.encode()
    path = Path(directory) / "asst.log"
    path.write_bytes(data)
    return {"child_exit_code": 0, "wrapper_exit_code": 0, "evidence": {
        "state": "bounded", "before_size": 0, "after_size": len(data),
        "log_file": str(path), "interval_sha256": hashlib.sha256(data).hexdigest()}}


def scan_body(text="7小时", score=.999, x=850, mutate=None):
    body = event("TaskChainStart", taskchain="Custom", taskid=1)
    for name in ("Dialog", "ExpiryA", "ExpiryB"):
        body += event("SubTaskCompleted", taskchain="Custom", taskid=1, first=[med.MP + "Dialog"],
                      details={"task": name, "action": "DoNothing"})
        if name.startswith("Expiry"):
            actual = mutate(name, text) if mutate else text
            body += (f"PipelineAnalyzer::analyze | OcrDetect {med.MP}{name} "
                     f"[{{ text: {actual}, rect: [ {x}, 346, 90, 24 ], score: {score} }}]\n")
    return body + event("TaskChainCompleted", taskchain="Custom", taskid=1)


class MedicineTests(unittest.TestCase):
    def session_body(self, *, close=True, probe=True, text="7小时", terminal="TaskChainCompleted"):
        from test_drain_sanity import probe_body
        body = scan_body(text=text).replace('"Dialog"', '"ScanDialog"').replace(
            '"ExpiryA"', '"ScanExpiryA"').replace('"ExpiryB"', '"ScanExpiryB"')
        body = body.replace("MaaDailyMedicine@Dialog", "MaaDailyMedicine@ScanDialog").replace(
            "MaaDailyMedicine@Expiry", "MaaDailyMedicine@ScanExpiry")
        # OCR happens before SubTaskCompleted in real logs.
        lines = body.splitlines(keepends=True)
        for i in range(len(lines)-1):
            if "SubTaskCompleted" in lines[i] and "OcrDetect" in lines[i+1]:
                lines[i], lines[i+1] = lines[i+1], lines[i]
        body = "".join(lines[:-1])
        if close:
            body += event("SubTaskCompleted", taskchain="Custom", taskid=1, first=[med.MP+"ScanDialog"],
                          details={"task":"ScanClose", "action":"ClickRect"})
        if probe:
            prepared = probe_body().replace("VerifyAP5", "VerifyStage").replace(
                "MaaDailyCheck@VerifyStage", med.MP+"ScanDialog")
            body += "".join(prepared.splitlines(keepends=True)[1:-1])
        if terminal == "TaskChainError":
            body += event("SubTaskError", taskchain="Custom", taskid=1, first=[med.MP+"ScanDialog"])
        return body + event(terminal, taskchain="Custom", taskid=1)

    def test_combined_session_and_partial_results(self):
        with tempfile.TemporaryDirectory() as directory:
            for close, probe, expected in [(True, True, ("detected", "closed", "prepared")),
                                           (False, False, ("detected", "unknown", "unknown")),
                                           (True, False, ("detected", "closed", "unknown"))]:
                value = report(directory, self.session_body(close=close, probe=probe,
                    terminal="TaskChainCompleted" if probe else "TaskChainError"))
                if not probe:
                    value.update(child_exit_code=1, wrapper_exit_code=1)
                result = med.read_session(value, "AP-5", 1, "ScanDialog")
                self.assertEqual((result["status"], result["cleanup_status"], result["end_at"]), expected)
                self.assertEqual(value["child_exit_code"], 0 if probe else 1)
            unknown = med.read_session(report(directory, self.session_body(text="7天")), "AP-5", 1, "ScanDialog")
            self.assertEqual((unknown["status"], unknown["end_at"]), ("unknown", "prepared"))

    def recovery_body(self, *, entry="ScanRecoveryDialog", stone=False, close=True, probe=True):
        body = self.session_body(close=close, probe=probe,
                                 terminal="TaskChainCompleted" if probe else "TaskChainError")
        if stone:
            # 源石分支不执行药物 OCR，也不能把没有 OCR 当成零库存。
            body = "".join(line for line in body.splitlines(keepends=True)
                           if "ScanExpiry" not in line)
            body = body.replace('"task": "ScanDialog"', '"task": "ScanStoneDialog"')
            body = body.replace('"task": "ScanClose"', '"task": "ScanStoneClose"')
        body = body.replace(med.MP + "ScanDialog", med.MP + entry)
        head, rest = body.split("\n", 1)
        return head + "\n" + event("SubTaskCompleted", taskchain="Custom", taskid=1,
            first=[med.MP + entry], details={"task": entry,
                "action": "ClickSelf" if entry == "ScanRecoveryOpen" else "DoNothing"}) + rest

    def test_recovery_branches_keep_inventory_and_page_results_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            for entry in ("ScanRecoveryOpen", "ScanRecoveryDialog"):
                for stone in (False, True):
                    value = med.read_session(report(directory, self.recovery_body(entry=entry, stone=stone)),
                                             "AP-5", 1, entry)
                    self.assertEqual(value["end_at"], "prepared")
                    self.assertEqual(value["cleanup_status"], "closed")
                    self.assertEqual(value["dialog_type"], "stone" if stone else "medicine")
                    self.assertEqual(value["status"], "unknown" if stone else "detected")
                    self.assertEqual(value["scan_status"], "not_available" if stone else "completed")
                    self.assertTrue(value["reminder_required"])
                    self.assertFalse(value["inventory_complete"])

    def test_stone_close_and_return_failures_never_claim_safe_page(self):
        with tempfile.TemporaryDirectory() as directory:
            for close in (False, True):
                value = report(directory, self.recovery_body(stone=True, close=close, probe=False))
                value.update(child_exit_code=1, wrapper_exit_code=1)
                result = med.read_session(value, "AP-5", 1, "ScanRecoveryDialog")
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(result["end_at"], "unknown")
                self.assertEqual(result["cleanup_status"], "closed" if close else "unknown")
                self.assertEqual(result["execution_status"], "failed")

    def test_recovery_rejects_mixed_branches_confirmation_and_unknown_dialog(self):
        with tempfile.TemporaryDirectory() as directory:
            body = self.recovery_body(stone=True)
            for bad in (body.replace('"ScanStoneClose"', '"ScanClose"'),
                        body.replace('"ScanStoneClose"', '"StoneConfirm"'),
                        body.replace('"ClickRect"', '"ClickSelf"'),
                        body.replace('"ScanStoneDialog"', '"UnknownDialog"')):
                value = med.read_session(report(directory, bad), "AP-5", 1, "ScanRecoveryDialog")
                self.assertEqual(value["end_at"], "unknown")
                self.assertEqual(value["cleanup_status"], "unknown")
            wrong_stage = med.read_session(report(directory, body), "CE-6", 1, "ScanRecoveryDialog")
            self.assertEqual(wrong_stage["cleanup_status"], "closed")
            self.assertEqual(wrong_stage["end_at"], "unknown")

    def test_session_rejects_foreign_actions_wrong_stage_and_changed_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            body = self.session_body()
            for bad in (body.replace('"ClickRect"', '"ClickSelf"'),
                        body.replace('"taskid": 1', '"taskid": 2', 1)):
                value = med.read_session(report(directory, bad), "AP-5", 1, "ScanDialog")
                self.assertEqual(value["end_at"], "unknown")
            value = med.read_session(report(directory, body), "CE-6", 1, "ScanDialog")
            self.assertEqual(value["status"], "detected")
            self.assertEqual(value["end_at"], "unknown")
            evidence = report(directory, body)
            Path(evidence["evidence"]["log_file"]).write_bytes(b"changed")
            self.assertEqual(med.read_session(evidence, "AP-5", 1, "ScanDialog")["scan_status"], "unknown")

    def test_scan_has_one_combined_process_even_when_close_fails(self):
        from drain_sanity import ProcessUnverified
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as directory:
            runtime = Mock(output=Path(directory))
            value = report(directory, self.recovery_body(close=False, probe=False))
            value.update(child_exit_code=1, wrapper_exit_code=1)
            runtime.run.side_effect = ProcessUnverified("runner_failed: 1", value)
            result = med.scan(runtime, "AP-5", 1, dialog_open=True)
            runtime.run.assert_called_once()
            self.assertEqual(runtime.run.call_args.args[0][0]["params"]["task_names"],
                             [med.MP + "ScanRecoveryDialog"])
            self.assertEqual(result["status"], "detected")
            self.assertEqual(result["cleanup_status"], "unknown")
            self.assertTrue((Path(directory)/"medicine-check.json").is_file())

    def test_dry_run_failure_preserves_only_immediately_verified_prepared_page(self):
        from test_drain_sanity import probe_body
        with tempfile.TemporaryDirectory() as directory:
            runtime = Mock(output=Path(directory), title=None)
            pre = report(directory, probe_body().replace("205/205", "16/205"))
            boundary = pre["evidence"]
            attempt = {"child_exit_code": 1, "command": {"subcommand": "run", "dry_run": True},
                       "cli": {"output": "Updating hot update files\nError: Network error\nio: unexpected end of file",
                               "truncated": False},
                       "evidence": {"state": "unchanged", "log_file": boundary["log_file"],
                                    "before_exists": True, "after_exists": True,
                                    "before_size": boundary["after_size"], "after_size": boundary["after_size"]}}
            error = subprocess.CalledProcessError(1, ["maa", "run", "--dry-run"])
            error.report = {"attempts": [attempt]}
            runtime.run.side_effect = [pre, error]
            result = med.scan(runtime, "AP-5", 1)
            self.assertEqual((result["status"], result["end_at"], result["scan_status"]),
                             ("unknown", "prepared", "not_started"))
            self.assertTrue(result["reminder_required"])
            self.assertEqual(result, json.loads((runtime.output / "medicine-check.json").read_text("utf-8")))
            self.assertEqual(runtime.run.call_count, 2)

            for section, key, changed in (("command", "dry_run", False), ("cli", "truncated", True),
                                          ("evidence", "log_file", "other.log"), ("evidence", "before_size", 0),
                                          ("evidence", "state", "bounded")):
                with self.subTest(key=key):
                    unsafe = copy.deepcopy(attempt)
                    unsafe[section][key] = changed
                    error.report = {"attempts": [unsafe, attempt]}
                    runtime.run.side_effect = [pre, error]
                    with self.assertRaises(subprocess.CalledProcessError):
                        med.scan(runtime, "AP-5", 1)
            error.report = {"attempts": [attempt]}
            runtime.run.side_effect = [error]
            with self.assertRaises(subprocess.CalledProcessError):
                med.scan(runtime, "AP-5", 1, dialog_open=True)

    def test_native_day_semantics_not_calendar_days(self):
        for text, expected in (("7小时", 1), ("C7小时", 1), ("59分钟", 1), ("7天", 8), ("1天", 2),
                               ("使用药剂", None), ("", None)):
            self.assertEqual(med.native_expire_days(text), expected)

    def test_positive_expiry_requires_repeated_qualified_geometry(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(med.read_scan(report(directory, scan_body()), 1, "Dialog")["status"], "detected")
            for body in (scan_body(score=.7), scan_body(x=1), scan_body(text="7天"),
                         scan_body(mutate=lambda n, t: "7天" if n.endswith("B") else t)):
                value = med.read_scan(report(directory, body), 1, "Dialog")
                self.assertEqual(value["status"], "unknown")
                self.assertTrue(value["reminder_required"])
                self.assertFalse(value["inventory_complete"])

    def test_scan_rejects_extra_actions_and_changed_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            for body in (scan_body().replace('"DoNothing"', '"ClickSelf"'), scan_body() + scan_body()):
                with self.assertRaises(ValueError):
                    med.read_scan(report(directory, body), 1, "Dialog")
            value = report(directory, scan_body())
            Path(value["evidence"]["log_file"]).write_text("changed", encoding="utf-8")
            with self.assertRaises(ValueError):
                med.read_scan(value, 1, "Dialog")

    def test_no_recovery_callbacks_do_not_prove_zero(self):
        body = event("TaskChainStart", taskchain="Fight", taskid=1) + event("TaskChainCompleted", taskchain="Fight", taskid=1)
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ValueError):
            inspect_recovery(report(directory, body), "AP-5", 1, 1)

    def test_zero_fights_with_valid_expiring_medicine_is_a_distinct_result(self):
        def body(use=1, days=1, expiring=True, count=1):
            values = {"taskchain": "Fight", "taskid": 1}
            return (event("TaskChainStart", **values) +
                    event("SubTaskExtraInfo", **values, what="FightTimes", details={"times_finished": 0}) +
                    event("SubTaskExtraInfo", **values, what="UseMedicine", details={"count": count,
                        "is_expiring": expiring, "medicines": [{"use": use, "inventory": 4, "expire_days": days}]}) +
                    event("TaskChainCompleted", **values))
        with tempfile.TemporaryDirectory() as directory:
            value = inspect_recovery(report(directory, body()), "AP-5", 1, 1)
            self.assertEqual((value["completed_runs"], value["medicine_used"]), (0, 1))
            for options in ({"days": 2}, {"expiring": False}, {"use": 5}, {"count": 2}):
                with self.assertRaises(ValueError):
                    inspect_recovery(report(directory, body(**options)), "AP-5", 1, 1)

    def run_flow(self, readings, use=False, recovery=None, fail=False, max_runs=100, max_phases=5):
        from drain_sanity import run_daily
        sequence = iter(readings)
        calls, saved = [], []
        def fight(params):
            calls.append(("fight", params))
            if fail:
                raise ValueError("fight_failed")
        def recover(params):
            calls.append(("recover", params))
            if isinstance(recovery, Exception):
                raise recovery
            return recovery
        def check():
            calls.append(("check", None))
            return {"status": "detected", "reminder_required": True}
        result = run_daily(lambda: next(sequence), fight, recover, check,
            lambda r: saved.append(copy.deepcopy(r)),
            policy={"mode": "use_and_drain" if use else "off", "medicine_expire_days": 1},
            cost=30, maximum=10, max_runs=max_runs, max_phases=max_phases)
        return result, calls, saved

    def test_no_medicine_nine_runs_never_attempts_ten(self):
        result, calls, _ = self.run_flow([275, 5])
        self.assertEqual([c[0] for c in calls], ["fight", "check"])
        self.assertEqual(calls[0][1]["series"], 9)
        self.assertEqual(calls[0][1]["medicine_expire_days"], 0)
        self.assertEqual(result["status"], "completed_with_reminder")

    def test_zero_fights_but_medicine_then_direct_nine_tail(self):
        result, calls, saved = self.run_flow([5, 275, 5], use=True,
            recovery={"completed_runs": 0, "medicine_used": 3})
        self.assertEqual([c[0] for c in calls], ["recover", "fight", "check"])
        self.assertEqual((calls[0][1]["series"], calls[1][1]["series"]), (10, 9))
        self.assertEqual(calls[1][1]["medicine_expire_days"], 0)
        self.assertEqual((result["completed_runs"], result["medicine_used"]), (9, 3))
        self.assertEqual(result["medicine_goal"], "unknown")
        self.assertTrue(any(s["medicine_used"] == 3 and s["remaining_sanity"] is None for s in saved))

    def test_bulk_partial_then_tail_upgrade_repeats_without_medicine(self):
        result, calls, _ = self.run_flow([35, 275, 125, 5], use=True,
            recovery={"completed_runs": 20, "medicine_used": 6})
        self.assertEqual([c[0] for c in calls], ["recover", "fight", "fight", "check"])
        self.assertEqual([c[1]["series"] for c in calls[:-1]], [10, 9, 4])
        self.assertEqual(result["completed_runs"], 33)

    def test_upgrade_increase_recomputes_and_respects_budget(self):
        result, calls, _ = self.run_flow([35, 135, 15])
        self.assertEqual([c[1]["series"] for c in calls if c[0] == "fight"], [1, 4])
        self.assertEqual(result["remaining_sanity"], 15)
        result, calls, _ = self.run_flow([35, 135], max_phases=1)
        self.assertEqual(result["reason"], "phase_budget_exceeded")
        self.assertNotIn("check", [c[0] for c in calls])

    def test_native_no_progress_is_not_retried_or_proof_of_empty_stock(self):
        result, calls, _ = self.run_flow([5, 5], use=True,
            recovery={"completed_runs": 0, "medicine_used": 0})
        self.assertEqual([c[0] for c in calls], ["recover", "check"])
        self.assertEqual(result["medicine_goal"], "unknown")

    def test_native_cap_or_failure_never_falls_back(self):
        for native, reason, readings in [
            ({"completed_runs": 100, "medicine_used": 1}, "medicine_run_budget_reached", [5, 5]),
            (ValueError("native_failed"), "native_failed", [5]),
            ({"completed_runs": 9, "medicine_used": 1}, "invalid_native_bulk_result", [5]),
        ]:
            result, calls, _ = self.run_flow(readings, use=True, recovery=native)
            self.assertEqual(result["reason"], reason)
            self.assertEqual([c[0] for c in calls], ["recover"])

    def test_insufficient_budget_never_uses_medicine(self):
        result, calls, _ = self.run_flow([5], use=True, max_runs=9)
        self.assertEqual(result["reason"], "budget_below_full_medicine_batch")
        self.assertEqual(calls, [])

    def test_failed_tail_preserves_medicine_but_invalidates_sanity(self):
        result, calls, _ = self.run_flow([5, 275], use=True,
            recovery={"completed_runs": 0, "medicine_used": 3}, fail=True)
        self.assertEqual(result["reason"], "fight_failed")
        self.assertEqual(result["medicine_used"], 3)
        self.assertIsNone(result["remaining_sanity"])
        self.assertEqual([c[0] for c in calls], ["recover", "fight"])

    def test_check_failure_keeps_drain_result_and_unknown_reminder(self):
        from drain_sanity import run_daily
        result = run_daily(lambda: 5, lambda p: None, lambda p: None,
            lambda: (_ for _ in ()).throw(ValueError("scan_failed")), lambda r: None,
            policy={"mode": "off", "medicine_expire_days": 1},
            cost=30, maximum=10, max_phases=5, max_runs=100)
        self.assertEqual(result["status"], "completed_with_reminder")
        self.assertEqual(result["medicine_check"]["status"], "unknown")
        self.assertEqual(result["medicine_check"]["reason"], "scan_failed")

    def test_unified_cli_passes_native_policy_and_zero_medicine_tail(self):
        import drain_sanity as module
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            policy = root / "policy.toml"
            policy.write_text('[expiring_medicine]\nmode="use_and_drain"\nmedicine_expire_days=1\n', encoding="utf-8")
            with patch.object(module, "Runtime") as factory, patch.object(module, "navigate"), \
                    patch.object(med, "preflight"), patch.object(med, "scan", return_value={
                        "status": "detected", "reminder_required": True, "end_at": "prepared"}), \
                    patch.object(module, "read_probe", side_effect=[5, 275, 5]), \
                    patch.object(module, "inspect_recovery", return_value={"completed_runs": 0, "medicine_used": 3}), \
                    patch.object(module, "check_fight") as checked, contextlib.redirect_stdout(io.StringIO()):
                runtime = factory.return_value
                runtime.title = None
                runtime.artifacts.finish.return_value = {"warnings": []}
                runtime.output, runtime.reports = root, []
                code = module.main(["run", "--policy", str(policy), "--stage", "AP-5", "--profile", "test",
                                    "--output-dir", directory])
                self.assertEqual(code, 0)
                fights = [c.args[0][0]["params"] for c in runtime.run.call_args_list
                          if c.args[0][0]["type"] == "Fight"]
                self.assertEqual([(p["series"], p["times"], p["medicine_expire_days"]) for p in fights],
                                 [(10, 100, 1), (9, 9, 0)])
                self.assertTrue(all(p["medicine"] == p["stone"] == 0 for p in fights))
                checked.assert_called_once()
                result = json.loads((root / "result.json").read_text(encoding="utf-8"))
                self.assertEqual((result["completed_runs"], result["medicine_used"], result["end_at"]), (9, 3, "prepared"))

    def test_legacy_run_and_policy_rejected_before_runtime(self):
        import drain_sanity as module
        with patch.object(med, "Runtime") as runtime, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                med.main(["run"])
            runtime.assert_not_called()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "old.toml"
            path.write_text('[expiring_medicine]\nmode="notify"\nmedicine_expire_days=1\n', encoding="utf-8")
            with patch.object(module, "Runtime") as runtime, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(module.main(["run", "--policy", str(path), "--stage", "AP-5",
                                             "--profile", "test", "--output-dir", directory]), 2)
                runtime.assert_not_called()

    def test_graph_has_no_confirmation_or_battle_and_all_edges_closed(self):
        path = Path(__file__).resolve().parents[1] / "maa-daily/assets/medicine-check/tasks.json"
        nodes = json.loads(path.read_text(encoding="utf-8"))
        for name, spec in nodes.items():
            self.assertNotIn("baseTask", spec)
            self.assertEqual(spec["maxTimes"], 1)
            self.assertTrue(all(n in nodes or n == "MaaDailyCheck@VerifyStage" for n in spec["next"]))
            self.assertNotIn("sub", spec)
            self.assertNotIn("onErrorNext", spec)
            if name.endswith(("@Open", "@ScanOpen", "@ScanRecoveryOpen")):
                self.assertEqual(spec["action"], "ClickSelf")
            elif name.endswith(("@Close", "@ScanClose", "@ScanStoneClose")):
                self.assertEqual(spec["action"], "ClickRect")
                self.assertEqual(spec["algorithm"], "MatchTemplate")
                self.assertEqual(spec["specificRect"], [0, 200, 300, 400])
            else:
                self.assertEqual(spec["action"], "DoNothing")

    def test_recovery_graph_has_only_two_guarded_branches(self):
        nodes = json.loads((Path(med.__file__).resolve().parents[1] /
                            "assets/medicine-check/tasks.json").read_text(encoding="utf-8"))
        for entry in ("ScanRecoveryOpen", "ScanRecoveryDialog"):
            self.assertEqual(nodes[med.MP + entry]["next"],
                             [med.MP + "ScanDialog", med.MP + "ScanStoneDialog"])
        for node in ("ScanStoneDialog", "ScanStoneClose"):
            self.assertEqual(nodes[med.MP + node]["template"], ["UseStone.png", "NoStone.png"])
            self.assertEqual(nodes[med.MP + node]["templThreshold"], .8)
        self.assertEqual(nodes[med.MP + "ScanStoneClose"]["next"], ["MaaDailyCheck@VerifyStage"])


if __name__ == "__main__":
    unittest.main()
