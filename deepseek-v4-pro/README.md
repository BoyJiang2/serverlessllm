# DeepSeek-V4-Pro

## 单机 SafeTensors 与 SLLM Store

独立实验固定在提交 `69910d3d4294cf9d69cc2f618671493476115106`。本目录直接包含原生模型服务、vLLM 后端、V4 loader、C++ Store 与测试。源码按固定 Git blob 记录，发布时调整的部署路径另有 SHA。先读四条件协议，再按用途使用本地代码。正式四条件对比与两轮服务生命周期各有自己的验收证据。 [固定源码树](https://github.com/BoyJiang2/serverlessllm/tree/69910d3d4294cf9d69cc2f618671493476115106) · [四条件协议](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/docs/v4-formal-4x10.md) · [两轮服务验收](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/docs/v4-native-service-success.md)

先用原生 SafeTensors 路径建立参考输出，并核对请求与权重版本。 [原生参考说明](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/docs/v4-native-reference-entry.md) · [参考入口](native/benchmarks/v4_native_reference.py)

生成 Store 工件后，可以用恢复入口验证其加载路径。V4 Loader 在引擎内处理对应的权重恢复。 [转换入口](native/benchmarks/v4_store_conversion.py) · [恢复入口](native/benchmarks/v4_store_recovery.py) · [V4 Loader](native/sllm_store/sllm_store/vllm_v4_loader.py)

运行原生 SLLM 服务时，按服务配置准备对应的 Python 和 Worker 依赖。 [服务入口](native/benchmarks/v4_native_service.py) · [服务配置说明](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/docs/v4-native-service-entry.md) · [服务依赖](native/requirements-v4.txt) · [Worker 依赖](native/requirements-worker-v4.txt)

在本仓库的 `deepseek-v4-pro/native` 中按固定清单准备环境，先走原生参考的 CPU 计划，核对权重 revision、镜像、八卡配置和缓存准入。历史说明引用原部署环境。换宿主时需要绑定本机权重与运行目录，并核对对应工件。

## 双机 1P+1D

DeepSeek-V4-Pro 与 Kimi-K2.6、GLM-5.3 共同使用联合实验的 P/D 配置、释放标准与统计脚本。模型的角色计划、V4 overlay、镜像 ID 和逐段证据集中在联合复现包。 [813 GiB 基线](../experiments/three-model-switching/weight-store-and-sleep-l2/README.md) · [配置和补丁](../experiments/three-model-switching/weight-store-and-sleep-l2/reproduce/README.md) · [复现 Skill](../skills/three-model-pd-reproduction/SKILL.md)

双机适配源码包括 [实际 P/D overlay](pd-overlays/v4/)、[Sleep L2 与 Host KV FD](pd-overlays/host-kv/)、[NIXL / Store 运行器挂载](pd-overlays/runner/) 与 [V4 sink-router](pd-overlays/b2-v4-sink-router-overlay/)。构建锁和已核对的源码版本见 [源码清单](native-source.json) 与 [双机环境依赖](../experiments/three-model-switching/weight-store-and-sleep-l2/runtime/README.md)。
