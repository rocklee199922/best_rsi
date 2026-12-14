"""Project upstream phase bindings onto the implementer and acceptor."""

from pathlib import Path
import re
from harness.runtime import read_json
from domains.ascendc import cake_materials
from cannbench.diagnostics import classify, latest

ROOT = Path(__file__).resolve().parents[2]
CANNBENCH_REVISION = "fdb5a9e63b2eeffc8fb5d72a79ae2ef71c2c07ac"
CANNBENCH_GUIDES = {
    "ops-direct-invoke-repo-guide": "CANNBench 的接口和验收契约、黑白盒测试、正确性与计时规则。",
    "ops-direct-invoke-engineering": "CANNBench 直调工程、构建和安装；核对提交源码、wheel 和实际加载版本。",
}

SIMT_SKILLS = {"ascendc-simt-best-practices", "ascendc-simt-tiling-design", "simt-codegen"}


def simt_supported(environment):
    # Pinned npu-arch product table and ascendc-simt-best-practices, selection criteria.
    soc = str(environment.get("soc", "")).strip().lower()
    arch = str(environment.get("npu_arch", "")).strip().lower()
    if arch and arch not in {"dav_3510", "3510"}:
        return False
    if soc.startswith(("ascend910", "ascend310", "atlas a2", "atlas a3")) or environment.get("simt_supported") is False:
        return False
    return bool(arch or re.fullmatch(r"ascend950(?:pr|dt)(?:_\d+)?", soc) or soc == "ascend950")


def restrict_target_skills(ctx, environment, tags):
    # Upstream lists alternatives at a phase. Check each skill's declared product and route.
    soc = str(environment.get("soc", "")).strip().lower()
    arch = str(environment.get("npu_arch", "")).strip().lower()
    compatible_soc = bool(re.fullmatch(r"ascend950(?:pr|dt)?(?:_\d+)?", soc))
    if not soc or soc in {"unknown", "未知"}:
        compatible_soc = arch in {"dav_3510", "3510"}
    target_3510 = compatible_soc and arch in {"", "dav_3510", "3510"}
    labels = {str(tag).casefold().replace("_", "-") for tag in tags}
    matmul = any("matmul" in tag or "gemm" in tag for tag in labels)
    tensor_api = bool(labels & {"tensor-api", "tensorapi", "ascendc-tensor-api"})
    eligible = {"ascendc-blaze-best-practice": target_3510 and matmul,
                "ascendc-tensor-api-best-practice": target_3510 and tensor_api and not matmul,
                "ascendc-regbase-best-practice": target_3510 and "regbase" in labels}
    entries = ctx.get("available_skills", {})
    removed = [name for name, allowed in eligible.items() if not allowed and name in entries]
    if removed:
        for name in removed:
            del entries[name]
        for phase in ctx.get("phases", []):
            phase["skills"] = [name for name in phase["skills"] if name not in removed]
        ctx["excluded_by_target"] = sorted(set(ctx.get("excluded_by_target", ())).union(removed))
    return ctx


def request_signals(request):
    signals = set()
    env = request.get("environment") or {}
    report = latest(request)
    outcome = report.get("outcome")
    contract = request.get("cannbench_precision") or {}
    if request.get("specification_output"):
        signals.add("specification-needed")
        if not contract.get("operator_proto"):
            signals.add("description-generation")
        if contract:
            signals.add("benchmark-precision")
    if request.get("reference_output"):
        signals.add("golden-needed")
        if not contract.get("sources", {}).get("golden.py"):
            signals.add("golden-generation")
    if any(str(env.get(k) or "").strip().lower() in {"", "unknown", "未知"} for k in ("soc", "cann", "os")):
        signals.add("environment-check")
    if env.get("ssh_host") or env.get("ssh_alias"):
        signals.add("remote-development")
    last = contract.get("last_attempt") or {}
    failures = last.get("failure_cases") or report.get("failure_cases") or classify(report)
    if (failures.get("precision") or request.get("precision_recovery")
            or (outcome == "precision_failed" and not any(failures.values()))):
        signals.add("precision-failure")
    if failures.get("runtime") or outcome in {"runtime_error", "runtime_failed", "crash", "timeout"}:
        signals.add("runtime-failure")
    if request.get("action") in {"implement", "repair"}:
        extra = (request.get("preflight_feedback") or {}).get("failure_cases", {})
        if extra.get("precision"):
            signals.add("precision-failure")
        if extra.get("runtime"):
            signals.add("runtime-failure")
    if request.get("advisor_profile_probe"):
        signals.add("collect-profile")
    profiling = report.get("profiling")
    if isinstance(profiling, dict) and any(isinstance(p, dict) and p.get("counters") for p in profiling.values()):
        signals.add("profiling-data")
    if report.get("performance") and outcome in {"improved", "no_gain", "regressed"}:
        signals.update(("performance-comparison", "performance-optimization"))
    if request.get("executable") and request.get("evidence_kind") == "device":
        signals.add("device-evaluation")
    return signals


def prepare_role_request(request):
    """Project imported material onto a single RSI role, including older handoffs."""
    cake_materials.restrict_request(request)
    ctx = request.get("skill_context", {})
    if ctx.get("backend") == "ascendc" and not ctx.get("conditional_routing") and request.get("action"):
        directory = request.get("experiment_directory")
        frozen = Path(directory) / "run" / "skills.json" if directory else None
        if frozen and frozen.is_file():
            library = read_json(frozen)
            catalog, mapping = library["catalog"], library["mapping"]
        else:
            catalog, mapping = bundled()
        action = request["action"]
        nodes = {p["node"] for p in ctx.get("phases", [])}
        stages = {"assess": ["review"], "supplement": ["test"]}.get(action, [action])
        if action == "design" and "6" in nodes:
            stages = ["design", "review"] if "0.0" in nodes else ["review"]
        if action in {"design", "assess", "review"} and "4" in nodes and "diagnose" in mapping:
            stages = ["diagnose"]
        if all(stage in mapping for stage in stages):
            tags = [*request.get("tags", []), request.get("operator", ""), request.get("environment", {}).get("soc", "")]
            request["skill_context"] = ctx = context(
                catalog, mapping, stages, tags, request=request,
                cannbench=bool(request.get("precision_repair_protocol")) or "cannbench" in tags,
                precision_diagnosis=bool(request.get("cannbench_precision", {}).get("last_attempt")))
    entries = ctx.get("available_skills", {})
    for phase in ctx.get("phases", []):
        if phase.get("node") != "6" or phase.get("side") != "execute":
            continue
        # CANNBot's parent stage delegates analysis to this subskill. RSI already
        # owns the parent loop, so supply the analysis step's technical material.
        controller = entries.pop("ops-perf-optimize-workflow", {})
        entries.pop("ops-perf-postprocess", None)
        phase["skills"] = ["ops-perf-analysis"]
        phase["instructions"] = ["依据已有 profiling 和用例耗时提出可验证假设，把分析结果交回 RSI。"]
        directory = ROOT / "vendor/cannbot/plugins-official/ops-perf-optimize/skills/ops-perf-analysis"
        entry = entries.setdefault("ops-perf-analysis", {k: controller[k] for k in ("revision", "source") if k in controller})
        entry.update(path=str(directory / "references/analysis-execution.md"), requires=[],
                     description="当前角色使用的瓶颈诊断与优化方案分析资料。")
    if "environment" in request:
        restrict_target_skills(ctx, request["environment"], [*request.get("tags", []), request.get("operator", "")])
    return ctx


def context(catalog, mapping, stages, tags=(), *, cannbench=False, precision_diagnosis=False, request=None):
    skills = catalog["skills"]
    selected = {}
    phases = []
    request = request or {}
    tags = {str(tag).lower() for tag in tags}
    triggers = tags | request_signals(request)
    if precision_diagnosis and not (request.get("cannbench_precision") or {}).get("last_attempt", {}).get("failure_cases") and "runtime-failure" not in triggers:
        triggers.add("precision-failure")
    allow_simt = simt_supported(request.get("environment") or {})
    nodes = {node["id"]: node for node in catalog["nodes"]}
    upstream_only = (mapping.get("designer_skill_policy") == "cannbot-stage"
                     and set(stages) <= {"design", "review", "diagnose"} and "extended-skills" not in tags)
    if upstream_only and precision_diagnosis:
        stages = ["diagnose"]

    def include(name, visiting=()):
        if name in SIMT_SKILLS and not allow_simt:
            return
        if name in selected:
            return
        if name in visiting or name not in skills:
            raise ValueError(f"Invalid CANNBot skill dependency {name}")
        entry = skills[name]
        if cake_materials.from_cake(entry):
            if name not in cake_materials.SKILLS:
                return  # Frozen pre-migration runs can still contain retired entries.
            if name == cake_materials.ADVISOR:
                if "profiling-data" not in request_signals(request):
                    return
                entry = dict(entry, file=cake_materials.ADVISOR_FILE,
                             description=cake_materials.ADVISOR_DESCRIPTION, disable_model_invocation=True)
        for dep in entry["requires"]:
            include(dep, (*visiting, name))
        path = ROOT / entry["file"]
        variant = cannbench and name in CANNBENCH_GUIDES
        if variant:
            path = path.parent.parent / "cannbench" / "SKILL.md"
        if not path.is_file():
            raise ValueError(f"Missing bundled skill {path}")
        selected[name] = {"description": entry["description"], "path": str(path),
                          "requires": entry["requires"]}
        if variant:
            selected[name].update(description=CANNBENCH_GUIDES[name], source="cannbot",
                                  revision=CANNBENCH_REVISION, variant="cannbench")
        elif entry.get("source") == "cannbot-cake":
            selected[name].update(source=entry["source"], revision=catalog["pins"][entry["source"]],
                                  disable_model_invocation=entry["disable_model_invocation"])
        elif Path(entry["file"]).parts[:1] == ("vendor",):
            source = Path(entry["file"]).parts[1]
            if source in catalog.get("pins", {}):
                selected[name].update(source=source, revision=catalog["pins"][source])

    for stage in stages:
        group = mapping[stage]
        for node_id, side in group["phases"]:
            node = nodes[node_id]
            declaration = catalog["bindings"][node_id][side]
            names = declaration["skills"] + declaration.get("skills_by_platform", {"ascend": []})["ascend"]
            if node_id in {"2", "4"} and side == "execute":
                # Both development and repair offer diagnostics only on matching evidence.
                names = [n for n in names if (n != "ascendc-precision-debug" or "precision-failure" in triggers)
                         and (n != "ascendc-crash-debug" or "runtime-failure" in triggers)]
            for name in names:
                include(name)
            field = "approach" if side == "execute" else "procedure"
            phases.append({"node": node_id, "side": side, "title": node["title"],
                           "instructions": node[field], "skills": [n for n in names if n in selected]})
        if not upstream_only:
            extra = group["additional"]
            # Old frozen maps contain unqualified lists. Apply today's triggers only
            # to entries that actually existed in that experiment's frozen list.
            rules = extra if isinstance(extra, dict) else read_json(Path(__file__).with_name("role-map.json"))[stage]["additional"]
            for trigger, names in rules.items():
                if trigger in triggers:
                    for name in names:
                        if isinstance(extra, dict) or name in extra:
                            include(name)
    if cannbench and not upstream_only:
        include("ops-direct-invoke-repo-guide")
        if set(stages).intersection({"implement", "repair"}):
            include("ops-direct-invoke-engineering")
    if "precision-failure" in triggers and set(stages).intersection({"repair","diagnose"}):
        names = [name for name in ("ascendc-precision-debug", "ascendc-op-debug") if name in skills]
        for name in names:
            include(name)
        if not any(p["node"] == "4" and p["side"] == "execute" for p in phases):
            phases.append({"node": "4", "side": "execute", "title": nodes["4"]["title"],
                           "instructions": "按实际失败用例、输出及误差定位原因；必要时请求测试者补测。", "skills": names})
    for rule in (() if upstream_only else mapping.get("conditional", [])):
        if set(rule["stages"]).intersection(stages) and set(rule["tags"]).intersection(tags):
            for name in rule["skills"]:
                include(name)
    instructions = ("按当前任务和上游阶段条件读取对应资料，沿相对路径查参考文件。只采用原生 Ascend C 路线。"
                    + cake_materials.ROLE_SCOPE)
    diagnostics = [name for name in ("ascendc-crash-debug", "ascendc-precision-debug") if name in selected]
    if diagnostics:
        instructions += (" 本次按实测证据读取 " + "、".join(diagnostics) +
                         "。运行异常先查原始日志，精度错误核对 Golden、最小复现和首个差异。"
                         "连带跳过的用例不得当作数值错误。缺证据要注明待补测，禁止臆造根因。"
                         "在 skill_references 中分别写明实际读取的章节及采用的排查步骤。")
    if not allow_simt:
        instructions += " 当前目标未满足 SIMT 硬件条件，采用 SIMD 路线；型号待核实时可查 npu-arch。"
    if any(item.get("source") == "cannbot-cake" for item in selected.values()):
        instructions += (
            " CANNBot-CAKE 条目是本阶段可选资料，按 description 和芯片、工具链选择。"
            "仅在已有 profiling 证据时使用 Advisor 的指标分析资料。"
            "角色调用、工作目录、远端设备分配、构建和正式验收均由本次 RSI 请求指定；"
            "已有测试证据与性能门槛以冻结协议为准。"
        )
    if set(stages).intersection({"specify", "reference", "test"}):
        instructions += (
            " 对冻结规格的 math_semantics.invariants 逐项设计可执行检查。"
            "建立参考时确定误差度量、容差和反例；先验证 Golden 通过且相应反例被拒绝。"
            "验收时对候选执行这些检查并按 invariant_protocol 返回实测误差、容差及证据文件。"
        )
    if cannbench and any(name in selected for name in CANNBENCH_GUIDES):
        if set(stages).intersection({"specify", "reference"}):
            instructions += (" 冻结精度判据时优先核对 cannbench_precision 中当前版本 Runner 的 checker、"
                             "算子阈值覆盖和用例。官方规则缺项应标记待核实；通用精度标准只作辅助交叉检查。")
            if "reference" in stages and (request.get("cannbench_precision") or {}).get("sources", {}).get("golden.py"):
                instructions += " 将 sources 中的官方 golden.py 原样交付到 reference_output，并独立验证。"
        instructions += (" CANNBench 专版按当前任务读取 references 中的 evaluation-contract、precision-and-perf、"
                         "test-framework 或 build-guide。采用资料时在答复的 skill_references 中列出实际使用的"
                         "技能名、章节或参考文件及其影响；未使用可留空。")
    return prepare_role_request({"environment": request.get("environment", {}), "tags": list(tags),
                                 "operator": request.get("operator", ""), "skill_context": {"backend": "ascendc", "conditional_routing": True, "phases": phases,
                                "available_skills": selected, "instructions": instructions}})


def bundled():
    directory = Path(__file__).parent
    return read_json(directory / "catalog.json"), read_json(directory / "role-map.json")
