"""Offline checks for conditional CANNBot diagnostics and preflight isolation."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from cannbench import diagnostics, precision
from domains.ascendc import skills
from harness import batch_selection as batch
from harness.deepseek_role import session_catalog
from harness.operator_loop import OperatorLoop
from harness.runtime import read_json, tree_digest, write_json


PRE, CRASH = "ascendc-precision-debug", "ascendc-crash-debug"


class DiagnosticFeedbackTests(TestCase):
    def setUp(self):
        t = TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.run = self.root / "run"
        self.folder = self.run / "rounds/002"
        self.work = self.folder / "01-implement-1234abcd"
        self.source = self.work / "candidate"
        self.source.mkdir(parents=True)
        (self.source / "kernel.cpp").write_text("unsubmitted source")
        self.config = {"operator": "Gcd", "cases": ["1","2","3","4"],
                       "environment": {"soc":"Ascend910_9382","cann":"9.1.0","os":"Linux"},
                       "evidence_kind":"device", "tags":[], "knowledge_top_k":3, "timeout_seconds":60,
                       "roles":{"implementer":["fake"]}, "measure":["fake","fake",str(self.root/"device.json")]}
        self.state = {"run_id":"unit", "events":[dict(action="implement", status="blocked",
                      work=self.work.relative_to(self.run).as_posix())], "round":2, "attempt":1,
                      "selection_policy":batch.POLICY, "plan":{}, "baseline":None, "candidate":None, "history":[]}
        self.catalog, self.mapping = skills.bundled()
        write_json(self.root / "device.json", {})
        self.directory = self.root / "validation/r2-draft-1234abcd-20261209"
        self.report = self.directory / "measurement/reports/cann_correctness_eval_1.json"
        self.report.parent.mkdir(parents=True)
        (self.report.parent.parent/"exit-code").write_text("1")
        rows = [{"case_id":"gcd_"+str(i+1), "status":"failed" if i<2 else "cascade" if i==2 else "success",
                 "failure_type":status, "error_msg":"unexpected output" if i==0 else ""}
                for i,status in enumerate(["precision_mismatch","compile_runtime_error","cascade_device",None])]
        raw = {"result_stage":"correctness", "operators":[{"operator":"Gcd","rel_path":"gcd",
               "total_cases":4,"cases":rows}], "summary":{"score_valid":True}}
        write_json(self.report, raw)
        from cannbench.adapter import parse_report
        self.result = self.directory / "result.json"
        facts = parse_report(raw,"Gcd",self.config["cases"],1,correctness_only=True)
        write_json(self.result,dict(facts,report=str(self.report),candidate_sha256=tree_digest(self.source)))

    def selected(self, feedback, stage="repair"):
        req = dict(operator="Gcd", environment=self.config["environment"], feedback=feedback, action=stage)
        ctx = skills.context(self.catalog, self.mapping, [stage], request=req, cannbench=True)
        return {PRE,CRASH}.intersection(ctx["available_skills"])

    def test_compile_success_crash_precision_and_mixed(self):
        for stage in ("implement","repair","diagnose"):
            for outcome, expected in (("compile_failed",set()),("qualified",set()),
                                      ("runtime_error",{CRASH}),("precision_failed",{PRE})):
                self.assertEqual(self.selected({"outcome":outcome},stage),expected)
            self.assertEqual(self.selected(diagnostics.draft_feedback(self.run,self.state,self.config),stage),{PRE,CRASH})

    def test_runtime_only_under_precision_failed_and_dtype_exception(self):
        report = {"outcome":"precision_failed","cannbench":{"results":{"candidate":{
            "cases":{"1":{"passed":False,"status":"compile_runtime_error"},
                     "2":{"passed":False,"status":"cascade_device"}}}}}}
        self.assertEqual(self.selected(report), {CRASH})
        self.assertEqual(diagnostics.classify(report,{"1":{"official_message":"精度不达标: dtype 不匹配"}}),
                         {"precision":["1"],"runtime":[],"skipped":["2"]})
        report["cannbench"]["results"]["candidate"]["cases"].pop("1")
        self.assertEqual(self.selected(report), set())

    def test_dual_contract_and_parent_priority(self):
        for role, action in (("acceptor","reference"),("acceptor","assess"),("implementer","design"),
                             ("implementer","repair"),("designer","design"),("tester","reference")):
            req = dict(role=role,action=action,operator="Gcd",feedback={"outcome":"precision_failed",
                       "precision":{"2":{"passed":False,"detail":"wrong"}}})
            precision.attach(req,self.run,self.root/"device.json")
            self.assertIn("runner",req["cannbench_precision"])
            if action != "reference":
                self.assertEqual(req["cannbench_precision"]["last_attempt"]["failure_cases"]["precision"],["2"])
        req = {"parent_measurement":{"outcome":"qualified"},
               "previous_report":{"attempts":[{"outcome":"precision_failed"}]}}
        self.assertNotIn("precision-failure",skills.request_signals(req))

    def test_independent_evidence_is_never_a_score(self):
        hint = diagnostics.draft_feedback(self.run,self.state,self.config)
        self.assertEqual(hint["failure_cases"], {"precision":["1"],"runtime":["2"],"skipped":["3"]})
        self.assertTrue(hint["diagnostic_only"])
        self.assertTrue({"score","performance","speedup_result","potential_result","outcome"}.isdisjoint(hint))
        self.assertIsNone(diagnostics.draft_feedback(self.run,dict(self.state,attempt=2),self.config))
        self.assertIsNone(diagnostics.draft_feedback(self.run,dict(self.state,round=3),self.config))
        self.assertIsNone(diagnostics.preflight(self.run,dict(self.config,operator="Exp"),self.source))
        self.assertIsNone(diagnostics.preflight(self.run,dict(self.config,cases=["1"]),self.source))
        (self.source/"kernel.cpp").write_text("changed")
        self.assertIsNone(diagnostics.draft_feedback(self.run,self.state,self.config))

    def test_tampered_summary_escaped_path_and_invalid_reference(self):
        old = read_json(self.result)
        write_json(self.result,dict(old,cases={}))
        self.assertIsNone(diagnostics.preflight(self.run,self.config,self.source))
        write_json(self.result,dict(old,report=str(self.root/"unrelated.json")))
        self.assertIsNone(diagnostics.preflight(self.run,self.config,self.source))
        write_json(self.result,old)
        raw = read_json(self.report)
        raw["summary"]["reference_invalid_cases"] = 1
        write_json(self.report,raw)
        self.assertIsNone(diagnostics.preflight(self.run,self.config,self.source))

    def test_handoff_to_implementer_and_session_reuse(self):
        loop = OperatorLoop.__new__(OperatorLoop)
        loop.root,loop.config,loop.state = self.run,self.config,self.state
        loop.store,loop.scope,loop.tree = self.root/"knowledge",self.config["environment"],{"nodes":[]}
        loop.library = {"mapping":self.mapping,"catalog":self.catalog}
        loop.uses_cannbench = True
        dest = self.folder/"01-implement-55555555"
        dest.mkdir()
        req = dict(operator="Gcd",round=2,attempt=1,environment=loop.scope)
        def respond(argv,work,logs,timeout,request):
            logs.mkdir()
            self.assertEqual(request["action"],"repair")
            self.assertEqual(request["feedback"]["kind"],"independent_preflight")
            self.assertEqual(request["experience_context"]["stages"],["4"])
            self.assertEqual(set(request["required_diagnostics"]),{PRE,CRASH})
            self.assertTrue((Path(request["candidate"])/"kernel.cpp").is_file())
            self.assertNotIn("code-performance-advisor",request["skill_context"]["available_skills"])
            first = session_catalog(request,"s",{},self.root/"previous.json")
            session_catalog(request,"s",first,self.root/"previous.json")
            self.assertEqual(set(request["skill_context"]["available_skills"]),{PRE,CRASH})
            self.assertIn("当前阶段查询返回", request["role_instructions"])
            return {"summary":"test only","skill_references":[dict(skill=PRE,reference="section",effect="check")],
                    "used_experience_ids":["other-stage","current-stage"]}
        def select(store, config, stages, query, limit, run_id, before_round):
            return [{"id":"current-stage"}] if query == "current-stage" else []
        with (patch("harness.operator_loop.ask",side_effect=respond),
              patch("harness.meta_agent.overlay"),
              patch("harness.operator_loop.experience.select",side_effect=select)):
            changes = loop.implement(self.folder,dest,req)
        self.assertEqual(changes["phase"],"test")
        self.assertEqual(read_json(dest/"role/skill-references.json")["missing_references"],[CRASH])
        audit = read_json(dest/"role/experience.json")
        self.assertEqual(audit["adopted"], ["current-stage"])
        self.assertEqual(audit["looked_up_and_used"], ["current-stage"])
        self.assertEqual([entry["id"] for entry in audit["rejected_claims"]], ["other-stage"])
        self.assertEqual(loop.state["history"],[])
        self.assertFalse((self.folder/"report.json").exists())

    def test_review_preserves_lesson_and_rejects_malformed_card_metadata(self):
        loop = OperatorLoop.__new__(OperatorLoop)
        loop.root, loop.config, loop.state = self.run, self.config, self.state
        loop.config.update(goal="Check Gcd", max_rounds=10)
        loop.state["cards"] = []
        loop.tree = {"nodes": [], "events": []}
        loop.scope, loop.archive = self.config["environment"], self.root / "archive"
        loop.library = {"catalog": {"pins": {}}}
        loop.uses_cannbench = True
        write_json(self.folder / "report.json", {
            "outcome": "precision_failed",
            "attempts": [{"artifact_subdir": "test", "evidence": []}],
        })
        for proposals, reason in (
            ({"evaluated": True, "used_experience_ids": []}, "experiences must be a list"),
            ({"observation": "observed", "action": "repair", "limit": "device",
              "stages": ["4"], "signals": ["precision"], "candidate": "unknown"},
             "Unknown candidate in this round"),
        ):
            with self.subTest(reason=reason):
                lesson = dict(lesson="Evidence summary", applicability="Gcd", next_experiment="Retest")
                with (patch.object(loop, "role", return_value={**lesson, "experiences": proposals}),
                      patch("harness.operator_loop.knowledge.publish") as publish):
                    updates = loop.review(self.folder, self.folder / "review", {})
                archive = read_json(self.folder / "unit-r002.json")
                self.assertEqual(archive["cards"], [])
                self.assertEqual(archive["rejected"][0]["reason"], reason)
                self.assertEqual(publish.call_args.args[3]["lesson"], "Evidence summary")
                self.assertEqual((updates["round"], updates["phase"]), (3, "design"))
