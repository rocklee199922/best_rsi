from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from harness import batch_selection as selection, experience, meta_agent, outer
from harness.operator_loop import OperatorLoop, initialize
from harness.runtime import Blocked, read_json, write_json


class BatchSelectionTest(unittest.TestCase):
    def test_equal_speed_duplicate_and_accuracy(self):
        def item(d,n):
            return {"digest":d,"speedup":n}
        old=[item("a",1.5),item("b",1.4),item("c",1.3)]
        def row(d,n,ok=True):
            return {"speedup_result":item(d,n),"outcome":"qualified" if ok else "precision_failed"}
        self.assertEqual(selection.select(old,[row("d",1.35),row("e",1.28),row("f",1.20)]),
                         [*old[:2],item("d",1.35)])
        self.assertEqual(selection.select(old,[row("d",1.3),row("b",2),row("f",10,False)]),old)
        self.assertEqual(len(selection.select([], [row("a",1),row("b",2,False)])),1)
        self.assertEqual([x["digest"] for x in selection.select(old,[row("x",4),row("y",3),row("z",2)])],["x","y","z"])

    def test_potential_compares_all_full_versions_on_matching_cases(self):
        from statistics import fmean
        cases = [str(i) for i in range(20)]
        def row(name, values):
            ratios = dict(zip(cases, values))
            return dict(version=name, digest=name, case_speedups=ratios, passed_cases=list(ratios),
                        speedup=fmean(values))
        full = [row("a",[1.8]*20),row("b",[1.7]*20),row("c",[1.6]*20),row("d",[2.0]*10+[1.0]*10)]
        def third(partials, used=()):
            return selection.choose_parents(full, partials, used, cases)[2]["version"]
        self.assertEqual(third([row("easy",[1.9]*10),row("nine",[5]*9)]), "c")
        self.assertEqual(third([row("equal",[2]*10)]), "c")
        self.assertEqual(third([row("fast",[2.1]*10),row("faster",[2.2]*10)]), "faster")
        self.assertEqual(third([row("fast",[2.1]*10)], {"fast"}), "c")

    def test_adapter_uses_two_matching_pairs_and_frozen_invariants(self):
        from cannbench import adapter
        from harness.evaluation import summarize
        from unittest.mock import patch
        cases = [str(i) for i in range(20)]
        for mode in ("stable", "changed", "missing", "invariant"):
            with self.subTest(mode=mode), TemporaryDirectory() as t:
                work = Path(t).resolve()
                request = dict(environment={"soc":"fixture"}, selection_policy=selection.POLICY, required_invariants=["exact"],
                               specification=str(work/"spec.json"), bootstrap=False, round=1, attempt=1,
                               cases=cases, cannbench_pair_count=2, baseline_sha256="old", candidate_sha256="new",
                               evidence_kind="fixture")
                write_json(work/"spec.json", {"math_semantics":{"invariants":["exact"]}})
                def run_pair(settings, req, folder, order, names):
                    idx = int(folder.name[-2:])
                    result = {}
                    for side in order:
                        directory = folder/"reports"/side/"reports"
                        directory.mkdir(parents=True)
                        path = directory/"cann_final_eval_demo.json"
                        write_json(path, {"fixture":True})
                        rows = {}
                        for i,k in enumerate(cases):
                            passed = side == "baseline" or i < 10
                            if mode == "changed" and idx == 2 and side == "candidate":
                                passed = 1 <= i <= 10
                            time = (15 if side == "baseline" else 8 + idx) if passed else None
                            if mode == "missing" and side == "candidate" and i == 0:
                                time = None
                            rows[k] = dict(passed=passed,elapsed_us=time,status="success" if passed else "precision_mismatch",perf_score=None)
                        if names and side == "candidate":
                            write_json(directory/"invariants.json", {"names":names,"kinds":["int"],"cases":{
                                k:{"checks":{"int":{"max_error":int(mode=="invariant" and k=="0"),"tolerance":0}}}
                                for k in cases[:10]}})
                        result[side] = dict(score=None, cases=rows, device="npu:0", environment={"soc":"fixture"},
                                            report=path.relative_to(work).as_posix())
                    return result
                with patch.object(adapter, "run_pair", side_effect=run_pair) as run:
                    raw = adapter.measure_candidate({"operator":"demo","device_id":0},request,work)
                tested = summarize(raw,request,{},work)
                self.assertEqual(tested["outcome"], "precision_failed")
                if mode == "stable":
                    self.assertEqual(run.call_count, 2)
                    self.assertEqual(set(tested["performance"]), set(cases[:10]))
                    self.assertEqual(tested["performance"]["0"]["candidate_mean_us"], 9.5)
                else:
                    self.assertFalse(tested["performance"])
                    if mode == "invariant":
                        self.assertFalse(tested["precision"]["0"]["passed"])

    def test_anchor_missing_or_incomplete_blocks_ranking(self):
        with TemporaryDirectory() as t:
            root=Path(t)
            work=root/"slot"
            work.mkdir()
            report={"performance":{"1":{"candidate_mean_us":1}},"precision":{"1":{"passed":True}}}
            with self.assertRaises(Blocked):
                selection.measure(root,work,{},{"cases":["1"]},{},report,"candidate")
            with self.assertRaises(Blocked):
                selection.valid_times({"1":float("nan")},["1"])

    def test_state_machine_six_versions_restart_and_deferred_champions(self):
        self.run_generations(False)

    def test_partial_parent_repairs_all_cases_without_replacing_official_best_early(self):
        self.run_generations(True)

    def test_cold_restart_transitions_to_full(self):
        self.run_generations(True, cold=True)

    def run_generations(self, with_potential, cold=False):
        cases = [str(i) for i in range(20)] if with_potential else ["a","b"]
        with TemporaryDirectory() as tmp, ExitStack() as patches:
            project=Path(tmp)
            root=project/"cannbench/runs/demo/run"
            root.mkdir(parents=True)
            source=project/"source"
            source.mkdir()
            (source/"kernel.cpp").write_text("initial")
            patches.enter_context(patch.object(outer,"PROJECT",project))
            patches.enter_context(patch.object(experience,"shared_store",return_value=project/"knowledge"))
            patches.enter_context(patch.object(meta_agent,"dispatch_pending"))
            hooks=[]
            def ask(cmd,work,logs,timeout,req):
                logs.mkdir(parents=True)
                write_json(logs/"request.json",req)
                n=req["round"]
                v=req["attempt"]
                if cmd[0]=="build-demo":
                    Path(req["artifact"]).write_bytes(b"compiled")
                    (work/"candidate-build.log").write_text("build OK")
                    result={"passed":True,"evidence":["candidate-build.log"]}
                elif cmd[0]=="measure-demo":
                    idx=(n-1)*3+v-1
                    # The first generation establishes three incumbents. Only the
                    # first candidate of the second generation replaces the third.
                    rates = [1.5,1.4,1.3,2.0,1.28,1.2,1.3,1.3,1.8] if with_potential else [1.5,1.4,1.3,1.35,1.28,1.2]
                    us = 100 / rates[idx]
                    pass_count = ([9, 14, 10][idx] if cold and idx < 3 else
                                  10 if with_potential and not cold and idx == 3 else len(cases))
                    anchor={"kind":"native_pytorch","operator":"Demo","latencies_us":{case:100 for case in cases}}
                    write_json(work/"anchor.json",anchor)
                    result={k:req[k] for k in ("evidence_kind","candidate_sha256","baseline_sha256")}
                    result.update(compile={"passed":True,"detail":"build OK"},evidence=["anchor.json"],
                                  pytorch_timing={"kind":"native_pytorch","evidence":"anchor.json"},
                                  precision={k:{"passed":not with_potential or int(k) < pass_count,"detail":"fixture check"} for k in cases},
                                  timings={k:{"candidate_us":[us]*3,"baseline_us":[100]*3} for k in cases},
                                  profiling={k:{"counters":{"ticks":1}} for k in req["cases"]})
                else:
                    action=req["action"]
                    if action=="advisor_tag":
                        result={"summary":"fixture tags","tags":{"domain_tags":["T.FP16"], "symptom_tags":[],
                                "context_tags":[],"evidence":{"T.FP16":"fixture source"}}}
                    elif action=="advisor_suggest":
                        result={"recommendation":"change the layout","expected_signal":"lower latency"}
                    elif action=="supplement" and req.get("advisor_profile_probe"):
                        result={"status":"unavailable","detail":"no profiler in fixture","observation":"fixture",
                                "limitations":"no device","evidence":[]}
                    elif action=="design":
                        self.assertEqual(req["candidate_versions"], [p["version"] for p in req["candidate_parents"]])
                        ids=list(req.get("design_history",{}).get("ids",[]))
                        result={"structure":f"layout-{n}-{v}","hypothesis":"different layout","expected_signal":"latency"}
                        if req.get("advisor_by_parent"):
                            result["advisor_application"]="test the recommended layout"
                        if ids:
                            result["history_check"]={"reviewed":ids,"closest":ids[0],"duplicate":False,"difference":"changed tile"}
                        if req.get("candidate_parents"):
                            result["base_version"]=req["candidate_parents"][0]["version"]
                    elif action in ("implement","repair"):
                        if cold and n == 2:
                            self.assertEqual(action, "repair")
                            self.assertEqual((Path(req["candidate"])/"kernel.cpp").read_text(), f"kernel 1 {[2,3,2][v-1]}")
                        if with_potential and not cold and n == 3 and v == 3:
                            self.assertEqual(action, "repair")
                            self.assertEqual((Path(req["candidate"])/"kernel.cpp").read_text(), "kernel 2 1")
                            self.assertEqual(req["feedback"]["failed_cases"], cases[10:])
                        (Path(req["candidate"])/"kernel.cpp").write_text(f"kernel {n} {v}")
                        result={"summary":"candidate generated"}
                    elif action=="test":
                        result={"observation":"measured","limitations":"fixture"}
                    elif action=="assess":
                        result={"decision":"continue","reason":"complete"}
                    else:
                        result={"lesson":"different tiling","applicability":"fixture","next_experiment":"change tile","experiences":[]}
                write_json(logs/"stdout",result)
                return result
            patches.enter_context(patch("harness.operator_loop.ask",side_effect=ask))
            config=dict(goal="demo",operator="Demo",roles={"implementer":["role"],"acceptor":["role"]},
                        environment={"soc":"cpu-test","cann":"fixture","os":"test"},cases=cases,tags=["vector"],
                        source=str(source),evidence_kind="fixture",measure=["measure-demo"],build=["build-demo"],
                        min_samples=3,max_build_attempts=4,build_window_seconds=100,timeout_seconds=100,
                        max_rounds=3 if with_potential else 2,min_gain_pct=0,max_invalid_attempts=2,knowledge_top_k=0,cannbench_listed=False,
                        knowledge_dir=str(root/"knowledge"))
            initialize(config,root)
            for _ in range(110):
                loop=OperatorLoop(root)  # every step runs from a durable checkpoint
                before=loop.state.get("top3",[])
                action=loop.state["phase"]
                if action=="done":
                    break
                loop.run_phase()
                self.assertNotEqual(loop.state["status"],"blocked",loop.state.get("reason"))
                if action!="review":
                    self.assertEqual(loop.state.get("top3",[]),before)
                else:
                    hooks.append(len(loop.state.get("meta_events",[])))
            self.assertEqual(loop.state["status"],"passed")
            if cold:
                first = read_json(root/"rounds/001/report.json")["selection"]
                self.assertEqual(first["after"], [])
                self.assertFalse(first["best_changed"])
                self.assertEqual([p["version"] for p in first["parent_pool"]],["Demo_round1_v2","Demo_round1_v3"])
                self.assertEqual(hooks[0],0)
                self.assertTrue(read_json(root/"rounds/002/report.json")["selection"]["best_changed"])
                return
            if with_potential:
                second = read_json(root/"rounds/002/report.json")
                partial = second["attempts"][0]
                self.assertEqual(partial["outcome"], "precision_failed")
                self.assertNotIn("speedup_result", partial)
                self.assertEqual(partial["potential_result"]["subset_speedup"], 2)
                seats = second["selection"]["parent_pool"]
                self.assertEqual([p["version"] for p in seats], ["Demo_round1_v1","Demo_round1_v2","Demo_round2_v1"])
                self.assertEqual(second["selection"]["after"][2]["version"], "Demo_round1_v3")
                self.assertFalse(second["selection"]["best_changed"])
                self.assertAlmostEqual(seats[2]["relative_speedup"], 2/1.5)
                third = read_json(root/"rounds/003/report.json")
                self.assertEqual([a["design"]["base_version"] for a in third["attempts"]], [p["version"] for p in seats])
                self.assertEqual(third["selection"]["after"][0]["version"], "Demo_round3_v3")
                self.assertTrue(all(p.get("slot_kind") != "potential" for p in third["selection"]["parent_pool"]))
                self.assertEqual(len(third["attempts"][2]["speedup_result"]["case_speedups"]), 20)
                self.assertEqual(hooks,[1,1,2])
                return
            self.assertEqual(hooks,[1,1])
            for i in (1,2):
                r=read_json(root/"rounds"/f"{i:03d}"/"report.json")
                self.assertEqual(len(r["attempts"]),3)
            self.assertEqual(r["selection"]["replaced"],["Demo_round1_v3"])
            self.assertEqual([i["version"] for i in loop.state["top3"]],["Demo_round1_v1","Demo_round1_v2","Demo_round2_v1"])
            for i in r["attempts"]:
                self.assertEqual(i["speedup_result"]["parent_version"],"Demo_round1_v1")

    def test_geometric_and_bench_scores_cannot_replace_mean_case_speedup(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            work=root/"sample"
            work.mkdir()
            config={"cases":["x","y"],"operator":"Demo"}
            state={"round":1,"candidate":"src","candidate_sha256":"v","config_sha256":"cfg","plan":{}}
            raw={"evidence":["times.json"],"pytorch_timing":{"kind":"native_pytorch","evidence":"times.json"}}
            write_json(work/"times.json",{"kind":"native_pytorch","operator":"Demo","latencies_us":{"x":100,"y":400}})
            report={"precision":{k:{"passed":True} for k in config["cases"]},
                    "performance":{"x":{"candidate_mean_us":50},"y":{"candidate_mean_us":400}},
                    "cannbench":{"results":{"candidate":{"score":0}}}}
            item=selection.measure(root,work,state,config,raw,report,"v1")
            self.assertEqual(item["speedup"],1.5)
            self.assertEqual(item["raw_bench_score"],0)
            report.pop("cannbench")
            self.assertEqual(selection.measure(root,work,state,config,{},report,"v2")["speedup"],1.5)
            report["precision"]["x"]["passed"]=False
            with self.assertRaises(Blocked):
                selection.measure(root,work,state,config,raw,report,"bad")
            report["precision"]["x"]["passed"]=True
            write_json(work/"times.json",{"kind":"native_pytorch","operator":"Demo","latencies_us":{"x":1,"y":1}})
            with self.assertRaises(Blocked):
                selection.measure(root,work,state,config,raw,report,"tampered")

    def test_all_fail_and_second_or_third_sibling_becomes_only_champion(self):
        from types import SimpleNamespace
        for outcomes in (["compile_failed","precision_failed","duplicate_source"],["qualified"]*3):
            with self.subTest(outcomes=outcomes), TemporaryDirectory() as t:
                folder=Path(t)
                state={"round":1,"plan":{},"finished_variants":[]}
                loop=SimpleNamespace(state=state,config={"cases":["x"],"environment":{}})
                for i,outcome in enumerate(outcomes):
                    work=folder/f"test{i}"
                    work.mkdir()
                    state["plan"]={"structure":str(i)}
                    row={"artifact_dir":str(work),"outcome":outcome,"version":f"v{i}"}
                    if outcome=="qualified":
                        row["speedup_result"]={"version":f"v{i}","speedup":i+1,"score":i+1,"digest":f"{i}"*12}
                    state.update(selection.finish(loop,folder,row))
                report=read_json(folder/"report.json")
                sel=report["selection"]
                if outcomes[0]=="qualified":
                    self.assertEqual([v["version"] for v in sel["after"]],["v2","v1","v0"])
                else:
                    self.assertEqual(sel["after"],[])
                self.assertEqual(sel["best_changed"],outcomes[0]=="qualified")

    def test_smaller_batch_still_retains_three_incumbents(self):
        from types import SimpleNamespace
        from harness.operator_loop import config_from
        with TemporaryDirectory() as tmp:
            folder=Path(tmp)
            old=[{"version":str(i),"digest":str(i),"speedup":4-i} for i in (1,2,3)]
            state={"round":2,"top3":old,"plan":{},"variants_per_round":1,"finished_variants":[]}
            cfg={"variants_per_round":1,"cases":["a"],"environment":{}}
            row={"artifact_dir":str(folder),"version":"failed","outcome":"compile_failed"}
            result=selection.finish(SimpleNamespace(state=state,config=cfg),folder,row)
            self.assertEqual(result["phase"],"review")
            self.assertEqual(read_json(folder/"report.json")["selection"]["after"],old)
            for count in (0,4,True):
                with self.assertRaisesRegex(ValueError,"variants_per_round"):
                    config_from({"bootstrap":True,"goal":"fixture","operator":"x","tags":["x"],"cases":["x"],
                                 "evidence_kind":"fixture","roles":{"implementer":["exe"],"acceptor":["exe"]},
                                 "variants_per_round":count},folder/"template.json")
