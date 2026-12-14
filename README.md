# best_rsi

**用两个角色在昇腾真机上迭代 Ascend C 算子。** 实现者编写和修复代码，验收者独立检查精度与性能。Python 驱动程序保存每次尝试的源码、测试证据和入选原因，决定下一轮从哪些版本继续。

仓库包含 **55 个 CANNBench 算子模板**，每个模板有 **20 个用例**。你可以先在本地验证模板和选择规则，再接入模型与 Ascend 设备。文中的速度示例仅用于说明算法。

[快速开始](#快速开始) · [候选选择](#候选选择) · [知识复用](#知识复用) · [实验记录](#实验记录) · [目录与入口](#目录与入口)

## 一轮实验如何运行

```mermaid
flowchart TD
    T["任务模板<br/>算子定义 · 用例 · 构建骨架"] --> F["冻结规格与验收条件"]
    F --> P["选择本轮父版本"]
    P --> A["实现者<br/>设计、编码、远端构建"]
    A --> B{"编译与链接成功？"}
    B -- 失败日志 --> A
    B -- 成功 --> C["验收者<br/>独立验收与计时"]
    C --> D["归档本次源码、精度和逐例耗时"]
    D -- 本轮仍有变体 --> A
    D -- 本轮结束 --> E["去重、排名并选择下一轮父版本"]
    E -- 尚有预算 --> P
    E -- 停止 --> R["当前最佳、轮报告和完整进化树"]
    D --> K["本地经验库与算子专属 Skill"]
    K -. 按阶段和问题检索 .-> A
    K -. 验收经验 .-> C
```

| 环节 | 负责内容 | 留下的证据 |
| --- | --- | --- |
| 实现者 | 从任务约束形成方案，编写 Kernel、Host 和绑定代码，在目标机处理构建失败 | 设计、候选源码、构建产物和日志 |
| 验收者 | 维护参考实现，按冻结用例复验，分析失败和性能差异，按需补测 | 精度结果、计时记录、失败原因 |
| 驱动程序 | 管理交接、轮次预算、候选池、经验检索与状态恢复 | 每轮报告、父子关系、当前最佳及运行状态 |

## 快速开始

### 1. 仅在本地验证

建议使用 Python 3.11 或更高版本。Windows 用户请选用较短的工作目录。以下命令不需要模型密钥和昇腾设备。

```sh
git clone https://github.com/rocklee199922/best_rsi.git
cd best_rsi
python rsi.py --help
python rsi.py validate-template cannbench/softmax-dual-clean
python -m unittest discover -s tests
```

模板校验会检查定义和文件结构。连接设备、编译和运行算子需要完成后续配置。

### 2. 配置模型和设备

- **本机**需要 Python 和 OpenSSH。随包模板通过 DeepSeek Harness 的本地 MCP 桥接服务运行角色。请先在客户端配置可用模型，并开启桥接服务。模型凭据保留在客户端。
- **目标机**需要可用的 Ascend 设备、CANN、PyTorch、torch_npu 和与模板版本匹配的 CANNBench Runner。测试脚本涉及 YAML 时还需要 PyYAML。参考 [Softmax 构建依赖](cannbench/templates/softmax-dual-clean/scaffold/requirements.txt) 核对环境。
- **连接**使用 SSH 别名和免交互认证。首次连接前核对服务器公钥。建议使用隔离的工作目录与权限受限的测试账号，运行过程中会编译和执行模型生成的代码。

以 [Softmax 模板](cannbench/templates/softmax-dual-clean/) 为例，先复制到 Git 已忽略的本地目录。

```sh
python -c "import shutil; shutil.copytree('cannbench/templates/softmax-dual-clean', 'cannbench/templates/local-softmax')"
```

在 `cannbench/templates/local-softmax/` 中编辑三个文件。默认值包含无效域名和占位符，避免在尚未配置时误连设备。

| 文件 | 需要填写或核实的内容 |
| --- | --- |
| `template.json` | 在两个角色的命令中替换 `PROVIDER_NAME` 和 `MODEL_NAME`。按目标机核实 `environment`、测量协议和 `max_rounds`。建议首次联调用 1 轮。 |
| `cannbench.json` | 配置 `ssh_host`、远端 Runner 目录 `checkout`、`device_id`，按需填写 `env_script` 和 `library_dirs`。核实 `runner_revision`、`build_soc` 和 `task_dir`。 |
| `device-pool.json` | 填写相同的 SSH 别名和允许分配的设备编号。仅列入自己有权限使用的设备。 |

### 3. 启动、查看与恢复

```sh
python rsi.py validate-template cannbench/local-softmax
python rsi.py start cannbench/local-softmax demo
```

`start` 会创建实验快照、调用模型并使用设备。用另一个终端查看运行状态。

```sh
python rsi.py status cannbench/runs/demo/run
```

仅在原驱动已经退出、需要继续同一次实验时执行恢复命令。

```sh
python rsi.py resume cannbench/runs/demo/run
```

## 候选选择

一轮默认尝试 3 个变体，可通过 `variants_per_round` 设为 1 至 3。框架区分两个问题。**当前哪个版本可以交付？下一轮值得修复哪个版本？** 两者可以有不同的答案。

| 情况 | 全局最佳 | 下一轮父版本 |
| --- | --- | --- |
| 还没有版本全过 | 保持为空 | 前两席优先修复通过用例最多的不同源码。第三席从其余至少通过一半用例的候选中寻找速度潜力。 |
| 已有版本全过 | 从全过版本中按平均加速比选择 | 前两席保留合格快版本。第三席允许一个有证据的潜力版本进入修复，否则使用全过第三名。 |
| 源码重复或速度持平 | 同一份源码不重复占位，同速优先保留已入选版本 | 轮末合并候选，减少变体提交顺序对选择的影响。 |

**加速比如何计算？** 对随包模板新建的 CANNBench 实验，每个用例用官方报告中的基准耗时 `baseline_perf_us` 除以候选实测耗时，再对各用例的比值取等权算术平均。原始 CANNBench 分数单独保存在 `raw_bench_score`。使用其他测量适配器时，按运行配置和记录的选择策略核对参考基线。

例如，两个用例的基准耗时分别为 100、40 µs，候选耗时为 80、20 µs，那么平均加速比为 `(100/80 + 40/20) / 2 = 1.625×`。它反映的是逐例等权比较。

**潜力位如何避免误晋级？** 假设已有全过版本，某变体通过 12/20。框架只取这 12 个相同用例，与历史全过版本逐一比较。只有在该子集上胜过所有全过版本，才有资格竞争潜力位。潜力版本只有一次派生修复机会，子代必须重测全部 20 个用例。部分通过的结果不会成为全局最佳。

实现见 [候选选择](harness/batch_selection.py) 与 [主循环](harness/operator_loop.py)。

## 知识复用

框架把领域文档、实验经验和单个算子的迭代记录分开处理，避免把全部历史材料塞进每次角色请求。

| 来源 | 选择方式 | 入口 |
| --- | --- | --- |
| CANNBot 及配套 Skill | 角色动作先映射到工作流阶段及执行、验证侧，再结合算子标签、诊断信号和硬件能力筛选补充资料。 | [角色映射](domains/ascendc/role-map.json) · [加载逻辑](domains/ascendc/skills.py) |
| 共享经验卡 | 用阶段、适用范围和当前问题检索。卡片记录观察、动作与适用边界，便于判断能否复用。 | [经验检索](harness/experience.py) · [检索词与概念](harness/experience_search.py) |
| 算子专属 Skill | 按算子规范名称精确查找 `knowledge/operator-skills/<算子名>/SKILL.md`，保留回看轮报告的线索。 | [算子经验归档](harness/dual_role.py) |

例如，设计阶段对应 `0.0 / execute`，实现对应 `1、2 / execute`，修复对应 `4 / execute`。验收者还会接到 `2、6 / verify` 等验证节点。可以从运行目录的 `skills.json` 核对当时的映射，再检查具体角色请求与回执。映射表只说明有哪些资料可以提供，是否采用某条经验应结合实现差异和复验结果判断。

### 流程本身如何改进

可选的 Meta 评审读取已归档证据，针对角色的某个动作提出短指令修改。单条指令上限为 110 个字符。验证时在两条独立轨迹上分别运行原指令与新指令，两组都满足改进条件后才能激活。一次试跑只提供对照证据。

```mermaid
flowchart LR
    H["归档的实验记录"] --> M{"有可避免的重复问题？"}
    M -- 没有 --> S["保留当前策略"]
    M -- 有 --> P["提出角色指令修改"]
    P --> A["轨迹 A<br/>原指令与新指令"]
    P --> B["轨迹 B<br/>原指令与新指令"]
    A --> V{"两组都通过？"}
    B --> V
    V -- 是 --> N["激活已验证的指令"]
    V -- 否 --> S
```

详见 [Meta 评审](harness/meta_agent.py) 和 [对照验证](harness/meta_validation.py)。

## 实验记录

以实验名 `demo` 为例，优先检查下列位置。

| 位置 | 可以回答的问题 |
| --- | --- |
| `cannbench/runs/demo/template/` | 实验按哪份算子定义、用例和模板启动？ |
| `cannbench/runs/demo/run/state.json` | 当前处于哪轮、哪个阶段，使用哪种选择策略？ |
| `cannbench/runs/demo/run/rounds/001/` | 第一轮各个变体如何验收，为什么保留或淘汰？归档后查看 `report.md` 和 `report.json`。 |
| `cannbench/runs/demo/run/evolution.json` | 一个候选从哪个版本派生，经历了哪些检查？ |
| `knowledge/` | 哪些本地经验可以被后续实验复用？ |

首轮归档后，可以用以下命令查看第二轮开始前可见的进化记录，或按 CANNBot 修复阶段查找经验。

```sh
python rsi.py trace cannbench/runs/demo/run --before-round 2
python rsi.py experience cannbench/runs/demo/run --stage 4 --query "Softmax"
python rsi.py meta status cannbench/runs/demo/run
```

## 目录与入口

| 目录或文件 | 内容 |
| --- | --- |
| [rsi.py](rsi.py) | 命令行入口 |
| [harness/](harness/) | 角色交接、候选选择、知识检索、评测和状态恢复 |
| [domains/ascendc/](domains/ascendc/) | Ascend C 领域配置、硬件能力筛选与性能分析 |
| [cannbench/adapter.py](cannbench/adapter.py) | 远程构建、任务调度、真机测量和报告解析 |
| [cannbench/templates/](cannbench/templates/) | 每个算子的规格、Golden、用例与构建骨架 |
| [vendor/](vendor/) | 上游 Skill、文档和相关工具 |
| [tests/](tests/) | 候选选择、诊断反馈、双角色协作、提前修复与策略验证的单元测试 |

## 发布范围与许可

本仓库保留框架代码、模板和上游资料。真实设备配置、模型路由、实验会话、历史候选、提交记录和本地经验库由使用者在自己的环境中生成。请勿把密钥、账号配置或包含设备信息的日志提交到仓库。

上游版本见 [catalog.json](domains/ascendc/catalog.json) 的 `pins`。发布副本移除了示例中的个人路径和内部链接，并缩短了部分超长文档名，同步更新了条目标识与引用。第三方许可与声明见 [CANNBot](vendor/cannbot/LICENSE)、[CANNBot Skills](vendor/cannbot-skills/LICENSE)、[CANNBot CAKE](vendor/cannbot-cake/LICENSE)、[补充声明](vendor/cannbot-cake/README.OpenSource) 和各模板所附许可文件。项目自有代码暂未单独指定开源许可。
