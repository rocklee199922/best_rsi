import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from domains.ascendc import skills
from harness import dual_role as dual, experience
from harness.runtime import Blocked, write_json


class DualRoleTest(unittest.TestCase):
    def setUp(self):
        self.state = {"round": 1, "run_id": "unit"}
        self.config = {"cases": ["small", "large"]}

    def rank(self, version, latency, bench=None, *, listed=True):
        self.state.update(candidate="src/" + version, candidate_sha256=version)
        report = {"performance": {k: {"candidate_mean_us": v}
                                  for k, v in zip(self.config["cases"], latency)},
                  "cannbench": {"results": {"candidate": {"score": bench}}}}
        return dual.rank(self.state, report, self.config, listed, version)

    def commit(self, result):
        self.state.update(top3=result["pool"], score_reference=result["reference"])
        self.state["round"] += 1

    def test_weights_stay_comparable(self):
        initial = self.rank("first", (10, 100), 50)
        self.assertEqual(initial["candidate"]["score"], 50)
        self.commit(initial)
        next_result = self.rank("second", (5, 50), 25)
        self.assertAlmostEqual(next_result["candidate"]["score"], .7 * (200/3) + .3 * (100/3))
        self.assertEqual(initial["reference"], next_result["reference"])

    def test_nonlisted_missing_and_zero(self):
        self.assertEqual(self.rank("a", (10, 100), listed=False)["candidate"]["score"], 50)
        with self.assertRaises(Blocked):
            self.rank("a", (10, 100))
        first = self.rank("a", (10, 100), 0)
        self.assertEqual(first["candidate"]["score"], 35)
        self.commit(first)
        self.assertEqual(self.rank("b", (10, 100), 30)["reference"]["bench_score"], 30)

    def test_top_three_and_ties(self):
        for version in ("a", "b", "c"):
            self.commit(self.rank(version, (10, 20), 25))
        self.assertFalse(self.rank("d", (10, 20), 25)["admitted"])
        self.assertFalse(self.rank("b", (3, 5), 80)["admitted"])
        faster = self.rank("d", (5, 10), 50)
        self.assertEqual([x["version"] for x in faster["pool"]], ["d","a","b"])

    def test_hardware_and_stage_before_ranking(self):
        with tempfile.TemporaryDirectory() as t:
            store = Path(t)
            for index, (soc, stage) in enumerate([("B","2"),("A","4")]):
                p = store / "cards" / "test" / (str(index) + ".json")
                p.parent.mkdir(parents=True, exist_ok=True)
                write_json(p, {"scope":{"soc":soc}, "stages":[stage]})
            config = dict(self.config, environment={"soc":"A","cann":"9","os":"linux"},
                          evidence_kind="device", operator="Gcd")
            with patch.object(experience, "Query", side_effect=AssertionError("RAG before gates")):
                self.assertEqual(experience.select(store, config, ["2"], "test", 3, "unit", 2), [])

    def test_role_mapping_and_advisor(self):
        catalog, mapping = skills.bundled()
        self.assertEqual(set(mapping["actors"]), {"implementer","acceptor"})
        self.assertEqual([name for name, x in catalog["skills"].items() if "cannbot-cake/" in x["file"]],
                         ["code-performance-advisor"])
        req = {"operator":"Gcd", "environment":{"soc":"Ascend910_9382"}}
        ctx = skills.context(catalog, mapping, ["review"], ["gcd","profiling-data"], request=req)
        self.assertNotIn("code-performance-advisor", ctx["available_skills"])
        req["measurement"] = {"profiling":{"small":{"counters":{"test":1}}}}
        ctx = skills.context(catalog, mapping, ["review"], ["gcd"], request=req)
        self.assertNotIn("code-performance-advisor", ctx["available_skills"])
        self.assertIn("ops-profiling-report", ctx["available_skills"])

    def test_stage_candidates_follow_product_and_operator(self):
        catalog, mapping = skills.bundled()
        blaze, tensor = "ascendc-blaze-best-practice", "ascendc-tensor-api-best-practice"
        for soc, op, tags, expected in (("Ascend910_9382","Gcd",["blaze","tensor-api"],set()),
                                        ("Ascend950","GroupedMatmul",["matmul"],{blaze}),
                                        ("Ascend950","Exp",["tensor-api"],{tensor})):
            req = {"operator":op, "environment":{"soc":soc}}
            context = skills.context(catalog,mapping,["implement"],tags,request=req)
            self.assertEqual({blaze,tensor} & set(context["available_skills"]), expected)
            self.assertTrue(all(set(phase["skills"]) <= set(context["available_skills"]) for phase in context["phases"]))

    def test_operator_skill_and_trace(self):
        self.state.update(round=4, trace_lanes={"1":[{"version":"r1"}],"2":[{"version":"r2"}]})
        self.assertEqual(dual.parent_for(self.state), {"version":"r1"})
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            report = {"attempts":[{"version":"v1","outcome":"baseline_ready"}], "environment":{"soc":"A"}}
            dual.publish_skill(root, "Gcd", root, self.state, report, {"lesson":"measured","applicability":"A"})
            self.assertEqual(dual.lookup_skill(root, "Exp"), [])
            self.assertIn("measured", dual.lookup_skill(root, "Gcd")[0]["content"])


if __name__ == "__main__":
    unittest.main()

