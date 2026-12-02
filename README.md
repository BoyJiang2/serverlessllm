# ServerlessLLM 模型实验

从单模型实验、三模型联合基线或复现 Skill 进入。

## 单模型

GLM 的单机实验覆盖 GLM-5.1 FP8，报告和源码见模型目录。GLM-5.3 的双机配置记录在联合基线。 [GLM 实验](glm/README.md)

Kimi-K2.6 的模型目录收录单机适配、四条件补测和各阶段证据。 [Kimi-K2.6 实验](kimi/README.md)

DeepSeek-V4-Pro 的模型目录提供固定的单机源码、依赖、Store 验收记录和双机计划入口。 [DeepSeek-V4-Pro 实验](deepseek-v4-pro/README.md)

## 三模型联合复现

三模型切换实验包括 813 GiB 双机 B1/B2 基线和五档内存池消融。基线目录提供报告、逐段数据、启动计划、补丁和校验工具。消融目录记录各档容量、证据和验收状态。 [三模型切换实验索引](experiments/three-model-switching/README.md) · [813 GiB 双机 B1/B2 基线](experiments/three-model-switching/weight-store-and-sleep-l2/README.md) · [五档内存池消融](experiments/three-model-switching/memory-pool-ablation/README.md)

复现 Skill 说明如何从公开仓库验包、准备运行工件并检查双机环境。 [复现 Skills](skills/README.md)

模型权重、Store 工件和固定镜像按各实验的说明准备。三个模型的单机历史实验与双机联合基线各自使用自己的版本和数据。
