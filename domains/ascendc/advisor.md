# 迭代阶段的性能分析

第 2 轮起，存在可用的全精度父版本时，RSI 在设计动作之前调用固定提交 `791c7a52b7fd8cf3db5026270454161625675cb3` 的 CAKE code-performance-advisor。每个可选父版本按源码和测量证据单独分析。同轮变体、重试和续跑复用 `run/rounds/NNN/advisor/` 中已完成的建议。首轮、无基线的生成和潜力位的精度修复沿用原流程。

引擎执行 INIT → TAG → SCORE → ROUTE → SUGGEST。实现者按 code_tag 子技能生成有证据的标签，官方引擎对规则评分并选择 suggest、deep_research 或 algorithm_redesign。建议在 APPLY 边界写入设计请求；实现者的设计答复须说明如何应用建议。后续实现、构建、真机复验和选拔沿用 RSI。引擎的工作目录、规则索引和源码快照都在当前实验中。上游 workflow.py 有三个适配点：Windows 主机名、独立工作区与规则索引、区分算子名与 profiling 内的内核符号。

引擎使用 Python 及 pandas。默认使用 RSI 的 Python，可用环境变量 `RSI_ADVISOR_PYTHON` 指定，也可在本机项目的 `.rsi/advisor-python.txt` 写入包含 pandas 的解释器路径。DeepSeek、Codex 和文件交接使用同一引擎；DeepSeek 的持久实现者会话另按会话去重已投递的技能目录。

测量适配器可以在父版本的 `profiling[case].op_summary_csv` 指向本次 `evidence` 内的原始 CSV，并用 `kernel_name` 标明实际的候选内核。没有可核实的 CSV 时先通过可选的 `supplemental_tests.advisor_profile` 命令或原验收者发起补测。返回 completed 时需附工作目录内的一份 op_summary*.csv；编译后的内核符号可通过 `profile_kernel_name` 返回。无法采集时记录 unavailable 和原因；实现者只能根据源码提出假设。查看每次分析的 inputs.json、官方 workflow_state.json、scored_results.json 和 advice.json 可追溯证据与采用的路由。
