# 三模型切换实验

Kimi-K2.6、GLM-5.3 和 DeepSeek-V4-Pro 在双机 Prefill / Decode 架构上切换。入口按实验内容命名。

| 实验 | 内容 |
| --- | --- |
| [权重 Store 与 Sleep L2 双机基线](weight-store-and-sleep-l2/README.md) | 813 GiB Host KV 下对比 B1 新 Worker Store 恢复与 B2 原 Worker Sleep L2 checkpoint 唤醒。 |
| [五档内存池消融](memory-pool-ablation/README.md) | 分别调整 P/D 权重池和 P 端 Host KV 容量。 |
| [复现 Skill](../../skills/three-model-pd-reproduction/SKILL.md) | 校验本仓库材料、准备工件并在独立 Linux 环境预检。 |

原发布用 V11 指实验系列，用双机 v7 指这批配置。早期权重 Store 和 Sleep L1 另有同名 V7；相关数据按自己的协议引用。 [历史 V11 说明](https://github.com/BoyJiang2/serverlessllm/blob/a9eecbdc16f2dab446fb5bb3d568f80ef41bbee9/v11/README.md) · [历史权重 Store 与 Sleep L1](https://github.com/BoyJiang2/serverlessllm/blob/a9eecbdc16f2dab446fb5bb3d568f80ef41bbee9/v7/V7-ACCEPTANCE.md)
