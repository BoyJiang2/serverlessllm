# ServerlessLLM 模型实验

从单模型实验、三模型联合基线或复现 Skill 进入。

## 单模型

| 模型 | 资料 |
| --- | --- |
| [GLM](glm/README.md) | GLM-5.1 FP8 单模型报告与代码。GLM-5.3 的双机配置见联合基线。 |
| [Kimi-K2.6](kimi/README.md) | 单模型适配、四条件补测与阶段证据。 |
| [DeepSeek-V4-Pro](deepseek-v4-pro/README.md) | 单机实验的固定源码、依赖、Store 验收，以及双机计划入口。 |

## 三模型联合复现

- [三模型切换实验索引](experiments/three-model-switching/README.md) 列出双机权重 Store、Sleep L2 和内存池消融。
- [813 GiB 双机 B1/B2 基线](experiments/three-model-switching/weight-store-and-sleep-l2/README.md) 提供报告、逐段数据、启动计划、补丁和校验。
- [五档内存池消融](experiments/three-model-switching/memory-pool-ablation/README.md) 列出档位、证据和验收状态。
- [复现 Skills](skills/README.md) 提供从公开仓库验包到准备实机复跑的操作步骤。
- [其他基线](baselines/) 收录与上述三模型独立维护的参考工件。

模型权重、Store 工件和固定镜像按各实验的说明准备。三个模型的单机历史实验与双机联合基线各自使用自己的版本和数据。
