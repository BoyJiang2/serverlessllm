# 三模型切换实验

Kimi-K2.6、GLM-5.3 和 DeepSeek-V4-Pro 在双机 Prefill / Decode 架构上切换。入口按实验内容命名。

双机基线在 813 GiB Host KV 下比较两条切换路径。B1 通过 Store 将权重恢复到新 Worker，B2 在原 Worker 上从 Sleep L2 唤醒并重载 checkpoint。 [权重 Store 与 Sleep L2 双机基线](weight-store-and-sleep-l2/README.md)

内存池消融分别调整 P/D 权重池和 P 端 Host KV 容量。 [五档内存池消融](memory-pool-ablation/README.md)

复现 Skill 从校验仓库资料开始，再准备工件并在独立 Linux 环境预检。 [复现 Skill](../../skills/three-model-pd-reproduction/SKILL.md)

原发布用 V11 指实验系列，用双机 v7 指这批配置。早期权重 Store 和 Sleep L1 另有同名 V7；相关数据按自己的协议引用。 [历史 V11 说明](https://github.com/BoyJiang2/serverlessllm/blob/a9eecbdc16f2dab446fb5bb3d568f80ef41bbee9/v11/README.md) · [历史权重 Store 与 Sleep L1](https://github.com/BoyJiang2/serverlessllm/blob/a9eecbdc16f2dab446fb5bb3d568f80ef41bbee9/v7/V7-ACCEPTANCE.md)
