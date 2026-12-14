"""Validate a prompt overlay with two isolated native runs per trajectory."""
import hashlib
from pathlib import Path
import shutil
from uuid import uuid4

from harness import meta_agent as meta, outer
from harness.operator_loop import OperatorLoop, config_from, initialize
from harness.runtime import Blocked, file_digest, read_json, run_lock, snapshot, staging_directory, tree_digest, write_json


def proposal(path):
    if path.name != "review.json" or not path.is_file():
        raise ValueError("Expected the archived Meta review.json")
    root = next((p for p in path.parents if outer.location(p)), None)
    if not root:
        raise ValueError("Proposal must belong to a local operator run")
    row = read_json(path)
    folder = meta.event_folder(root,row["event"])
    if row.get("changes"):
        raise ValueError("Select the archived review for one role to validate")
    if path.parent != folder:
        role = row["slot"].split("/")[0]
        if path.parent != folder / role:
            raise ValueError("Superseded or unregistered review")
        parent = read_json(folder / "review.json")
        item = next((x for x in parent.get("changes",[]) if x["slot"] == row["slot"]),None)
        if item is None or any(row.get(k) != v for k,v in item.items()) or any(
                row.get(k) != parent.get(k) for k in ("event","run_id","input_digest","decision","reason")):
            raise Blocked("Role proposal differs from the archived Meta review")
    inbox = folder/"input.json"
    if file_digest(inbox) != row["input_digest"] or row["run_id"] != read_json(root/"state.json")["run_id"]:
        raise Blocked("Changed proposal evidence")
    inputs = read_json(inbox)
    if row["decision"] != "propose":
        raise ValueError("No prompt change to validate")
    role,action = row["slot"].split("/")
    parsed = meta.validate_reply(dict(row,role=role,action=action),inputs)
    if parsed["old"] != row["old"] or parsed["slot"] != row["slot"]:
        raise Blocked("Prompt ancestry changed")
    for rel in row["evidence"]:
        if file_digest(root/rel) != inputs["evidence"][rel]["digest"]:
            raise Blocked(f"Archived evidence changed: {rel}")
    return row, inputs["previous_prompts"]


def seed_data(root, slot):
    state, cfg = read_json(root/"state.json"), read_json(root/"config.json")
    if (not outer.location(root) or state["status"] not in ("passed","exhausted")
            or not cfg.get("bootstrap") or cfg["evidence_kind"] != "device"
            or file_digest(root/"config.json") != state["config_sha256"]):
        raise ValueError("Comparison requires a closed native bootstrap device run")
    keys = ["specification", "reference"]
    if state.get("pytorch_reference"):
        keys.append("pytorch_reference")
    base = {key: state[key+"_sha256"] for key in keys}
    for key in base:
        p=root/state[key]
        if (tree_digest(p) if p.is_dir() else file_digest(p)) != base[key]:
            raise Blocked("Frozen contract changed: "+key)
    submission = None
    if slot == "implementer/repair":
        for event in state["events"]:
            if event["action"] == "implement" and event["status"]=="active":
                submission=event
            if event["action"] == "build" and submission:
                out=root/event["work"]/"build/stdout"
                if out.is_file() and read_json(out).get("passed") is False:
                    break
                submission=None
        else:
            raise ValueError("Repair trial needs a recorded failed build")
        if "source" not in submission or tree_digest(root/submission["source"]) != submission["source_digest"]:
            raise Blocked("Failed parent source changed")
        base["failed_parent"]=submission["source_digest"]
    # Distinguish actual trajectories, including identical runs copied under a new name.
    fingerprint=hashlib.sha256(repr(sorted(base.items())).encode()).hexdigest()
    return state,cfg,submission,fingerprint


def prepare_arm(folder, seed, slots, slot, parent, fingerprint):
    if (folder/"run/state.json").exists() and read_json(folder/"run/state.json").get("meta_seeded"):
        if read_json(folder/"origin.json") != {"seed":str(seed),"fingerprint":fingerprint,"slots":slots}:
            raise Blocked("Saved arm belongs to a different comparison")
        return
    s, cfg, _, _ = seed_data(seed,slot)
    with staging_directory(folder.parent,".arm-") as tmp:
        snapshot(seed.parent/"template",tmp/"template",tree_digest(seed.parent/"template"))
        run = tmp/"run"
        run.mkdir()
        final=folder/"run"
        conf=config_from(read_json(tmp/"template/template.json"),folder/"template/template.json")
        conf.pop("environment_command",None)
        # Pin the environment and limits actually used by the archived run.
        for field in ("environment","roles","timeout_seconds","max_build_attempts","build_window_seconds",
                      "max_invalid_attempts","min_gain_pct","min_samples","measurement_protocol","cannbench_listed",
                      "performance_review","knowledge_top_k","variants_per_round","cases"):
            if field in cfg:
                conf[field]=cfg[field]
        conf.update(max_rounds=1,meta_trial_slots=slots,outer_policy=cfg.get("outer_policy",outer.CONTROL),
                    round_archive_relative="knowledge",knowledge_dir=str(final/"knowledge"))
        # Initialize after the atomic rename so every runtime path has its final spelling.
        write_json(run/"setup.json",conf)
        for key,name in (("specification","spec.json"),("pytorch_reference","pytorch_reference.py"),("reference","reference")):
            if key == "pytorch_reference" and not s.get(key):
                continue
            origin=seed/s[key]
            if origin.is_dir():
                snapshot(origin,run/name,s[key+"_sha256"])
            else:
                shutil.copyfile(origin,run/name)
                if file_digest(run/name)!=s[key+"_sha256"]:
                    raise Blocked("Changed seed during copy")
        if parent:
            work=run/"rounds/001/01-implement-seed"
            work.mkdir(parents=True)
            snapshot(seed/parent["source"],work/"submitted",parent["source_digest"])
            design=seed/parent["work"]
            req=design/"role/request.json"
            frozen_plan=(read_json(req).get("design") if req.exists() else None) or read_json(design.parent/"design.json")
            if frozen_plan.get("history_seed"):
                raise ValueError("Replay requires a locally generated design")
            write_json(work.parent/"design.json",frozen_plan)
        write_json(tmp/"origin.json",{"seed":str(seed),"fingerprint":fingerprint,"slots":slots})
        if not folder.exists():
            tmp.rename(folder)
    run=folder/"run"
    if read_json(folder/"origin.json")!={"seed":str(seed),"fingerprint":fingerprint,"slots":slots}:
        raise Blocked("Different interrupted validation")
    if not (run/"state.json").exists():
        initialize(read_json(run/"setup.json"),run)
    state=read_json(run/"state.json")
    if state["events"] or state.get("meta_seeded"):
        raise Blocked("Unexpected state before validation seed commit")
    if file_digest(seed/"skills.json")!=s["skills_sha256"]:
        raise Blocked("Changed archived skill catalog")
    shutil.copyfile(seed/"skills.json",run/"skills.json")
    state["skills_sha256"]=s["skills_sha256"]
    state.update(phase="design", specification="spec.json", reference="reference")
    for key in ("specification", "reference"):
        state[key+"_sha256"] = s[key+"_sha256"]
    if s.get("pytorch_reference"):
        state.update(pytorch_reference="pytorch_reference.py",
                     pytorch_reference_sha256=s["pytorch_reference_sha256"])
    if parent:
        rel="rounds/001/01-implement-seed"
        state.update(phase="build",plan=read_json(run/"rounds/001/design.json"),candidate=rel+"/submitted",
                     candidate_sha256=parent["source_digest"],implementation="Frozen failed candidate for paired validation")
        state["events"].append({"action":"implement","status":"active","work":rel,"source":state["candidate"],
                                "source_digest":state["candidate_sha256"]})
    state["meta_seeded"]=True
    write_json(run/"state.json",state)


def arm_result(folder,seed,slots,slot,parent,fingerprint):
    prepare_arm(folder,seed,slots,slot,parent,fingerprint)
    run=folder/"run"
    with run_lock(run):
        loop=OperatorLoop(run)
        if not loop.state.get("meta_seeded"):
            raise Blocked("Validation seed has not committed")
        while loop.state["phase"]!="done" and len(loop.state["events"])<60:
            loop.run_phase()
            if loop.state["status"]=="blocked":
                raise Blocked(f"Validation blocked in {folder.name}: {loop.state.get('reason')}")
        s=loop.state
        if s["phase"]!="done":
            raise Blocked("Validation phase budget exhausted")
        builds, invalid, exposed = 0, 0, 0
        for event in s["events"]:
            work=run/event["work"]
            req=work/"role/request.json"
            if req.exists():
                data=read_json(req)
                if f"{data['role']}/{data['action']}"==slot:
                    expected=slots.get(slot,{}).get("version","original")
                    if data.get("meta_prompt_version")!=expected:
                        raise Blocked("Treatment provenance mismatch")
                    exposed+=1
            if event["action"]=="build":
                out=work/"build/stdout"
                if not out.exists() or type(read_json(out).get("passed")) is not bool:
                    raise Blocked("No conclusive target compiler verdict")
                builds+=1
                invalid+=int(not read_json(out)["passed"])
            elif event["status"]=="returned":
                invalid+=1
        report=run/"rounds/001/report.json"
        accepted=bool(s.get("top3")) and s["status"]=="passed"
        if accepted:
            attempts=read_json(report)["attempts"]
            last=next((a for a in attempts if a.get("version")==s["top3"][0]["version"]),attempts[-1])
            if last["evidence_kind"]!="device" or set(last["precision"])!=set(loop.config["cases"]) or not all(
                    v.get("passed") is True for v in last["precision"].values()):
                raise Blocked("Missing complete independent device accuracy")
        return {"accepted":accepted,"exposed":exposed,"builds_to_baseline":builds,"steps_to_baseline":len(s["events"]),
                "invalid_attempts":invalid,"state":str(run/"state.json"),"report":str(report) if report.exists() else None}


def pair_wins(control,treatment,metric):
    if not (control["exposed"] and treatment["exposed"] and treatment["accepted"]):
        return False
    return not control["accepted"] or treatment[metric]<control[metric]


def activate(path,row,version,pairs):
    if len(pairs)!=2 or len({p["seed"] for p in pairs})!=2 or len({p["fingerprint"] for p in pairs})!=2:
        raise ValueError("Two distinct trajectories are required")
    if not all(pair_wins(p["control"],p["treatment"],row["metric"]) for p in pairs):
        return "not_promoted"
    with outer.transaction():
        current=meta.active_slots()
        expected={"version":version,"text":row["new_text"],"proposal":str(path)}
        if current.get(row["slot"])==expected:
            return "active"
        if current.get(row["slot"],{"version":"original","text":""})!=row["old"]:
            return "superseded"
        current[row["slot"]]=expected
        write_json(outer.store()/"prompt-policies.json",current)
        return "active"


def validate(path,seeds):
    row,base=proposal(path)
    version=file_digest(path)
    slot=row["slot"]
    inputs=[seed_data(root,slot) for root in seeds]
    if (len({s[0]["run_id"] for s in inputs})!=len(seeds) or len({s[3] for s in inputs})!=len(seeds)):
        raise ValueError("Duplicate experiment or equivalent frozen trajectory")
    if not inputs or len(inputs)>2:
        raise ValueError("Supply one or two trajectories")
    discovery=next(p for p in path.parents if outer.location(p))
    cfg=read_json(discovery/"config.json")
    if any(data[1]["roles"]!=cfg["roles"] or any(data[1]["environment"][k]!=cfg["environment"][k] for k in ("soc","cann")) for data in inputs):
        raise ValueError("Use the same role model, SoC and CANN version as the originating experiment")
    folder=outer.store()/"validations"/"prompts"/version
    folder.mkdir(parents=True,exist_ok=True)
    treatment={**base,slot:{"version":version,"text":row["new_text"],"proposal":str(path)}}
    pairs=[]
    # Serialize native validation on this checkout; the device scheduler still owns the device.
    with run_lock(folder.parent):
        for i,(root,(s,_,parent,fp)) in enumerate(zip(seeds,inputs)):
            one=folder/s["run_id"]
            one.mkdir(exist_ok=True)
            binding=one/"inputs.json"
            facts={"config":s["config_sha256"],"skills":s["skills_sha256"],"template":tree_digest(root.parent/"template"),
                   "fingerprint":fp,"prompt":version}
            if binding.is_file() and read_json(binding)!=facts:
                raise Blocked("Inputs changed since the comparison was prepared")
            write_json(binding,facts)
            receipt=one/"pair.json"
            if receipt.is_file():
                pair=read_json(receipt)
                if pair["fingerprint"]!=fp or pair["seed"]!=str(root):
                    raise Blocked("Archived trial provenance changed")
            else:
                pair={"seed":str(root),"fingerprint":fp}
                for tag in (("control","treatment") if i%2==0 else ("treatment","control")):
                    if tree_digest(root.parent/"template")!=facts["template"]:
                        raise Blocked("Template changed between validation arms")
                    pair[tag]=arm_result(one/tag,root,base if tag=="control" else treatment,slot,parent,fp)
                pair["improved"]=pair_wins(pair["control"],pair["treatment"],row["metric"])
                write_json(receipt,pair)
            pairs.append(pair)
        status=activate(path,row,version,pairs) if len(pairs)==2 else "one_pair_only"
        result={"status":status,"proposal":str(path),"metric":row["metric"],"pairs":pairs}
        write_json(folder/("validation.json" if len(pairs)==2 else "first-pair.json"),result)
        return result


def sweep():
    pending=outer.database().get("prompt_proposals",{})
    if not pending:
        return []
    roots=sorted(p.parent for group in (".rsi/experiments","cannbench/runs")
                 for p in (outer.PROJECT/group).glob("*/run/state.json"))
    results=[]
    for key,digest in pending.items():
        path=Path(key)
        if not path.is_file() or file_digest(path)!=digest:
            results.append({"proposal":key,"status":"changed_evidence"})
            continue
        if read_json(path).get("changes"):
            continue  # The individual role reviews carry the cross-run validation.
        row,_=proposal(path)
        folder=outer.store()/"validations"/"prompts"/digest
        if (folder/"validation.json").is_file():
            results.append(read_json(folder/"validation.json"))
            continue
        if meta.active_slots().get(row["slot"],{"version":"original","text":""})!=row["old"]:
            results.append({"proposal":key,"status":"superseded"})
            continue
        origin=next(p for p in path.parents if outer.location(p))
        origin_cfg=read_json(origin/"config.json")
        chosen, fingerprints, runs=[],set(),set()
        for root in [origin,*roots]:
            try:
                state,cfg,_,fingerprint=seed_data(root,row["slot"])
            except (ValueError,KeyError,OSError,Blocked):
                continue
            if (fingerprint in fingerprints or state["run_id"] in runs or cfg["roles"]!=origin_cfg["roles"]
                    or cfg["environment"]["soc"]!=origin_cfg["environment"]["soc"]
                    or cfg["environment"]["cann"]!=origin_cfg["environment"]["cann"]):
                continue
            fingerprints.add(fingerprint)
            runs.add(state["run_id"])
            chosen.append(root)
            if len(chosen)==2:
                break
        if len(chosen)<2:
            results.append({"proposal":key,"status":"awaiting_trajectories","available":len(chosen),"required":2})
        else:
            try:
                results.append(validate(path,chosen))
            except (ValueError,Blocked,OSError) as error:
                results.append({"proposal":key,"status":"pending_validation","detail":str(error)})
    return results
