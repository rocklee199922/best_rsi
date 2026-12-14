# RSI 的 SOL 补测

设计者从本次 measurement.sol、分场耗时、冻结规格和已有 compute_probe 确定缺项。在 assess 阶段可选择已配置的补测命令或 tester_probe，并说明希望验证的量。测试者从本次请求的 configured_adapter 读取 run 的环境、构建和测量入口，沿用其目标和授权连接方式。临时失联、配置不足或设备占用时返回 unavailable，记录阻塞位置。补测源码、实际命令、构建日志、原始样本和设备身份归档到此次 supplement 工作目录。

## 选择方法

从冻结的数学定义确定所需算术、数据类型及最少访存量，核实缓存协议、芯片粒度和硬件规格。可查包内 `vendor/cannbot-skills/ops/ops-theoretical-performance-estimation/SKILL.md` 以及其中引用的微基准方法。其他架构的指令吞吐表只用于了解测量方法。正式模型使用与工作量匹配且有独立出处的数据，按 harness.sol_score 评分。单个候选耗时或一个实现达到的吞吐只能作为实测证据。资料不足时保存缺项，照常完成精度和性能验收。

## 在 9382 上复现 SwiGLU 片上吞吐

适用于单个 48 AIV 的 9382、dav-2201、CANN 9.1.0，以及 FP16 输入、FP32 中间运算的 moe_swiglu_fp16。先看请求中的 existing_probe。有匹配记录时可直接索引原始样本。

1. 测试者通过本任务的设备适配器将同目录下的 swiglu_9382 源码传至目标机独立工作目录。使用已配置的 CANN、CMake 和带 torch_npu 的 Python。通过 npu-smi info -m 核对逻辑设备及板卡，使用获授权且空闲的实验设备。
2. 在该目录执行以下命令。DEVICE 是已核实的逻辑设备号，PYTHON 是设备适配器使用的 Python 路径。

   ```sh
   cmake -S . -B build && cmake --build build -j2
   "$PYTHON" measure.py --device "$DEVICE" --output swiglu-ub-v1.json
   ```

3. 将原始 swiglu-ub-v1.json 下载到本次 supplement 工作目录，并在返回的 evidence 数组列出该文件和日志。harness 负责核对硬件、工作量、逐元素校验及三场长循环斜率，再向本工作量的共享标定目录登记。原文件供后续角色从报告中的 evidence 路径读取。

该探针从片上重复执行三个循环长度的时间斜率推算 Exp、Div 和整段计算的吞吐。要判断完整工作量的计算项是否一定小于访存项，仍须按冻结规格核实所有类型转换、实际工作量和核间分工，在对应设备上取得包括测量误差在内的保守证据。报告中把这项问题与片上吞吐诊断分开记录。
