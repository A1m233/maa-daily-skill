import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_drain_sanity import drain, event, probe_body
import test_medicine_sanity as medicine
import test_stage_runtime as runtime
import stage_title as title


def navigation(stage, *, last=False):
    node, rect = ("LastBattleStageName", [1178, 564, 71, 30]) if last else (
        "SideStoryStage", [53, 218, 65, 32])
    return (event("TaskChainStart", uuid="fixture") +
            event("SubTaskStart", uuid="fixture", subtask="StageNavigationTask") +
            event("SubTaskCompleted", uuid="fixture", details={
                "task": node, "algorithm": "OcrDetect", "action": "ClickSelf",
                "result": {"text": stage, "rect": rect}}) +
            event("SubTaskCompleted", uuid="fixture", subtask="StageNavigationTask") +
            event("SubTaskStart", uuid="fixture", details={"task": "FightBegin", "action": "Stop"}) +
            event("TaskChainCompleted", uuid="fixture"))


def settlement(count):
    return (event("TaskChainStart") +
            event("SubTaskExtraInfo", what="StageDrops", details={
                "stage": {"stageCode": "DS-6"}, "stars": 3,
                "drops": [{"dropType": "NORMAL_DROP", "itemId": "example", "quantity": 1}]}) +
            event("SubTaskExtraInfo", what="FightTimes", details={"times_finished": count, "finished": True}) +
            event("TaskChainCompleted"))


def probe(stage="DS-6", *, exact=False, prefix="N", label="OPERATIONI", stone=None):
    # 复现两块相交的检测框。原生回调只带首项，具名日志带全部候选。
    first = drain.VERIFY
    if stone is None:
        body = event("TaskChainStart", taskchain="Custom")
    else:
        first = medicine.med.MP + "ScanRecoveryOpen"
        combined = medicine.MedicineTests().recovery_body(entry="ScanRecoveryOpen", stone=stone)
        body = combined.splitlines(keepends=True)
        body = "".join(body[:next(i for i, line in enumerate(body) if '"task": "VerifyStage"' in line)])

    def step(node, match, algorithm="OcrDetect"):
        return event("SubTaskCompleted", taskchain="Custom", first=[first], details={
            "task": node, "action": "DoNothing", "algorithm": algorithm, "result": match})

    body += step("VerifyStage", {}, "JustReturn")
    if not exact:
        raw = prefix + stage + "'"
        body += (f"PipelineAnalyzer::analyze | OcrDetect MaaDailyCheck@StageTitleWide "
                 f"[{{ text: {raw}, rect: [ 914, 77, 99, 35 ], score: 0.988321 }}, "
                 f"{{ text: {label}, rect: [ 852, 94, 76, 17 ], score: 0.949315 }}]\n")
        body += step(title.WIDE, {"text": raw, "score": .988321, "rect": [914, 77, 99, 35]})
    body += step(title.EXACT if exact else title.CODE,
                 {"text": stage, "score": .90, "rect": [923, 73, 141, 39]})
    tail = probe_body(stage).replace(drain.VERIFY, first).splitlines(keepends=True)[2:]
    return (body + "".join(tail)).replace('"taskid": 1', '"taskid": 1, "uuid": "fixture"')


class StageTitleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ctx = title.TitleContext("DS-6", "fixture", frozenset({"DS-6"}))

    def report(self, body):
        return medicine.report(self.root, body)

    def snapshot(self, stage, *, conflict=True):
        source, official, _ = runtime.StageTests().bound_config(self.root)
        stages = [{"code": stage}]
        if conflict:
            stages.append({"code": "N" + stage, "apCost": 0})
        (official / "stages.json").write_text(json.dumps(stages), encoding="utf-8")
        (official / "tasks/activity.json").write_text(json.dumps({
            stage + "@SideStoryStage": {"text": [stage]}}), encoding="utf-8")
        nested = drain.isolated_config(source, self.root / "daily", stage, navigation=False)
        return drain.isolated_config(nested, self.root / "run", stage, navigation=False)

    def test_generated_branch_is_local_ordered_and_uses_bound_codes(self):
        stage = "XY-12"
        snap = self.snapshot(stage)
        path = Path("resource/tasks/tasks.json")
        original = (self.root / "daily" / path).read_bytes()
        worker = Mock(stage_config=snap)
        worker.run.return_value = self.report(navigation(stage))
        drain.navigate(worker, stage)
        self.assertEqual(worker.title.device, "fixture")
        self.assertIn("NXY-12", worker.title.codes)
        nodes = json.loads((snap / path).read_bytes())
        self.assertEqual(nodes[drain.VERIFY]["next"], [title.PREFIX + title.EXACT, title.PREFIX + title.WIDE])
        self.assertEqual(nodes[title.PREFIX + title.EXACT], json.loads(original)[drain.VERIFY])
        code = nodes[title.PREFIX + title.CODE]
        self.assertTrue(code["fullMatch"])
        self.assertEqual(code["text"], [stage])
        self.assertEqual(code["roi"], list(title.CODE_ROI))
        self.assertTrue(all(n["action"] == "DoNothing" for n in nodes.values()))
        self.assertEqual((self.root / "daily" / path).read_bytes(), original)
        with self.assertRaisesRegex(ValueError, "known_code_conflict"):
            drain.read_probe(self.report(probe(stage)), stage, title=worker.title)

    def test_cannot_infer_authority_from_prepared_page_or_user_resource(self):
        snap = self.snapshot("XX-6")
        path = snap / "resource/tasks/tasks.json"
        original = path.read_bytes()
        worker = Mock(stage_config=snap)
        drain.navigate(worker, "XX-6", "prepared")
        worker.run.assert_not_called()
        self.assertIsNone(worker.title)
        self.assertEqual(original, path.read_bytes())
        self.assertIsNone(title.title_context(snap, "CE-6", "fixture"))
        (snap / "resource/tasks/overlay.json").write_text(
            json.dumps({"XX-6@SideStoryStage": {"text": ["XX-6"]}}), encoding="utf-8")
        self.assertIsNone(title.title_context(snap, "XX-6", "fixture"))
        with self.assertRaises(ValueError):
            drain.read_probe(self.report(probe()), "DS-6")

    def test_cli_conflict_stops_before_any_battle_or_recovery(self):
        snap = self.snapshot("XY-12")
        with patch.object(drain, "Runtime") as factory, patch("medicine_sanity.preflight"), \
                contextlib.redirect_stdout(io.StringIO()):
            worker = factory.return_value
            worker.output, worker.stage_config, worker.reports = self.root, snap, []
            worker.artifacts.finish.return_value = {"warnings": []}
            worker.run.side_effect = lambda tasks, phase, **kw: self.report({
                "navigation": navigation("XY-12", last=True), "probe": probe("XY-12")}[phase])
            code = drain.main(["run", "--stage", "XY-12", "--cost", "21", "--profile", "test"])
        self.assertEqual(code, 2)
        self.assertEqual([c.args[1] for c in worker.run.call_args_list], ["navigation", "probe"])
        self.assertEqual(json.loads((self.root / "result.json").read_bytes())["reason"],
                         "stage_title_known_code_conflict")

    def test_cli_rechecks_after_bulk_before_tail_and_after_dialog(self):
        snap = self.snapshot("DS-6", conflict=False)
        def reading(sanity, **options):
            return probe(**options).replace("205/205", f"{sanity}/205")
        with patch.object(drain, "Runtime") as factory, patch("medicine_sanity.preflight"), \
                contextlib.redirect_stdout(io.StringIO()):
            worker = factory.return_value
            worker.output, worker.stage_config, worker.reports = self.root, snap, []
            worker.artifacts.finish.return_value = {"warnings": []}
            steps = iter([
                ("navigation", navigation("DS-6")), ("probe", reading(232, exact=True)),
                ("fight", settlement(10)), ("probe", reading(22)), ("fight", settlement(1)),
                ("probe", reading(1)), ("medicine-precondition", reading(1)),
                ("medicine-check", reading(1, stone=False))])
            def run(tasks, phase, **kwargs):
                expected, body = next(steps)
                self.assertEqual(phase, expected)
                return self.report(body)
            worker.run.side_effect = run
            self.assertEqual(drain.main(["run", "--stage", "DS-6", "--cost", "21", "--profile", "test"]), 0)
        self.assertIsNone(next(steps, None))
        result = json.loads((self.root / "result.json").read_bytes())
        self.assertEqual(result["stage_title_rechecks"], 4)
        self.assertEqual((result["completed_runs"], result["remaining_sanity"]), (11, 1))
        self.assertEqual(result["medicine_check"]["page_status"], "prepared")

    def test_changed_stage_after_verified_battle_preserves_count_but_blocks_tail(self):
        def observe():
            body = next(readings)
            return drain.read_probe(self.report(body), "DS-6", title=self.ctx)
        readings = iter([probe().replace("205/205", "232/205"),
                         probe("DS-7").replace("205/205", "22/205")])
        fight = Mock(side_effect=lambda p: drain.check_fight(self.report(settlement(10)), "DS-6", p["times"]))
        scan = Mock()
        result = drain.run_daily(observe, fight, None, scan, lambda r: None,
            policy={"mode": "off", "medicine_expire_days": 1}, cost=21, maximum=10,
            max_phases=5, max_runs=100)
        fight.assert_called_once()
        scan.assert_not_called()
        self.assertEqual((result["status"], result["completed_runs"]), ("stopped", 10))
        self.assertIsNone(result["remaining_sanity"])
        self.assertEqual(result["reason"], "stage_or_page_unverified")

    def test_navigation_requires_independent_selection_and_stop_on_same_device(self):
        normal = navigation("DS-6")
        for body in [normal, navigation("DS-6", last=True)]:
            events = drain._navigation_events(self.report(body), "DS-6")
            self.assertEqual(title.navigation_device(events, "DS-6"), "fixture")
        for bad in (normal.replace("[53, 218, 65, 32]", "[914, 75, 95, 35]"),
                    normal.replace("DS-6", "DS-7"), normal.replace("ClickSelf", "DoNothing"),
                    normal.replace("fixture", "other", 1), normal.replace("Stop", "DoNothing"),
                    normal.replace("SubTaskStart", "SubTaskError", 1)):
            self.assertIsNone(title.navigation_device(drain.recorded_callbacks(self.report(bad)), "DS-6"))

    def test_primary_and_recheck_work_for_multiple_codes_and_post_fight(self):
        for code in ("DS-6", "XY-12", "XY-EX-8"):
            ctx = title.TitleContext(code, "fixture", frozenset({code}))
            for exact, prefix, label in [(True, "", ""), (False, "N", "OPERATIONI"),
                                         (False, "ON", "OPERATION I")]:
                body = probe(code, exact=exact, prefix=prefix, label=label)
                self.assertEqual(drain.read_probe(self.report(body), code, title=ctx), 205)
            self.assertEqual(ctx.rechecks, 2)
            after = probe(code).replace("205/205", "13/205")
            self.assertEqual(drain.read_probe(self.report(after), code, title=ctx), 13)

    def test_rejects_other_codes_truncation_and_unexplained_fragments(self):
        for code, raw in [("DS-6", "DS-60"), ("DS-6", "DS-EX-6"), ("DS-6", "DS-7"),
                          ("DS-6", "XDS-6"), ("1-7", "11-7"), ("2-1", "S2-1")]:
            ctx = title.TitleContext(code, "fixture", frozenset({code}))
            with self.subTest(code=code, raw=raw), self.assertRaises(ValueError):
                drain.read_probe(self.report(probe(code).replace("N" + code, raw)), code, title=ctx)
        ctx = title.TitleContext("DS-6", "fixture", frozenset({"NDS-6"}))
        with self.assertRaisesRegex(ValueError, "known_code_conflict"):
            drain.read_probe(self.report(probe(prefix="ON")), "DS-6", title=ctx)

    def test_recheck_rejects_longer_stage_even_when_both_regions_lost_letters(self):
        ctx = title.TitleContext("DS-6", "fixture", frozenset({"DS-6", "ONDS-6"}))
        for prefix in ("", "N", "ON"):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(ValueError, "known_code_conflict"):
                drain.read_probe(self.report(probe(prefix=prefix)), "DS-6", title=ctx)
        self.assertEqual(ctx.rechecks, 0)

    def test_overlap_must_explain_the_clipped_part_of_the_code(self):
        for rect in ("852, 111, 63, 10", "852, 94, 63, 17", "852, 111, 76, 10"):
            body = probe().replace("852, 94, 76, 17", rect)
            with self.subTest(rect=rect), self.assertRaisesRegex(ValueError, "overlap_unverified"):
                drain.read_probe(self.report(body), "DS-6", title=self.ctx)

    def test_navigation_helper_is_not_a_longer_stage_but_a_stage_task_is(self):
        snap = self.snapshot("GT-5")
        overlay = snap / "resource/tasks/helper.json"
        overlay.write_text(json.dumps({"GTToGT-5": {"text": ["进入"]}}), encoding="utf-8")
        ctx = title.title_context(snap, "GT-5", "fixture")
        self.assertNotIn("GTTOGT-5", ctx.codes)
        self.assertIn("NGT-5", ctx.codes)
        overlay.write_text(json.dumps({"XGT-5@SideStoryStage": {"text": ["XGT-5"]}}), encoding="utf-8")
        self.assertIn("XGT-5", title.title_context(snap, "GT-5", "fixture").codes)

    def test_partial_or_conflicting_evidence_never_licenses_fight(self):
        body = probe()
        row = next(s for s in body.splitlines(keepends=True) if "PipelineAnalyzer" in s)
        for bad in (body.replace(row, ""), body + row, row + body.replace(row, ""),
                    body.replace("OPERATIONI", "DS-8"), body.replace("OPERATIONI", "UNRELATED"),
                    body.replace("852, 94, 76", "852, 94, 50"), body.replace("fixture", "other", 1),
                    body.replace("914, 77, 99", "913, 77, 99", 1),
                    body.replace('"DS-6"', '"DS-7"'), body.replace("205/205", "25/205", 1),
                    body.replace("DoNothing", "ClickSelf", 1),
                    body.replace(json.dumps("开始行动"), json.dumps("行动结束"))):
            self.assertNotEqual(bad, body)
            with self.assertRaises(ValueError):
                drain.read_probe(self.report(bad), "DS-6", title=self.ctx)
        report = self.report(body)
        report["evidence"]["interval_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            drain.read_probe(report, "DS-6", title=self.ctx)
        self.assertEqual(self.ctx.rechecks, 0)

    def test_recovery_precondition_and_both_dialog_exits(self):
        for stone in (False, True):
            worker = Mock(title=self.ctx, output=self.root)
            worker.run.side_effect = lambda tasks, phase: self.report(
                probe(stone=None if phase == "medicine-precondition" else stone).replace("205/205", "13/205"))
            result = medicine.med.scan(worker, "DS-6", 1, cost=21)
            self.assertEqual(result["page_status"], "prepared")
            self.assertEqual(worker.run.call_count, 2)
            self.assertEqual(result["dialog_type"], "stone" if stone else "medicine")
        self.assertEqual(self.ctx.rechecks, 4)
