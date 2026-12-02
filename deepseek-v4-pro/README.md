# DeepSeek-V4-Pro

## 单机 SafeTensors 与 SLLM Store

独立实验固定在提交 `69910d3d4294cf9d69cc2f618671493476115106`。先读四条件协议，再按用途使用同一提交下的入口。正式四条件对比与两轮服务生命周期各有自己的验收证据。 [固定源码树](https://github.com/BoyJiang2/serverlessllm/tree/69910d3d4294cf9d69cc2f618671493476115106) · [四条件协议](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/docs/v4-formal-4x10.md) · [两轮服务验收](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/docs/v4-native-service-success.md)

| 要复现的环节 | 固定代码与说明 |
| --- | --- |
| 原生 SafeTensors 参考 | [原生参考说明](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/docs/v4-native-reference-entry.md) · [参考入口](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/benchmarks/v4_native_reference.py) |
| Store 转换与恢复 | [转换入口](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/benchmarks/v4_store_conversion.py) · [恢复入口](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/benchmarks/v4_store_recovery.py) · [V4 Loader](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/sllm_store/sllm_store/vllm_v4_loader.py) |
| 原生 SLLM 服务 | [服务入口](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/benchmarks/v4_native_service.py) · [服务配置说明](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/docs/v4-native-service-entry.md) |
| 启动依赖 | [服务依赖](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/requirements-v4.txt) · [Worker 依赖](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/requirements-worker-v4.txt) |

在独立检出中按固定提交准备环境，先走原生参考的 CPU 计划，核对权重 revision、镜像、八卡配置和缓存准入。历史说明引用原部署环境。换宿主时需要绑定本机权重与运行目录，并核对对应工件。

## 双机 1P+1D

DeepSeek-V4-Pro 与 Kimi-K2.6、GLM-5.3 共同使用联合实验的 P/D 配置、释放标准与统计脚本。模型的角色计划、V4 overlay、镜像 ID 和逐段证据集中在联合复现包。 [813 GiB 基线](../v11/v7-nvme/README.md) · [配置和补丁](../v11/v7-nvme/reproduce/README.md) · [复现 Skill](../skills/sllm-v7-reproduction/SKILL.md)
