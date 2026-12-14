from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from harness import meta_agent as meta, meta_validation as validation
from harness.runtime import file_digest, read_json, write_json


class MetaTest(unittest.TestCase):
    def test_global_best_is_strict_and_only_first_place(self):
        state = {"round":1}
        def rank(ver, score, old=()):
            v = {"digest":ver * 12, "version":ver, "score":score}
            return {"admitted":True, "pool":sorted([*old,v],key=lambda a:-a["score"]),
                    "candidate":v}
        first=rank("a",50)
        event=meta.new_champion(state,first)
        self.assertEqual(event["kind"],"first_baseline")
        state.update(top3=first["pool"],round=3,meta_events=[event])
        for score in (49,50):
            self.assertIsNone(meta.new_champion(state,rank("b",score,state["top3"])))
        new=meta.new_champion(state,rank("c",51,state["top3"]))
        self.assertEqual((new["kind"],new["from_round"],new["previous"]["version"]),("new_best",2,"a"))
        self.assertIsNone(meta.new_champion(state,dict(first,admitted=False)))

    def test_one_slot_cannot_change_contract_or_use_unarchived_evidence(self):
        inp={"previous_prompts":{},"evidence":{"original.log":{}}}
        a=dict(decision="propose",reason="e",evidence=["original.log"],role="implementer",action="repair",
               new_text="核实类型签名",metric="invalid_attempts",expected="少一次失败")
        result=meta.validate_reply(dict(a,weights=[0,0]),inp)
        self.assertNotIn("weights",result)
        for change in ({"role":"controller"},{"action":"ranking"},{"evidence":["fake"]},{"metric":"answer_length"}):
            with self.assertRaises(ValueError):
                meta.validate_reply(dict(a,**change),inp)

    def test_policy_is_pinned_per_round_and_only_selected_action(self):
        with TemporaryDirectory() as td:
            root=Path(td)
            slot={"implementer/repair":{"version":"v2","text":"核实签名"}}
            def req(n,act):
                (root/"rounds"/f"{n:03d}").mkdir(parents=True,exist_ok=True)
                r={"round":n,"role":"implementer","action":act,"role_instructions":"原始要求","weights":[70,30]}
                meta.overlay(root,r,{"meta_trial_slots":slot})
                return r
            self.assertEqual(req(1,"implement")["meta_prompt_version"],"original")
            self.assertEqual(req(1,"repair")["role_instructions"],"原始要求\n核实签名")
            slot["implementer/repair"]={"version":"v3","text":"另一版本"}
            self.assertEqual(req(1,"repair")["meta_prompt_version"],"v2")
            row=req(2,"repair")
            self.assertEqual((row["meta_prompt_version"],row["weights"]),("v3",[70,30]))

    def test_review_is_idempotent_and_does_not_edit_run(self):
        with TemporaryDirectory() as td:
            root=Path(td)
            write_json(root/"config.json",{"operator":"demo","meta_command":["custom"],"roles":{"implementer":["unused"]},"timeout_seconds":5})
            work=root/"rounds/001/01-build"
            work.mkdir(parents=True)
            (work/"candidate-build.log").write_text("error: dtype",encoding="utf-8")
            state={"status":"exhausted","round":1,"run_id":"abcd"*8,"candidate_sha256":"12"*32,
                   "config_sha256":file_digest(root/"config.json"),"events":[{"work":"rounds/001/01-build","action":"build"}]}
            write_json(root/"state.json",state)
            reply={"decision":"keep","reason":"specific detail","evidence":["rounds/001/01-build/candidate-build.log"]}
            with patch.object(meta,"model_reply",return_value=reply) as model:
                self.assertEqual(meta.review(root),meta.review(root))
                self.assertEqual(model.call_count,1)
            self.assertEqual(state,read_json(root/"state.json"))

    def test_concise_changes_apply_to_selected_roles_in_one_future_round(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            event_id = "best-r003-abcdef012345"
            folder = root / "meta" / event_id
            folder.mkdir(parents=True)
            work = root / "rounds/003"
            work.mkdir(parents=True)
            evidence = work / "report.json"
            write_json(evidence, {"outcome": "baseline_ready"})
            rel = evidence.relative_to(root).as_posix()
            state = {"run_id": "test", "round": 4, "round_limit": 8}
            write_json(root / "state.json", state)
            write_json(root / "config.json", {"max_rounds":8})
            write_json(work / "prompt-versions.json", {})
            inputs = {"event":{"round":3},"previous_prompts":{},"build_versions":[],
                      "evidence":{rel:{"digest":file_digest(evidence)}}}
            inbox = folder / "input.json"
            write_json(inbox, inputs)
            first = {"role":"implementer","action":"repair","new_text":"构建报类型错误时，核对失败调用的参数类型并记录头文件依据。",
                     "metric":"invalid_attempts","expected":"同一类型构建错误减少","evidence":[rel]}
            second = {"role":"acceptor","action":"test","new_text":"精度失败时，记录首个失败用例、数据类型和报告路径。",
                      "metric":"invalid_attempts","expected":"减少缺少证据的验收","evidence":[rel]}
            raw = {"decision":"propose","reason":"上一轮构建和验收记录缺少定位依据","evidence":[rel],
                   "changes":[first,second]}
            for bad in ([first,first],[dict(first,new_text="长"*111)],[dict(first,evidence=["missing"])]):
                with self.assertRaises(ValueError):
                    meta.validate_reply(dict(raw, changes=bad), inputs)
            answer = meta.validate_reply(raw,inputs)
            answer.update(event=event_id,run_id="test",input_digest=file_digest(inbox))
            receipt = folder / "review.json"
            write_json(receipt,answer)
            with patch.object(meta.outer,"location",side_effect=lambda p: Path(p)==root), patch.object(meta,"active_slots",return_value={}):
                app = meta.apply_run_review(root,receipt,answer)
                self.assertEqual(app["round"],5)
                self.assertEqual(meta.apply_run_review(root,receipt,answer),app)
                self.assertEqual(read_json(root / "state.json"),state)
                self.assertFalse((root / "rounds/004/prompt-versions.json").exists())
                self.assertFalse((root / "rounds/006/prompt-versions.json").exists())
                for item in (first,second):
                    req = {"round":5,"role":item["role"],"action":item["action"],"role_instructions":"原始要求"}
                    meta.overlay(root,req,{})
                    self.assertEqual(req["role_instructions"],"原始要求\n"+item["new_text"])
                other = {"round":5,"role":"implementer","action":"design"}
                meta.overlay(root,other,{})
                self.assertEqual(other["meta_prompt_version"],"original")
                for path in meta.register_role_proposals(receipt,answer):
                    proposal,_=validation.proposal(Path(path))
                    self.assertIn(proposal["slot"], app["slots"])

    def test_validation_needs_two_independent_actual_wins_and_exposure(self):
        control={"exposed":1,"accepted":True,"invalid_attempts":3}
        treatment=dict(control,invalid_attempts=2)
        metric="invalid_attempts"
        self.assertTrue(validation.pair_wins(control,treatment,metric))
        for change in ({"exposed":0},{"accepted":False},{"invalid_attempts":3}):
            self.assertFalse(validation.pair_wins(control,dict(treatment,**change),metric))
        p={"control":control,"treatment":treatment,"seed":"one","fingerprint":"a"}
        with self.assertRaises(ValueError):
            validation.activate(Path("sample"),{}, "v1",[p,p])
        with TemporaryDirectory() as td, patch.object(meta.outer,"store",return_value=Path(td)):
            row={"metric":metric,"old":{"version":"original","text":""},"slot":"implementer/repair","new_text":"证据"}
            other=dict(p,seed="two",fingerprint="b")
            self.assertEqual(validation.activate(Path("sample"),row,"v1",[p,dict(other,treatment=control)]),"not_promoted")
            self.assertEqual(meta.active_slots(),{})
            self.assertEqual(validation.activate(Path("sample"),row,"v1",[p,other]),"active")
            self.assertEqual(validation.activate(Path("sample"),row,"v2",[p,other]),"superseded")
