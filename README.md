# ServerlessLLM 模型实验

从单模型实验、三模型联合基线或复现 Skill 进入。

## 三模型适配

正式双机实验使用 Kimi-K2.6、GLM-5.3 和 DeepSeek-V4-Pro。模型目录采用统一格式，提供固定权重 revision、镜像 ID、角色补丁索引和 Store 转换入口。 [三模型适配索引](models/README.md) · [Kimi-K2.6](models/kimi-k2.6/README.md) · [GLM-5.3](models/glm-5.3/README.md) · [DeepSeek-V4-Pro](models/deepseek-v4-pro/README.md)

## 历史单模型档案

GLM-5.1 FP8、Kimi-K2.6 和 DeepSeek-V4-Pro 的单机报告、原始证据与历史路径各自保留。 [GLM-5.1 FP8](glm/README.md) · [Kimi-K2.6 单机](kimi/README.md) · [DeepSeek-V4-Pro 单机](deepseek-v4-pro/README.md)

## 三模型联合复现

三模型切换实验包括 813 GiB 双机 B1/B2 基线和五档内存池消融。基线目录提供报告、逐段数据、启动计划、补丁和校验工具。消融目录记录各档容量、证据和验收状态。 [三模型切换实验索引](experiments/three-model-switching/README.md) · [813 GiB 双机 B1/B2 基线](experiments/three-model-switching/weight-store-and-sleep-l2/README.md) · [五档内存池消融](experiments/three-model-switching/memory-pool-ablation/README.md)

复现 Skill 说明如何从公开仓库验包、准备运行工件并检查双机环境。 [复现 Skills](skills/README.md)

模型权重、Store 工件和固定镜像按各实验的说明准备。三个模型的单机历史实验与双机联合基线各自使用自己的版本和数据。
