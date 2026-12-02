# V11 实验与双机配置索引

| 名称 | 含义 | 入口 |
| --- | --- | --- |
| V11 | 三模型切换实验及其证据系列。早期证据里包含单机 Store、LMCache 和 Sleep 路径。 | [历史 V11 说明](https://github.com/BoyJiang2/serverlessllm/blob/a9eecbdc16f2dab446fb5bb3d568f80ef41bbee9/v11/README.md) |
| 双机 v7 | 本仓库发布的 1P+1D 实验配置版本。813 GiB 基线包含 B1 Store 和 B2 Sleep L2，另有五档内存池消融。 | [813 GiB 基线](v7-nvme/README.md) · [五档消融](v7-extreme/README.md) |
| 历史 V7 | 较早的权重 Store 复现与独立 Sleep L1 实验，使用自己的软件版本和验收口径。 | [历史 V7 验收](https://github.com/BoyJiang2/serverlessllm/blob/a9eecbdc16f2dab446fb5bb3d568f80ef41bbee9/v7/V7-ACCEPTANCE.md) |

当前双机材料沿用已发布的 `v11/v7-nvme` 和 `v11/v7-extreme` 路径。引用结果时使用具体实验、部署形态和配置版本。
