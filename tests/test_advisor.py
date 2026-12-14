"""Exercise the official Advisor state machine at the RSI parent/design boundary."""
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
import tempfile
from zipfile import ZipFile

from domains.ascendc import advisor, skills
from harness import batch_selection
from harness.runtime import Blocked, read_json, tree_digest, write_json
from harness.deepseek_role import session_catalog


class AdvisorTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "run"
        self.root.mkdir()
        self.parent = self.root / "candidate"
        self.parent.mkdir()
        (self.parent / "kernel.cpp").write_text("void gcd() {}")
        self.folder = self.root / "rounds/002"
        self.folder.mkdir(parents=True)
        digest = tree_digest(self.parent)
        self.row = {"version":"Gcd_round1_v1", "round":1, "digest":digest, "source":"candidate"}
        self.run = SimpleNamespace(root=self.root, state={"round":2, "selection_policy":batch_selection.POLICY,
                                    "top3":[self.row], "baseline":"candidate","baseline_sha256":digest},
                                    config={"operator":"Gcd"}, role=self.role,
                                    library={"mapping":skills.bundled()[1]})
        self.work = self.root / "rounds/001/measure"
        self.work.mkdir(parents=True)
        self.report = {"candidate_sha256":digest, "artifact_dir":str(self.work), "evidence":[]}
        self.calls = []
        self.fail_once = False
        self.supply_csv = False
        self.save_report()

    def save_report(self):
        write_json(self.work.parent / "report.json", {"attempts":[self.report]})

    def role(self, actor, action, work, req, required, stages):
        self.calls.append((actor,action))
        if action == "supplement":
            if self.supply_csv:
                self.csv(work/"op_summary_test.csv")
                return dict(status="completed", detail="test capture", evidence=["op_summary_test.csv"])
            return dict(status="unavailable", detail="test capture unavailable", evidence=[])
        if action == "advisor_tag":
            self.assertTrue(Path(req["advisor_step"]["subskill_path"]).is_file())
            return {"summary":"fixture", "tags":{"domain_tags":["T.Int32"],"symptom_tags":[],
                    "context_tags":[],"evidence":{"T.Int32":"fixture input dtype"}}}
        self.assertEqual(action,"advisor_suggest")
        self.assertGreater(len(read_json(Path(req["advisor_step"]["scored"]))["results"]), 0)
        if self.fail_once:
            self.fail_once = False
            raise Blocked("interrupted role")
        return {"recommendation":"test a vectorized path in kernel.cpp","expected_signal":"lower latency on large cases"}

    @staticmethod
    def csv(path):
        path.write_text("Op Name,Task Type,Task Duration(us),Block Dim,aiv_scalar_ratio\nGcd,AI_VECTOR_CORE,12,4,0.4\n")

    def analyze(self):
        return advisor.for_design(self.run,self.folder,{"baseline_version":self.row["version"]},self.row,None)

    def test_reuse_and_changed_measurement(self):
        self.csv(self.work / "op_summary.csv")
        self.report["evidence"] = ["op_summary.csv"]
        self.save_report()
        advice=self.analyze()
        one=advice[self.row["version"]]
        self.assertEqual(one["profiling_status"], "completed")
        state=read_json(self.root / one["workflow"])
        self.assertEqual(state["phase"],"apply")
        self.assertEqual(state["context"]["profiling_data"]["task_duration_us"],12)
        before=list(self.calls)
        self.assertEqual(self.analyze(),advice)
        self.assertEqual(self.calls,before)
        self.report["observation"]="new evidence"
        self.save_report()
        self.assertNotEqual(self.analyze(),advice)
        self.assertEqual([x[1] for x in self.calls],["advisor_tag","advisor_suggest"]*2)

    def test_move_run_preserves_cached_advice_and_relative_evidence(self):
        self.csv(self.work / "op_summary.csv")
        self.report["evidence"] = ["op_summary.csv"]
        self.save_report()
        advice = self.analyze()
        archived = advice[self.row["version"]]
        for key in ("evidence", "workflow", "scored", "workspace"):
            self.assertFalse(Path(archived[key]).is_absolute())
        with ZipFile(self.root / archived["workspace"]) as archive:
            self.assertIsNone(archive.testzip())
            self.assertTrue(any(name.endswith("baseline_snapshot/code/kernel.cpp") for name in archive.namelist()))
        old = self.root
        self.root = old.parent / "relocated" / "run"
        self.root.parent.mkdir()
        old.rename(self.root)
        self.run.root = self.root
        self.folder = self.root / self.folder.relative_to(old)
        self.assertEqual(self.analyze(), advice)
        self.assertEqual([call[1] for call in self.calls], ["advisor_tag", "advisor_suggest"])
        self.assertTrue(Path(advisor.runtime_advice(self.root, archived)["evidence"]).is_file())

    def test_profile_from_other_kernel_requires_supplement(self):
        path=self.work/"op_summary.csv"
        path.write_text("Op Name,Task Type,Task Duration(us),Block Dim\nOther,AI_CORE,50,4\n")
        self.report["evidence"]=["op_summary.csv"]
        self.save_report()
        row=self.analyze()[self.row["version"]]
        self.assertEqual(self.calls[0],("acceptor","supplement"))
        self.assertEqual(row["profiling_status"],"unavailable")

    def test_supplement_resume(self):
        self.supply_csv=True
        self.fail_once=True
        with self.assertRaisesRegex(Blocked,"interrupted role"):
            self.analyze()
        self.assertEqual(self.analyze()[self.row["version"]]["profiling_status"],"completed")
        self.assertEqual([x[1] for x in self.calls],["supplement","advisor_tag","advisor_suggest","advisor_suggest"])

    def test_missing_data_first_round_and_potential(self):
        self.run.state["round"]=1
        self.assertEqual(self.analyze(),{})
        self.run.state["round"]=2
        self.assertEqual(self.analyze()[self.row["version"]]["profiling_status"],"unavailable")
        with self.assertRaises(Blocked):
            advisor.validate_tags({"domain_tags":["T.Int32"],"context_tags":[],"symptom_tags":["S.X"],
                                   "evidence":{"T.Int32":"code","S.X":"guess"}},False)
        self.run.state.update(top3=[],baseline=None)
        self.assertEqual(self.analyze(),{})

    def test_session_scoped_catalog(self):
        entry={"path":"one","requires":[]}
        def req():return {"role":"implementer","skill_context":{"available_skills":{"a":entry.copy()}}}
        path=self.root/"catalog.json"
        first=req()
        saved=session_catalog(first,"sid",{},path)
        second=req()
        session_catalog(second,"sid",saved,path)
        self.assertEqual(second["skill_context"]["available_skills"],{})
        self.assertEqual(second["skill_context"]["reused_skills"],["a"])
        third=req()
        session_catalog(third,"new",saved,path)
        self.assertIn("a",third["skill_context"]["available_skills"])
