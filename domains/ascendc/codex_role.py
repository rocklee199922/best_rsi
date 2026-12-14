"""Run one RSI role in a fresh Codex CLI session."""

import json
import os
from pathlib import Path
import subprocess
import sys


INSTRUCTIONS = {
    "advisor_tag": "执行 Advisor code_tag，返回 summary 与有证据的 tags 对象。",
    "advisor_suggest": "执行本次 Advisor 路由指定的子技能，返回 recommendation 和 expected_signal。",
    "assess": "根据 design 和 measurement 判断证据是否充分。decision 填 accept 表示接受结论并结束本轮，repair 表示证据支持修改代码，或填写 available_tests 中一个补测名称。mapping_ab 用原版本切换 row-major 和 lcm，AB/BA 各三对，仅适用于支持双模式的版本。reason 写明依据或补测要回答的具体问题。固定晋级门槛由 harness 判定。",
    "supplement": "结合 question、result 和原始文件回答补测问题。observation 和 limitations 均为非空字符串，明确说明实际取得的数据。",
    "specify": "从 goal 和实测 environment 提炼机器可读的算子契约。使用 ops-spec-gen，写入 specification_output 指定的 UTF-8 JSON 文件。记录数学公式、类型、形状、累加精度、边界、独立参考和验收条件。当前环境检查资料用于核验已探测事实。输出 summary。",
    "reference": "按冻结的 specification 在 reference_output 中交付 golden.py。若 cannbench_precision.sources 提供官方 golden.py，则原样复用；需要生成时创建独立 PyTorch 参考。遵循 goal 中的命令行、数据和报告契约。覆盖全部 cases，依据规格判定精度。输出 summary。",
    "design": "只设计本轮算子结构。读 baseline、环境、上一轮报告与相关经验，说明数据流、多核和 tiling、待验证假设及预期 profiling 信号。输出 structure、hypothesis、expected_signal。如需要从更早的候选源码分支，可另填 candidate_versions 中的 base_version，默认从当前基线开始。",
    "implement": "按 design 实现原生 Ascend C。只改 candidate 中的算子实现或必要构建接入，保持任务输入、Golden 和测试合同。输出 summary。",
    "repair": "在上次候选上按 feedback 的编译、精度或性能证据修复，保持本轮设计目标。只改 candidate。输出 summary。",
    "test": "读取 harness 独立测量结果及原始文件。observation 和 limitations 均为非空 JSON 字符串。说明精度、逐例时延、profiling、Roofline 完整性和可验证的瓶颈线索。",
    "review": ("读取整轮 report 和 trajectory，输出三个非空字符串 lesson、applicability、next_experiment。另输出 experiences 数组；可为空。"
               "每条经验包含 stages（CANNBot 使用阶段编号字符串数组，可多选）、kind（build/correctness/performance）、"
               "signals（可在后续任务中匹配的具体接口、错误词或优化手段）、observation（实测事实）、action（建议）、"
               "limit（适用条件、测量协议和不确定性）、candidate 和 evidence（原始证据相对路径数组）。"
               "候选和证据从 experience_sources 选择。只保留有实证、可复用的结论，遇到相反证据要说明限制，"
               "可用 conflicts_with 列出与观察矛盾的既有卡号。")
}


def main():
    import argparse
    cli = argparse.ArgumentParser()
    cli.add_argument("--model", help="pin the model for a dedicated role or A/B trial")
    args = cli.parse_args()
    request = json.load(sys.stdin.buffer)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from domains.ascendc.skills import prepare_role_request
    prepare_role_request(request)
    action = request["action"]
    if "experience_context" in request:
        request.pop("knowledge", None)
    build_instruction = ""
    instructions = request.pop("role_instructions", None)
    if action == "design" and instructions:
        instructions = INSTRUCTIONS[action] + "\n" + instructions
    if request.get("target_build") and not instructions:
        build_instruction = ("你的候选由 RSI 代你在目标服务器编译并链接。提交后构建日志会在失败时回传给你，"
                             "请读取 feedback 指向的实际日志后修复。构建通过后，测试者接收同一可执行文件。")
    prompt = ((instructions or INSTRUCTIONS[action]) + build_instruction + "\n当前阶段和跳转由外层 RSI 控制。按需读取 skill_context 中绑定的原文和引用，"
              "其中 goal 和 environment 是上游指令引用的需求和环境输入。按本地环境与包内资料完成任务。"
              "以 phases 中各阶段的触发条件为准。保持原生 Ascend C。最后只输出一个 JSON 对象，"
              "experience_context 是 RSI 历史经验补充；按当前证据判断是否适用。可按需由 trace 与 evidence 查原始轨迹，或用 lookup 追加检索。"
              "输出实际采用的 used_experience_ids 数组（可为空），另附实际读取的 skills_read 名称列表。\n" +
              json.dumps(request, ensure_ascii=False))
    probe = action == "supplement" and "result" not in request
    mode = "workspace-write" if probe or request.get("advisor_profile_probe") or action in ("specify", "reference", "implement", "repair") else "read-only"
    output = Path.cwd() / "role-answer.json"
    command = ["codex", "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox", mode,
               "--output-last-message", str(output)]
    if "bootstrap" in request:
        command.extend(("-c", 'web_search="disabled"'))
    env = {k: v for k, v in os.environ.items() if not k.startswith("RSI_AUTH_")}
    if os.name == "nt" and env.pop("CODEX_WINDOWS_REGISTERED_CORE", None):
        # A standalone role is not a registered desktop executor.
        env.pop("CODEX_APP_TOOLS_PIPE_PATH", None)
        env.pop("CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY", None)
        command.extend(("--disable", "unified_exec"))
    if model := args.model or env.get("RSI_ROLE_MODEL"):
        command.extend(("--model", model))
    if effort := env.get("RSI_ROLE_REASONING_EFFORT"):
        command.extend(("-c", "model_reasoning_effort=" + json.dumps(effort)))
    code = subprocess.run([*command, "-"], input=prompt.encode(), stdout=sys.stderr.buffer, env=env).returncode
    if code:
        return code
    answer = json.loads(output.read_text(encoding="utf-8"))
    text_fields = {"test": ("observation", "limitations"),
                   "supplement": ("observation", "limitations"),
                   "review": ("lesson", "applicability", "next_experiment")}
    for field in text_fields.get(action, ()):
        value = answer.get(field)
        if isinstance(value, (dict, list)) and value:
            answer[field] = json.dumps(value, ensure_ascii=False, indent=2)
    sys.stdout.buffer.write(json.dumps(answer, ensure_ascii=False).encode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
