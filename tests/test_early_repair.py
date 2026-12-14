from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from threading import Event
import base64
import gzip
import json
import unittest

from cannbench import adapter, precision_stream
from harness import batch_selection as batch, early_repair
from harness.runtime import read_json, tree_digest, write_json


CASES = [str(i) for i in range(20)]


def report(n):
    rows = [dict(case_id="op_"+k,status="success" if int(k)<n else "failed",
                 failure_type=None if int(k)<n else "precision_mismatch") for k in CASES]
    return dict(result_stage="correctness",summary={},operators=[
        dict(operator="Op",rel_path="op",total_cases=20,cases=rows)])


def row(name,n,speed=None):
    r=dict(digest=name,source=name,version=name,passed_cases=CASES[:n],failed_cases=CASES[n:])
    if speed:
        r.update(case_speedups={k:speed for k in CASES[:n]},subset_speedup=speed)
    return r


class Selection(unittest.TestCase):
    def test_cold_pool_and_lanes(self):
        rows=[row("a",17),row("b",15),row("c",14,1.2),row("d",10,3),row("e",9,10),row("d",10,3)]
        pool=batch.choose_parents([],rows,set(),CASES)
        self.assertEqual([r["version"] for r in pool],["a","b","d"])
        for i,r in enumerate(pool):
            self.assertEqual(batch.eligible_parents(dict(parent_pool=pool,finished_variants=[{}]*i)),[r])
        self.assertEqual(batch.choose_parents([],rows,{"d"},CASES)[-1]["version"],"c")
        self.assertEqual(len(batch.choose_parents([],rows[:2],set(),CASES)),2)
        self.assertEqual(batch.choose_parents([], [row("x",0)],set(),CASES),[])

    def test_never_promote_cold_and_exit_on_full(self):
        with TemporaryDirectory() as t:
            folder=Path(t)/"001"
            folder.mkdir()
            s=dict(round=1,selection_policy=batch.POLICY,plan={},candidate="src",candidate_sha256="one",
                   variants_per_round=1)
            loop=SimpleNamespace(state=s,config=dict(variants_per_round=1,cases=CASES,environment={}))
            attempt=dict(version="v",artifact_dir=str(folder),outcome="precision_failed",
                         precision={k:{"passed":int(k)<8} for k in CASES})
            batch.finish(loop,folder,attempt)
            sel=read_json(folder/"report.json")["selection"]
            self.assertFalse(sel["best_changed"])
            self.assertEqual(sel["after"],[])
            self.assertEqual(sel["parent_pool"][0]["slot_kind"],"accuracy_repair")
            full=dict(row("full",20,1),speedup=1)
            self.assertEqual(batch.breeding_pool(folder.parent/"002",dict(round=2),[],[full],CASES),[full])

    def test_stream_boundary_and_invalid(self):
        for n in (0,9,10,19,20):
            self.assertEqual(precision_stream.verdict(report(n),"Op",CASES),n)
            self.assertEqual(adapter.needs_speed_evidence(dict(selection_policy=batch.POLICY),
                             {k:dict(passed=int(k)<n) for k in CASES}),n>=10)
        data=report(9)
        data["operators"][0]["cases"][10]["failure_type"]="reference_invalid"
        self.assertIsNone(precision_stream.verdict(data,"Op",CASES))
        with TemporaryDirectory() as t:
            root=Path(t)
            (root/"reports").mkdir()
            path=root/"reports/cann_correctness_eval_x.json"
            request=dict(cases=CASES,selection_policy=batch.POLICY,early_precision=True)
            write_json(path,report(9))
            result,_=adapter.read_side(dict(operator="Op"),request,"candidate",root,42)
            self.assertEqual(result["timing_skipped"],"below_half")
            write_json(path,report(10))
            with self.assertRaises(adapter.MeasurementUnavailable):
                adapter.read_side(dict(operator="Op"),request,"candidate",root,42)

    def test_anchor_uses_frozen_invariants(self):
        req = dict(selection_policy=batch.POLICY,required_invariants=["exact"])
        for count in (9,10):
            raw=dict(evidence=["probe.json"],precision={
                k:dict(passed=int(k)<14,detail="official",invariant_checks={
                    "exact":dict(max_error=int(int(k)>=count),tolerance=0,evidence="probe.json")})
                for k in CASES})
            self.assertEqual(adapter.needs_anchor(req,raw),count>=10)
            self.assertEqual(sum(row["passed"] for row in raw["precision"].values()),14)

    def test_recover_only_when_anchor_is_unnecessary(self):
        with TemporaryDirectory() as tmp:
            w = Path(tmp)
            for path in ["candidate", "reference", "torch-reference", "cannbench-candidate/reports"]:
                (w/path).mkdir(parents=True)
            req = dict(selection_policy=batch.POLICY, cases=CASES, bootstrap=True, reference=str(w/"reference"),
                       evidence_kind="device",candidate_sha256=tree_digest(w/"candidate"),baseline_sha256=None)
            path = w/"cannbench-candidate/reports/cann_final_eval_demo.json"
            (w/"cannbench-candidate/exit-code").write_text("1")
            for n in [9,10]:
                payload = report(n)
                payload.update(result_stage="final",contains_performance=True)
                for row in payload["operators"][0]["cases"]:
                    if row["status"]=="success":
                        row["elapsed_us"]=1
                write_json(path,payload)
                raw = adapter.recover_unrankable(dict(operator="Op"),req,w)
                self.assertEqual(raw is None,n>=10)
            (w/"candidate/op.cpp").write_text("changed")
            self.assertIsNone(adapter.recover_unrankable(dict(operator="Op"),req,w))

    def test_overlap_isolated_and_confirmed(self):
        with TemporaryDirectory() as t:
            w=Path(t)
            src=w/"candidate"
            src.mkdir()
            (src/"op.cpp").write_text("original")
            digest=tree_digest(src)
            req=dict(round=1,operator="Op",cases=CASES,candidate=str(src),candidate_sha256=digest)
            started=Event()
            def role(actor,action,folder,task,*args):
                self.assertEqual((actor,action),("implementer","repair"))
                self.assertTrue(task["feedback"]["provisional"])
                (Path(task["candidate"])/"op.cpp").write_text("draft")
                started.set()
                return {"summary":"try fix"}
            def measure():
                log=w/"pair-01"/"ssh.log"
                log.parent.mkdir()
                log.write_bytes(b"RSI_PRECISION "+base64.b64encode(gzip.compress(json.dumps(report(10)).encode()))+b"\n")
                self.assertTrue(started.wait(5))
                return "final"
            self.assertEqual(early_repair.measure(SimpleNamespace(role=role,state={"plan":{}}),w,req,measure),"final")
            self.assertEqual(tree_digest(src),digest)
            evidence=early_repair.feedback(w,req)
            self.assertTrue(early_repair.confirmed(w,evidence,digest))
            self.assertIsNone(early_repair.confirmed(w,evidence,"other"))
            draft=w/"early-repair/candidate/op.cpp"
            draft.write_text("changed")
            self.assertIsNone(early_repair.confirmed(w,evidence,digest))
            draft.write_text("draft")
            evidence["cannbench"]["results"]["candidate"]["cases"]["11"]["passed"]=True
            self.assertIsNone(early_repair.confirmed(w,evidence,digest))
            self.assertIsNone(early_repair.confirmed(w,{"outcome":"qualified"},digest))

