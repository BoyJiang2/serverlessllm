# v7 三模型 1P+1D 切换验收 · 813 GiB 首批

prefill-node 为 Prefill 与 Router，decode-node 为 Decode。两端各 8 张 H20，P 端常驻 813 GiB Host KV。B2 首次从 SafeTensors 冷读，回访在原 Worker 唤醒 Sleep L2 并重载。B1 正式序列首段同样为 SafeTensors 冷读，随后六段由双机各自 864 GiB Store 恢复到新 Worker。

## 验收结论

B2 与 B1 各验收 3 个首段、18 个切换和 21/21 金标。各基线 12 个回访的同一请求均从 P 端 Host KV 搬回 512 token，再由 P→D NIXL 实传，D 端本地缓存及本地重算均为 0。每轮完成双机 16 卡至少 60 秒共同归零。

S1、S2、S3 每个位置现有一对观测。首批每个段位各一对结果，主图扩样待完成。原始回执、派发配置和逐段复算见 [证据索引](evidence-index.json)。

![首段冷启与逐段切换](b1-b2-switch-sequences.png)

## 同段位对照

主样本使用本地 NVMe 与 No-Preheat。持久 JIT 可以复用，Sleep L2 回访自然留下的页缓存照实记录。差值为目标减参照，负值表示目标更短。混合介质 B2 S3 的采样未通过，配对 n=0。


| 参照 → 目标 | 序列 | 段 | 模型 | n | 参照 T_total s | 目标 T_total s | 差值 s |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 混合 B2 → NVMe B2 | S1 | 1 | Kimi-K2.6 | 1 | 1354.555 | 1206.862 | -147.693 |
| 混合 B2 → NVMe B2 | S1 | 2 | GLM-5.3 | 1 | 705.965 | 542.725 | -163.240 |
| 混合 B2 → NVMe B2 | S1 | 3 | DeepSeek-V4-Pro | 1 | 749.311 | 858.691 | 109.379 |
| 混合 B2 → NVMe B2 | S1 | 4 | GLM-5.3 | 1 | 611.540 | 580.065 | -31.475 |
| 混合 B2 → NVMe B2 | S1 | 5 | Kimi-K2.6 | 1 | 1411.380 | 1309.397 | -101.984 |
| 混合 B2 → NVMe B2 | S1 | 6 | DeepSeek-V4-Pro | 1 | 620.174 | 806.915 | 186.741 |
| 混合 B2 → NVMe B2 | S1 | 7 | Kimi-K2.6 | 1 | 1482.973 | 1020.107 | -462.866 |
| 混合 B2 → NVMe B2 | S2 | 1 | GLM-5.3 | 1 | 630.441 | 571.373 | -59.068 |
| 混合 B2 → NVMe B2 | S2 | 2 | DeepSeek-V4-Pro | 1 | 743.077 | 867.396 | 124.319 |
| 混合 B2 → NVMe B2 | S2 | 3 | Kimi-K2.6 | 1 | 1462.826 | 1358.837 | -103.989 |
| 混合 B2 → NVMe B2 | S2 | 4 | DeepSeek-V4-Pro | 1 | 524.216 | 558.048 | 33.832 |
| 混合 B2 → NVMe B2 | S2 | 5 | GLM-5.3 | 1 | 601.299 | 694.768 | 93.469 |
| 混合 B2 → NVMe B2 | S2 | 6 | Kimi-K2.6 | 1 | 1502.457 | 1312.718 | -189.739 |
| 混合 B2 → NVMe B2 | S2 | 7 | GLM-5.3 | 1 | 556.187 | 552.473 | -3.714 |
| 混合 B2 → NVMe B2 | S3 | 1 | DeepSeek-V4-Pro | 0 | null | 792.007 | null |
| 混合 B2 → NVMe B2 | S3 | 2 | Kimi-K2.6 | 0 | null | 1500.267 | null |
| 混合 B2 → NVMe B2 | S3 | 3 | GLM-5.3 | 0 | null | 623.301 | null |
| 混合 B2 → NVMe B2 | S3 | 4 | Kimi-K2.6 | 0 | null | 1367.576 | null |
| 混合 B2 → NVMe B2 | S3 | 5 | DeepSeek-V4-Pro | 0 | null | 744.235 | null |
| 混合 B2 → NVMe B2 | S3 | 6 | GLM-5.3 | 0 | null | 586.631 | null |
| 混合 B2 → NVMe B2 | S3 | 7 | DeepSeek-V4-Pro | 0 | null | 719.855 | null |
| NVMe B2 → NVMe B1 | S1 | 1 | Kimi-K2.6 | 1 | 1206.862 | 1736.188 | 529.326 |
| NVMe B2 → NVMe B1 | S1 | 2 | GLM-5.3 | 1 | 542.725 | 290.752 | -251.973 |
| NVMe B2 → NVMe B1 | S1 | 3 | DeepSeek-V4-Pro | 1 | 858.691 | 439.321 | -419.370 |
| NVMe B2 → NVMe B1 | S1 | 4 | GLM-5.3 | 1 | 580.065 | 282.617 | -297.448 |
| NVMe B2 → NVMe B1 | S1 | 5 | Kimi-K2.6 | 1 | 1309.397 | 387.823 | -921.574 |
| NVMe B2 → NVMe B1 | S1 | 6 | DeepSeek-V4-Pro | 1 | 806.915 | 245.372 | -561.543 |
| NVMe B2 → NVMe B1 | S1 | 7 | Kimi-K2.6 | 1 | 1020.107 | 196.578 | -823.529 |
| NVMe B2 → NVMe B1 | S2 | 1 | GLM-5.3 | 1 | 571.373 | 549.973 | -21.400 |
| NVMe B2 → NVMe B1 | S2 | 2 | DeepSeek-V4-Pro | 1 | 867.396 | 419.054 | -448.341 |
| NVMe B2 → NVMe B1 | S2 | 3 | Kimi-K2.6 | 1 | 1358.837 | 500.034 | -858.802 |
| NVMe B2 → NVMe B1 | S2 | 4 | DeepSeek-V4-Pro | 1 | 558.048 | 265.257 | -292.791 |
| NVMe B2 → NVMe B1 | S2 | 5 | GLM-5.3 | 1 | 694.768 | 292.652 | -402.116 |
| NVMe B2 → NVMe B1 | S2 | 6 | Kimi-K2.6 | 1 | 1312.718 | 377.627 | -935.091 |
| NVMe B2 → NVMe B1 | S2 | 7 | GLM-5.3 | 1 | 552.473 | 271.709 | -280.765 |
| NVMe B2 → NVMe B1 | S3 | 1 | DeepSeek-V4-Pro | 1 | 792.007 | 753.962 | -38.044 |
| NVMe B2 → NVMe B1 | S3 | 2 | Kimi-K2.6 | 1 | 1500.267 | 342.350 | -1157.917 |
| NVMe B2 → NVMe B1 | S3 | 3 | GLM-5.3 | 1 | 623.301 | 286.550 | -336.751 |
| NVMe B2 → NVMe B1 | S3 | 4 | Kimi-K2.6 | 1 | 1367.576 | 377.812 | -989.764 |
| NVMe B2 → NVMe B1 | S3 | 5 | DeepSeek-V4-Pro | 1 | 744.235 | 288.023 | -456.211 |
| NVMe B2 → NVMe B1 | S3 | 6 | GLM-5.3 | 1 | 586.631 | 280.455 | -306.176 |
| NVMe B2 → NVMe B1 | S3 | 7 | DeepSeek-V4-Pro | 1 | 719.855 | 370.865 | -348.990 |


[同段位 CSV](paired-comparisons.csv) 同时保留 T_net 和两侧 run ID。


## 表 E1 · 实际派发配置


| 基线 | 序列 | 宿主机 | 角色 | 模型 | 实际权重源 | 镜像 | KV connector | TP | DP | 显存比例 | 上下文 | 批 token | Graph |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B1 | S1 | prefill-node | P | Kimi-K2.6 | /archive/volume1/kimi-k2.6/checkpoint/7eb5002f6aadc958aed6a9177b7ed26bb94011bb | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.72 | 262144 | 16384 | False |
| B1 | S1 | prefill-node | P | DeepSeek-V4-Pro | /archive/volume3/sllm-three-model-store-20261109/v4/store-conversion-20261107T020633Z | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.81 | 131072 | 8192 | False |
| B1 | S1 | prefill-node | P | GLM-5.3 | /archive/volume0/glm53-store-bridge.ZY0JHwah/glm53-store-export-20261118T121335Z | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | MultiConnector | 8 | 1 | 0.72 | 65536 | 16384 | False |
| B1 | S1 | prefill-node | P | Kimi-K2.6 | /archive/volume1/kimi-k2.6/store-conversion-20261105-once/vllm/kimi-k2.6-sf-reference | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.72 | 262144 | 16384 | False |
| B1 | S1 | decode-node | D | Kimi-K2.6 | /archive/volume1/kimi-new/checkpoint/7eb5002f6aadc958aed6a9177b7ed26bb94011bb | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.72 | 262144 | 16384 | True |
| B1 | S1 | decode-node | D | DeepSeek-V4-Pro | /archive/volume3/pd-1p1d-baselines/v4-store-conversion-20261107T020633Z | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.85 | 131072 | 8192 | True |
| B1 | S1 | decode-node | D | GLM-5.3 | /archive/volume2/pd-1p1d-baselines/glm53-store-export-20261118T121335Z | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | NixlConnector | 8 | 1 | 0.72 | 65536 | 16384 | True |
| B1 | S1 | decode-node | D | Kimi-K2.6 | /archive/volume3/pd-1p1d-baselines/kimi-k2.6-sf-reference | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.72 | 262144 | 16384 | True |
| B1 | S2 | prefill-node | P | GLM-5.3 | /archive/volume1/models/GLM-5.3 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | MultiConnector | 8 | 1 | 0.72 | 65536 | 16384 | False |
| B1 | S2 | prefill-node | P | DeepSeek-V4-Pro | /archive/volume3/sllm-three-model-store-20261109/v4/store-conversion-20261107T020633Z | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.81 | 131072 | 8192 | False |
| B1 | S2 | prefill-node | P | GLM-5.3 | /archive/volume0/glm53-store-bridge.ZY0JHwah/glm53-store-export-20261118T121335Z | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | MultiConnector | 8 | 1 | 0.72 | 65536 | 16384 | False |
| B1 | S2 | prefill-node | P | Kimi-K2.6 | /archive/volume1/kimi-k2.6/store-conversion-20261105-once/vllm/kimi-k2.6-sf-reference | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.72 | 262144 | 16384 | False |
| B1 | S2 | decode-node | D | GLM-5.3 | /archive/volume1/models/GLM-5.3 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | NixlConnector | 8 | 1 | 0.72 | 65536 | 16384 | True |
| B1 | S2 | decode-node | D | DeepSeek-V4-Pro | /archive/volume3/pd-1p1d-baselines/v4-store-conversion-20261107T020633Z | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.85 | 131072 | 8192 | True |
| B1 | S2 | decode-node | D | GLM-5.3 | /archive/volume2/pd-1p1d-baselines/glm53-store-export-20261118T121335Z | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | NixlConnector | 8 | 1 | 0.72 | 65536 | 16384 | True |
| B1 | S2 | decode-node | D | Kimi-K2.6 | /archive/volume3/pd-1p1d-baselines/kimi-k2.6-sf-reference | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.72 | 262144 | 16384 | True |
| B1 | S3 | prefill-node | P | DeepSeek-V4-Pro | /archive/volume2/models/DeepSeek-V4-Pro | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.81 | 131072 | 8192 | False |
| B1 | S3 | prefill-node | P | DeepSeek-V4-Pro | /archive/volume3/sllm-three-model-store-20261109/v4/store-conversion-20261107T020633Z | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.81 | 131072 | 8192 | False |
| B1 | S3 | prefill-node | P | GLM-5.3 | /archive/volume0/glm53-store-bridge.ZY0JHwah/glm53-store-export-20261118T121335Z | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | MultiConnector | 8 | 1 | 0.72 | 65536 | 16384 | False |
| B1 | S3 | prefill-node | P | Kimi-K2.6 | /archive/volume1/kimi-k2.6/store-conversion-20261105-once/vllm/kimi-k2.6-sf-reference | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.72 | 262144 | 16384 | False |
| B1 | S3 | decode-node | D | DeepSeek-V4-Pro | /archive/volume3/models/DeepSeek-V4-Pro | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.85 | 131072 | 8192 | True |
| B1 | S3 | decode-node | D | DeepSeek-V4-Pro | /archive/volume3/pd-1p1d-baselines/v4-store-conversion-20261107T020633Z | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.85 | 131072 | 8192 | True |
| B1 | S3 | decode-node | D | GLM-5.3 | /archive/volume2/pd-1p1d-baselines/glm53-store-export-20261118T121335Z | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | NixlConnector | 8 | 1 | 0.72 | 65536 | 16384 | True |
| B1 | S3 | decode-node | D | Kimi-K2.6 | /archive/volume3/pd-1p1d-baselines/kimi-k2.6-sf-reference | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.72 | 262144 | 16384 | True |
| B2 | S1 | prefill-node | P | DeepSeek-V4-Pro | /archive/volume2/models/DeepSeek-V4-Pro | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.81 | 131072 | 8192 | False |
| B2 | S1 | prefill-node | P | GLM-5.3 | /archive/volume1/models/GLM-5.3 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | MultiConnector | 8 | 1 | 0.72 | 65536 | 16384 | False |
| B2 | S1 | prefill-node | P | Kimi-K2.6 | /archive/volume1/kimi-k2.6/checkpoint/7eb5002f6aadc958aed6a9177b7ed26bb94011bb | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.72 | 262144 | 16384 | False |
| B2 | S1 | decode-node | D | DeepSeek-V4-Pro | /archive/volume3/models/DeepSeek-V4-Pro | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.85 | 131072 | 8192 | True |
| B2 | S1 | decode-node | D | GLM-5.3 | /archive/volume1/models/GLM-5.3 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | NixlConnector | 8 | 1 | 0.72 | 65536 | 16384 | True |
| B2 | S1 | decode-node | D | Kimi-K2.6 | /archive/volume1/kimi-new/checkpoint/7eb5002f6aadc958aed6a9177b7ed26bb94011bb | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.72 | 262144 | 16384 | True |
| B2 | S2 | prefill-node | P | DeepSeek-V4-Pro | /archive/volume2/models/DeepSeek-V4-Pro | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.81 | 131072 | 8192 | False |
| B2 | S2 | prefill-node | P | GLM-5.3 | /archive/volume1/models/GLM-5.3 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | MultiConnector | 8 | 1 | 0.72 | 65536 | 16384 | False |
| B2 | S2 | prefill-node | P | Kimi-K2.6 | /archive/volume1/kimi-k2.6/checkpoint/7eb5002f6aadc958aed6a9177b7ed26bb94011bb | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.72 | 262144 | 16384 | False |
| B2 | S2 | decode-node | D | DeepSeek-V4-Pro | /archive/volume3/models/DeepSeek-V4-Pro | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.85 | 131072 | 8192 | True |
| B2 | S2 | decode-node | D | GLM-5.3 | /archive/volume1/models/GLM-5.3 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | NixlConnector | 8 | 1 | 0.72 | 65536 | 16384 | True |
| B2 | S2 | decode-node | D | Kimi-K2.6 | /archive/volume1/kimi-new/checkpoint/7eb5002f6aadc958aed6a9177b7ed26bb94011bb | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.72 | 262144 | 16384 | True |
| B2 | S3 | prefill-node | P | DeepSeek-V4-Pro | /archive/volume2/models/DeepSeek-V4-Pro | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.81 | 131072 | 8192 | False |
| B2 | S3 | prefill-node | P | GLM-5.3 | /archive/volume1/models/GLM-5.3 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | MultiConnector | 8 | 1 | 0.72 | 65536 | 16384 | False |
| B2 | S3 | prefill-node | P | Kimi-K2.6 | /archive/volume1/kimi-k2.6/checkpoint/7eb5002f6aadc958aed6a9177b7ed26bb94011bb | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.72 | 262144 | 16384 | False |
| B2 | S3 | decode-node | D | DeepSeek-V4-Pro | /archive/volume3/models/DeepSeek-V4-Pro | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.85 | 131072 | 8192 | True |
| B2 | S3 | decode-node | D | GLM-5.3 | /archive/volume1/models/GLM-5.3 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | NixlConnector | 8 | 1 | 0.72 | 65536 | 16384 | True |
| B2 | S3 | decode-node | D | Kimi-K2.6 | /archive/volume1/kimi-new/checkpoint/7eb5002f6aadc958aed6a9177b7ed26bb94011bb | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.72 | 262144 | 16384 | True |
| B2 混合 | S1 | prefill-node | P | DeepSeek-V4-Pro | /mnt/raid/models/DeepSeek-V4-Pro | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.81 | 131072 | 8192 | False |
| B2 混合 | S1 | prefill-node | P | GLM-5.3 | /mnt/raid/models/GLM-5.3 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | MultiConnector | 8 | 1 | 0.72 | 65536 | 16384 | False |
| B2 混合 | S1 | prefill-node | P | Kimi-K2.6 | /archive/volume1/kimi-k2.6/checkpoint/7eb5002f6aadc958aed6a9177b7ed26bb94011bb | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.72 | 262144 | 16384 | False |
| B2 混合 | S1 | decode-node | D | DeepSeek-V4-Pro | /archive/volume3/models/DeepSeek-V4-Pro | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.85 | 131072 | 8192 | True |
| B2 混合 | S1 | decode-node | D | GLM-5.3 | /mnt/raid/models/GLM-5.3 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | NixlConnector | 8 | 1 | 0.72 | 65536 | 16384 | True |
| B2 混合 | S1 | decode-node | D | Kimi-K2.6 | /archive/volume1/kimi-new/checkpoint/7eb5002f6aadc958aed6a9177b7ed26bb94011bb | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.72 | 262144 | 16384 | True |
| B2 混合 | S2 | prefill-node | P | DeepSeek-V4-Pro | /mnt/raid/models/DeepSeek-V4-Pro | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.81 | 131072 | 8192 | False |
| B2 混合 | S2 | prefill-node | P | GLM-5.3 | /mnt/raid/models/GLM-5.3 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | MultiConnector | 8 | 1 | 0.72 | 65536 | 16384 | False |
| B2 混合 | S2 | prefill-node | P | Kimi-K2.6 | /archive/volume1/kimi-k2.6/checkpoint/7eb5002f6aadc958aed6a9177b7ed26bb94011bb | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | MultiConnector | 8 | 1 | 0.72 | 262144 | 16384 | False |
| B2 混合 | S2 | decode-node | D | DeepSeek-V4-Pro | /archive/volume3/models/DeepSeek-V4-Pro | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.85 | 131072 | 8192 | True |
| B2 混合 | S2 | decode-node | D | GLM-5.3 | /mnt/raid/models/GLM-5.3 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | NixlConnector | 8 | 1 | 0.72 | 65536 | 16384 | True |
| B2 混合 | S2 | decode-node | D | Kimi-K2.6 | /archive/volume1/kimi-new/checkpoint/7eb5002f6aadc958aed6a9177b7ed26bb94011bb | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | NixlConnector | 8 | 1 | 0.72 | 262144 | 16384 | True |

## 论文作图附表

- [拉起前待机驻留](pre-launch-standby.csv) 使用目标拉起前释放门控内的最后有效内存采样，以及门控原件中的八卡 HBM。两者各保留时间戳。跨机时钟或采样窗口不足时，RAM 和 Worker 列保留缺测。睡眠 Worker 数由生命周期与存活容器共同核对。
- [纯恢复时间拆解](recovery-breakdown.csv) 从目标拉起到首个正确完整响应。双端各列本机权重与 KV 分配，与同一控制器墙钟对照。剩余项含启动、建链、初始化和等待对端的时间，双端行不可相加。

## 常驻池准备

B1 的 P 端依次启动 LMCache 和 Store，D 端 Store 可与 P 端准备并行。准备墙钟取 P 控制器实测。

| 基线 | 序列 | P LMCache s | P Store s | D Store s | 准备墙钟 s | P Host KV 注册 GiB | Store P/D 注册 GiB |
| --- | --- | --- | --- | --- | --- | --- | --- |
| B1 | S1 | 232.292 | 353.083 | 303.982 | 586.907 | 0.000 | 864.000/864.000 |
| B1 | S2 | 224.535 | 324.826 | 318.378 | 550.077 | 0.000 | 864.000/864.000 |
| B1 | S3 | 217.269 | 326.204 | 307.852 | 544.169 | 0.000 | 864.000/864.000 |
| B2 | S1 | 220.444 | null | null | 220.719 | 0.000 | null/null |
| B2 | S2 | 216.423 | null | null | 216.707 | 0.000 | null/null |
| B2 | S3 | 217.258 | null | null | 217.529 | 0.000 | null/null |

## 表 E2 · 首段独立冷启

首段从 P 发出启动指令计至控制器收到 Router 转发的首个正确完整响应。两端的冷页准入随原件索引保留。

| 基线 | 序列 | 模型 | T_total s | T_net s |
| --- | --- | --- | --- | --- |
| B1 | S1 | Kimi-K2.6 | 1736.188 | 1736.188 |
| B1 | S2 | GLM-5.3 | 549.973 | 549.973 |
| B1 | S3 | DeepSeek-V4-Pro | 753.962 | 753.962 |
| B2 | S1 | Kimi-K2.6 | 1206.862 | 1206.862 |
| B2 | S2 | GLM-5.3 | 571.373 | 571.373 |
| B2 | S3 | DeepSeek-V4-Pro | 792.007 | 792.007 |

## 表 E3 · 正式切换

T_total 为切换指令至首个正确完整响应。T_net 仅扣可证实为人为观察且阻塞后续启动的时间。必要释放与无法归因的门禁时间保留。轮末共同归零位于切换窗外。第 1 段是上表的首段。

| 基线 | 序列 | 段 | 源模型 → 目标模型 | T_total s | T_net s | Host KV token | P/D Store 状态 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| B1 | S1 | 2 | Kimi-K2.6 → GLM-5.3 | 290.752 | 290.752 | 0 | full_miss/full_miss |
| B1 | S1 | 3 | GLM-5.3 → DeepSeek-V4-Pro | 439.321 | 439.321 | 0 | full_miss/full_miss |
| B1 | S1 | 4 | DeepSeek-V4-Pro → GLM-5.3 | 282.617 | 282.617 | 512 | full_miss/full_miss |
| B1 | S1 | 5 | GLM-5.3 → Kimi-K2.6 | 387.823 | 387.823 | 512 | full_miss/full_miss |
| B1 | S1 | 6 | Kimi-K2.6 → DeepSeek-V4-Pro | 245.372 | 245.372 | 512 | full_miss/full_miss |
| B1 | S1 | 7 | DeepSeek-V4-Pro → Kimi-K2.6 | 196.578 | 196.578 | 512 | full_miss/full_miss |
| B1 | S2 | 2 | GLM-5.3 → DeepSeek-V4-Pro | 419.054 | 419.054 | 0 | full_miss/full_miss |
| B1 | S2 | 3 | DeepSeek-V4-Pro → Kimi-K2.6 | 500.034 | 500.034 | 0 | full_miss/full_miss |
| B1 | S2 | 4 | Kimi-K2.6 → DeepSeek-V4-Pro | 265.257 | 265.257 | 512 | full_miss/full_miss |
| B1 | S2 | 5 | DeepSeek-V4-Pro → GLM-5.3 | 292.652 | 292.652 | 512 | full_miss/full_miss |
| B1 | S2 | 6 | GLM-5.3 → Kimi-K2.6 | 377.627 | 377.627 | 512 | full_miss/full_miss |
| B1 | S2 | 7 | Kimi-K2.6 → GLM-5.3 | 271.709 | 271.709 | 512 | partial_hit/partial_hit |
| B1 | S3 | 2 | DeepSeek-V4-Pro → Kimi-K2.6 | 342.350 | 342.350 | 0 | full_miss/full_miss |
| B1 | S3 | 3 | Kimi-K2.6 → GLM-5.3 | 286.550 | 286.550 | 0 | full_miss/full_miss |
| B1 | S3 | 4 | GLM-5.3 → Kimi-K2.6 | 377.812 | 377.812 | 512 | full_miss/full_miss |
| B1 | S3 | 5 | Kimi-K2.6 → DeepSeek-V4-Pro | 288.023 | 288.023 | 512 | full_miss/full_miss |
| B1 | S3 | 6 | DeepSeek-V4-Pro → GLM-5.3 | 280.455 | 280.455 | 512 | full_miss/full_miss |
| B1 | S3 | 7 | GLM-5.3 → DeepSeek-V4-Pro | 370.865 | 370.865 | 512 | full_miss/full_miss |
| B2 | S1 | 2 | Kimi-K2.6 → GLM-5.3 | 542.725 | 542.725 | 0 | null/null |
| B2 | S1 | 3 | GLM-5.3 → DeepSeek-V4-Pro | 858.691 | 858.691 | 0 | null/null |
| B2 | S1 | 4 | DeepSeek-V4-Pro → GLM-5.3 | 580.065 | 580.065 | 512 | null/null |
| B2 | S1 | 5 | GLM-5.3 → Kimi-K2.6 | 1309.397 | 1309.397 | 512 | null/null |
| B2 | S1 | 6 | Kimi-K2.6 → DeepSeek-V4-Pro | 806.915 | 806.915 | 512 | null/null |
| B2 | S1 | 7 | DeepSeek-V4-Pro → Kimi-K2.6 | 1020.107 | 1020.107 | 512 | null/null |
| B2 | S2 | 2 | GLM-5.3 → DeepSeek-V4-Pro | 867.396 | 867.396 | 0 | null/null |
| B2 | S2 | 3 | DeepSeek-V4-Pro → Kimi-K2.6 | 1358.837 | 1358.837 | 0 | null/null |
| B2 | S2 | 4 | Kimi-K2.6 → DeepSeek-V4-Pro | 558.048 | 558.048 | 512 | null/null |
| B2 | S2 | 5 | DeepSeek-V4-Pro → GLM-5.3 | 694.768 | 694.768 | 512 | null/null |
| B2 | S2 | 6 | GLM-5.3 → Kimi-K2.6 | 1312.718 | 1312.718 | 512 | null/null |
| B2 | S2 | 7 | Kimi-K2.6 → GLM-5.3 | 552.473 | 552.473 | 512 | null/null |
| B2 | S3 | 2 | DeepSeek-V4-Pro → Kimi-K2.6 | 1500.267 | 1500.267 | 0 | null/null |
| B2 | S3 | 3 | Kimi-K2.6 → GLM-5.3 | 623.301 | 623.301 | 0 | null/null |
| B2 | S3 | 4 | GLM-5.3 → Kimi-K2.6 | 1367.576 | 1367.576 | 512 | null/null |
| B2 | S3 | 5 | Kimi-K2.6 → DeepSeek-V4-Pro | 744.235 | 744.235 | 512 | null/null |
| B2 | S3 | 6 | DeepSeek-V4-Pro → GLM-5.3 | 586.631 | 586.631 | 512 | null/null |
| B2 | S3 | 7 | GLM-5.3 → DeepSeek-V4-Pro | 719.855 | 719.855 | 512 | null/null |

### B1 按双端 Store 状态分组

整段切换时间只在相同 P/D 命中组合内汇总。Store 读入字节按原生文件读取完成记录。该字段描述进入 Store 的权重 payload，底层物理介质实际读取字节需额外取证。

| P/D Store 状态 | 有效位置 n | B1 T_net 中位数 s | 同位置 B2 T_net 中位数 s | 逐对差 B1−B2 中位数 s | P/D 命中字节合计 GiB | P/D 读入字节合计 GiB |
| --- | --- | --- | --- | --- | --- | --- |
| full_miss/full_miss | 17 | 292.652 | 806.915 | -448.341 | 0.000/0.000 | 11880.292/11880.292 |
| partial_hit/partial_hit | 1 | 271.709 | 552.473 | -280.765 | 88.196/88.196 | 617.371/617.371 |

分组差值由同序列同段位逐对计算。每个位置只有一对结果，权重加载路径、引擎与数据介质差异随证据索引保留。
## 表 E4 · 八 rank 端点与缺测

[逐段 CSV](segments.csv) 分别列 P/D 权重准备、checkpoint 重载、显存探测包络与 rank 最大值、GPU KV 分配、可服务及正确响应。三段门禁归因也在 CSV 中单列。缺完整原生端点或该路径无此阶段时，保留 `null`。

| 基线 | 阶段（有端点/正式段数） | P | D |
| --- | --- | --- | --- |
| B1 | weights_s | 21/21 | 21/21 |
| B1 | gpu_memory_probe_s | 0/21 | 0/21 |
| B1 | gpu_kv_alloc_s | 21/21 | 21/21 |
| B1 | kv_registration_s | 0/21 | 0/21 |
| B1 | graph_capture_s | 0/21 | 0/21 |
| B1 | graph_capture_after_first_response_s | 0/21 | 0/21 |
| B2 | weights_s | 21/21 | 21/21 |
| B2 | gpu_memory_probe_s | 0/21 | 0/21 |
| B2 | gpu_kv_alloc_s | 21/21 | 21/21 |
| B2 | kv_registration_s | 0/21 | 0/21 |
| B2 | graph_capture_s | 0/21 | 0/21 |
| B2 | graph_capture_after_first_response_s | 0/21 | 0/21 |


| 基线 | 序列/段 | 目标 | 旧 Worker 退出 P/D s | 权重准备 P/D s | 显存探测 P/D s | GPU KV 分配 P/D s | 切换到可服务 s | 可服务到正确响应 s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B1 | S1/1 | Kimi-K2.6 | null/null | 1086.574/1111.873 | null/null | 459.918/35.997 | 1734.600 | 1.588 |
| B1 | S1/2 | GLM-5.3 | 12.331/6.757 | 121.133/120.166 | null/null | 7.432/7.139 | 290.009 | 0.743 |
| B1 | S1/3 | DeepSeek-V4-Pro | 3.403/3.557 | 140.322/138.788 | null/null | 7.454/45.389 | 438.498 | 0.822 |
| B1 | S1/4 | GLM-5.3 | 7.141/6.982 | 121.176/119.959 | null/null | 7.381/7.112 | 281.897 | 0.720 |
| B1 | S1/5 | Kimi-K2.6 | 3.340/3.360 | 97.036/96.530 | null/null | 52.087/8.355 | 385.749 | 2.074 |
| B1 | S1/6 | DeepSeek-V4-Pro | 7.474/6.744 | 140.509/138.237 | null/null | 8.281/7.556 | 244.559 | 0.813 |
| B1 | S1/7 | Kimi-K2.6 | 6.824/6.953 | 96.938/96.164 | null/null | 8.268/8.602 | 195.307 | 1.271 |
| B1 | S2/1 | GLM-5.3 | null/null | 364.767/374.307 | null/null | 34.744/10.769 | 549.133 | 0.840 |
| B1 | S2/2 | DeepSeek-V4-Pro | 3.314/3.589 | 141.198/140.264 | null/null | 34.711/13.835 | 418.103 | 0.952 |
| B1 | S2/3 | Kimi-K2.6 | 6.842/6.941 | 96.334/95.982 | null/null | 272.022/19.434 | 498.344 | 1.690 |
| B1 | S2/4 | DeepSeek-V4-Pro | 9.867/6.927 | 140.684/139.065 | null/null | 11.791/19.268 | 264.473 | 0.784 |
| B1 | S2/5 | GLM-5.3 | 6.547/6.849 | 120.862/120.186 | null/null | 8.778/9.860 | 291.900 | 0.752 |
| B1 | S2/6 | Kimi-K2.6 | 3.209/3.440 | 96.435/96.310 | null/null | 60.887/13.634 | 376.229 | 1.398 |
| B1 | S2/7 | GLM-5.3 | 6.373/6.829 | 106.474/105.502 | null/null | 7.011/10.566 | 271.063 | 0.646 |
| B1 | S3/1 | DeepSeek-V4-Pro | null/null | 615.048/543.576 | null/null | 21.408/13.409 | 753.072 | 0.890 |
| B1 | S3/2 | Kimi-K2.6 | 11.640/6.947 | 97.697/96.171 | null/null | 106.406/13.014 | 340.877 | 1.472 |
| B1 | S3/3 | GLM-5.3 | 7.115/6.956 | 120.933/120.112 | null/null | 6.877/7.498 | 285.940 | 0.611 |
| B1 | S3/4 | Kimi-K2.6 | 3.209/3.559 | 96.401/95.787 | null/null | 69.789/15.056 | 376.504 | 1.308 |
| B1 | S3/5 | DeepSeek-V4-Pro | 6.385/6.945 | 141.060/139.345 | null/null | 12.059/11.895 | 287.252 | 0.772 |
| B1 | S3/6 | GLM-5.3 | 6.875/7.069 | 120.738/120.108 | null/null | 6.955/7.352 | 279.656 | 0.799 |
| B1 | S3/7 | DeepSeek-V4-Pro | 3.213/3.525 | 139.940/139.036 | null/null | 13.843/7.609 | 370.104 | 0.761 |
| B2 | S1/1 | Kimi-K2.6 | null/null | 1044.275/1090.584 | null/null | 33.842/6.853 | 1205.404 | 1.459 |
| B2 | S1/2 | GLM-5.3 | null/null | 389.395/394.647 | null/null | 25.095/7.463 | 539.439 | 3.286 |
| B2 | S1/3 | DeepSeek-V4-Pro | null/null | 628.500/580.841 | null/null | 126.952/19.312 | 857.844 | 0.846 |
| B2 | S1/4 | GLM-5.3 | null/null | 515.679/369.535 | null/null | 0.129/0.068 | 579.352 | 0.713 |
| B2 | S1/5 | Kimi-K2.6 | null/null | 1218.145/997.224 | null/null | 0.252/0.251 | 1304.977 | 4.419 |
| B2 | S1/6 | DeepSeek-V4-Pro | null/null | 725.517/570.824 | null/null | 0.258/0.318 | 805.880 | 1.034 |
| B2 | S1/7 | Kimi-K2.6 | null/null | 960.740/890.497 | null/null | 0.250/0.250 | 1019.341 | 0.766 |
| B2 | S2/1 | GLM-5.3 | null/null | 336.669/395.591 | null/null | 46.628/14.424 | 570.649 | 0.724 |
| B2 | S2/2 | DeepSeek-V4-Pro | null/null | 647.076/579.215 | null/null | 84.288/15.450 | 862.733 | 4.663 |
| B2 | S2/3 | Kimi-K2.6 | null/null | 1070.468/1106.374 | null/null | 124.714/40.995 | 1357.164 | 1.673 |
| B2 | S2/4 | DeepSeek-V4-Pro | null/null | 543.057/266.024 | null/null | 0.264/0.443 | 556.770 | 1.277 |
| B2 | S2/5 | GLM-5.3 | null/null | 633.613/544.820 | null/null | 0.125/0.065 | 693.978 | 0.790 |
| B2 | S2/6 | Kimi-K2.6 | null/null | 1208.064/953.130 | null/null | 0.311/0.302 | 1305.545 | 7.173 |
| B2 | S2/7 | GLM-5.3 | null/null | 491.323/324.605 | null/null | 0.215/0.057 | 551.385 | 1.088 |
| B2 | S3/1 | DeepSeek-V4-Pro | null/null | 640.385/573.539 | null/null | 10.812/5.885 | 791.164 | 0.843 |
| B2 | S3/2 | Kimi-K2.6 | null/null | 1087.291/1109.071 | null/null | 261.304/39.109 | 1498.800 | 1.467 |
| B2 | S3/3 | GLM-5.3 | null/null | 398.447/393.851 | null/null | 62.355/17.752 | 619.736 | 3.565 |
| B2 | S3/4 | Kimi-K2.6 | null/null | 870.311/462.508 | null/null | 0.261/0.272 | 1366.759 | 0.817 |
| B2 | S3/5 | DeepSeek-V4-Pro | null/null | 716.788/279.871 | null/null | 0.300/0.481 | 743.064 | 1.171 |
| B2 | S3/6 | GLM-5.3 | null/null | 557.435/259.644 | null/null | 0.056/0.046 | 585.913 | 0.718 |
| B2 | S3/7 | DeepSeek-V4-Pro | null/null | 700.214/356.372 | null/null | 0.376/0.518 | 718.576 | 1.279 |

## 双机 1 Hz 内存与释放

整机占用为 MemTotal − MemAvailable。容器 cgroup 三列与宿主机字段使用同一台节点的同一峰值样本。集群合计使用 P/D 共同采样槽。没有两端原始数据时保留 `null`，两个节点的独立峰值无法直接相加。

| 基线 | 序列 | 角色 | 峰值 UTC | 峰值 GiB | 最低可用 GiB | 1 Hz 样本 | AnonPages | SUnreclaim | PageTables | Shmem | Cached | Active(file) | Inactive(file) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B1 | S1 | P | 2026-11-29T16:09:32.000+00:00 | 1828.543 | 94.740 | 4310 | 1712.482 | 71.438 | 3.478 | 2.929 | 83.910 | 52.020 | 29.033 |
| B1 | S1 | D | 2026-11-29T15:37:45.000+00:00 | 1021.229 | 902.054 | 4310 | 901.929 | 72.458 | 1.900 | 3.195 | 879.874 | 568.830 | 307.879 |
| B1 | S2 | P | 2026-11-30T12:26:56.000+00:00 | 1827.606 | 95.677 | 3387 | 1712.440 | 71.381 | 3.481 | 2.929 | 62.375 | 31.694 | 27.855 |
| B1 | S2 | D | 2026-11-30T12:42:56.000+00:00 | 1021.834 | 901.449 | 3387 | 901.590 | 72.162 | 1.910 | 3.195 | 436.730 | 238.738 | 194.800 |
| B1 | S3 | P | 2026-11-30T14:05:02.000+00:00 | 1827.948 | 95.335 | 3433 | 1712.662 | 71.380 | 3.478 | 2.930 | 69.235 | 30.352 | 36.038 |
| B1 | S3 | D | 2026-11-30T14:04:51.000+00:00 | 1019.941 | 903.342 | 3433 | 901.521 | 71.960 | 1.910 | 3.195 | 383.742 | 251.383 | 129.149 |
| B2 | S1 | P | 2026-11-30T16:09:19.000+00:00 | 946.610 | 976.673 | 6663 | 883.572 | 5.217 | 9.968 | 9.212 | 961.493 | 417.332 | 535.016 |
| B2 | S1 | D | 2026-11-30T16:06:44.000+00:00 | 146.453 | 1776.830 | 6663 | 85.561 | 5.907 | 8.419 | 6.258 | 1113.509 | 496.485 | 610.781 |
| B2 | S2 | P | 2026-11-30T17:30:58.000+00:00 | 948.211 | 975.072 | 6251 | 883.384 | 5.203 | 9.525 | 9.211 | 983.145 | 340.438 | 633.548 |
| B2 | S2 | D | 2026-11-30T17:26:48.000+00:00 | 145.045 | 1778.239 | 6251 | 84.079 | 5.881 | 8.342 | 6.257 | 1324.473 | 692.849 | 625.389 |
| B2 | S3 | P | 2026-11-30T20:07:57.000+00:00 | 951.062 | 972.221 | 6685 | 884.317 | 5.212 | 9.510 | 9.213 | 954.364 | 377.776 | 567.429 |
| B2 | S3 | D | 2026-11-30T20:03:01.000+00:00 | 146.826 | 1776.457 | 6685 | 85.887 | 5.882 | 8.276 | 6.258 | 1576.260 | 722.327 | 847.700 |


| 基线 | 序列 | 角色 | 活跃容器 | current GiB | anon+shmem GiB | file−shmem GiB |
| --- | --- | --- | --- | --- | --- | --- |
| B1 | S1 | P | lmcache | 816.215 | 813.982 | 0.596 |
| B1 | S1 | P | store | 867.023 | 865.295 | 0.006 |
| B1 | S1 | P | worker-K | 28.227 | 27.542 | 0.481 |
| B1 | S1 | D | store | 866.975 | 865.248 | 0.011 |
| B1 | S1 | D | worker-K | 510.621 | 31.949 | 477.205 |
| B1 | S2 | P | worker-K | 28.886 | 27.828 | 0.872 |
| B1 | S2 | P | lmcache | 815.917 | 813.923 | 0.362 |
| B1 | S2 | P | store | 866.991 | 865.271 | 0.001 |
| B1 | S2 | D | worker-K | 31.981 | 31.252 | 0.543 |
| B1 | S2 | D | store | 867.052 | 865.302 | 0.032 |
| B1 | S3 | P | lmcache | 816.145 | 813.917 | 0.600 |
| B1 | S3 | P | store | 866.986 | 865.261 | 0.007 |
| B1 | S3 | P | worker-K | 29.245 | 27.857 | 1.141 |
| B1 | S3 | D | store | 866.979 | 865.260 | 0.001 |
| B1 | S3 | D | worker-K | 32.583 | 31.352 | 1.037 |
| B2 | S1 | P | worker-D | 576.532 | 24.984 | 541.502 |
| B2 | S1 | P | lmcache | 815.508 | 813.615 | 0.269 |
| B2 | S1 | P | worker-K | 332.240 | 25.958 | 304.799 |
| B2 | S1 | P | worker-G | 125.040 | 19.661 | 103.625 |
| B2 | S1 | D | worker-D | 697.555 | 25.585 | 662.048 |
| B2 | S1 | D | worker-G | 140.958 | 23.140 | 116.058 |
| B2 | S1 | D | worker-K | 357.915 | 29.482 | 326.924 |
| B2 | S2 | P | worker-D | 686.556 | 25.004 | 651.957 |
| B2 | S2 | P | worker-G | 80.179 | 20.115 | 58.307 |
| B2 | S2 | P | worker-K | 288.736 | 25.343 | 261.917 |
| B2 | S2 | P | lmcache | 815.340 | 813.595 | 0.121 |
| B2 | S2 | D | worker-G | 205.728 | 22.449 | 181.517 |
| B2 | S2 | D | worker-D | 746.980 | 25.552 | 711.386 |
| B2 | S2 | D | worker-K | 453.435 | 28.808 | 423.152 |
| B2 | S3 | P | worker-D | 638.209 | 25.960 | 602.661 |
| B2 | S3 | P | lmcache | 815.477 | 813.662 | 0.194 |
| B2 | S3 | P | worker-G | 167.562 | 19.674 | 146.125 |
| B2 | S3 | P | worker-K | 222.016 | 25.720 | 194.825 |
| B2 | S3 | D | worker-D | 829.302 | 26.158 | 793.347 |
| B2 | S3 | D | worker-G | 496.107 | 22.891 | 471.453 |
| B2 | S3 | D | worker-K | 333.935 | 29.390 | 303.056 |


| 基线 | 序列 | run ID | 配对槽峰值 GiB | P/D 整机峰值 GiB | 共同归零 s |
| --- | --- | --- | --- | --- | --- |
| B1 | S1 | PD-V6-B1-V7C-S1-20261129T090844Z | 2849.098 | 1828.543/1021.229 | 78.978 |
| B1 | S2 | PD-V6-B1-V7C-S2-20261130T115148Z | 2848.947 | 1827.606/1021.834 | 78.978 |
| B1 | S3 | PD-V6-B1-V7C-S3-20261130T133603Z | 2847.848 | 1827.948/1019.941 | 78.978 |
| B2 | S1 | PD-V6-B2-V7B-S1-20261130T143653Z | 1091.025 | 946.610/146.453 | 78.968 |
| B2 | S2 | PD-V6-B2-V7B-S2-20261130T163050Z | 1089.594 | 948.211/145.045 | 78.977 |
| B2 | S3 | PD-V6-B2-V7B-S3-20261130T181751Z | 1092.152 | 951.062/146.826 | 78.974 |

### 待命、恢复与服务阶段峰值

待命期从双端常驻池就绪计至首段派发。恢复期从每段派发计至 Router 可服务，含首段启动。服务期从可服务计至控制器收到首个金标。三类边界都取 P 单调时钟。段间空窗按原采样窗留在整轮峰值，轮末共同归零另列。

P 仅纳入完整采样窗。D 仅采用两端共槽且通过时钟检查的完整样本，其采样窗与保守时钟余量均须落在对应阶段的 P 壁钟包络内。集群相加使用同一合格槽的 P/D 值。实际采样时点、差值及每个峰值的宿主机字节字段见证据索引。缺原始轨迹、时钟或合格样本时，相应峰值保留 `null`。

| 基线 | 序列 | 阶段 | P 峰 GiB | D 峰 GiB | 集群同槽峰 GiB | P/D/配对完整样本 | 节点峰时 Active(file) P/D GiB | 节点峰时 Inactive(file) P/D GiB |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B1 | S1 | 待命期 | null | null | null | 0/0/0 | null/null | null/null |
| B1 | S1 | 恢复期 | 1827.850 | 1019.901 | 2847.202 | 3572/3558/3558 | 51.833/568.830 | 28.528/307.848 |
| B1 | S1 | 服务期 | 1828.158 | null | null | 9/0/0 | 52.019/null | 29.043/null |
| B1 | S2 | 待命期 | 1799.328 | 988.305 | 2787.633 | 5/3/3 | 39.483/0.552 | 59.438/1.266 |
| B1 | S2 | 恢复期 | 1826.560 | 1021.250 | 2847.471 | 2670/2656/2656 | 31.612/238.025 | 27.916/195.129 |
| B1 | S2 | 服务期 | 1826.999 | null | null | 6/0/0 | 31.634/null | 27.941/null |
| B1 | S3 | 待命期 | 1799.108 | 988.219 | 2787.299 | 11/9/9 | 27.052/3.043 | 36.465/5.356 |
| B1 | S3 | 恢复期 | 1826.722 | 1018.954 | 2845.457 | 2691/2677/2677 | 29.872/251.382 | 36.224/129.143 |
| B1 | S3 | 服务期 | 1827.355 | null | null | 7/0/0 | 29.877/null | 36.243/null |
| B2 | S1 | 待命期 | null | null | null | 0/0/0 | null/null | null/null |
| B2 | S1 | 恢复期 | 946.610 | 146.453 | 1091.025 | 6313/6299/6299 | 417.332/496.485 | 535.016/610.781 |
| B2 | S1 | 服务期 | 944.520 | 143.484 | 1087.125 | 12/5/5 | 684.466/841.657 | 254.864/204.429 |
| B2 | S2 | 待命期 | null | null | null | 0/0/0 | null/null | null/null |
| B2 | S2 | 恢复期 | 948.211 | 145.045 | 1089.306 | 5900/5886/5886 | 340.438/692.849 | 633.548/625.389 |
| B2 | S2 | 服务期 | 945.018 | 143.603 | 1088.574 | 17/8/8 | 491.362/878.714 | 440.171/461.245 |
| B2 | S3 | 待命期 | null | null | null | 0/0/0 | null/null | null/null |
| B2 | S3 | 恢复期 | 951.062 | 146.826 | 1092.152 | 6323/6309/6309 | 377.776/722.327 | 567.429/847.700 |
| B2 | S3 | 服务期 | 943.495 | 138.019 | 1078.879 | 10/1/1 | 679.419/984.797 | 284.976/448.028 |

## 磁盘介质、镜像与持久化 JIT

镜像体积按 Docker 报告的每个镜像逻辑体积单列。共享层明细在原生账本保留，镜像体积无法直接相加。权重 Store 与 JIT 实际分配在各类别内按设备及 inode 去重。启动器未归档运行期磁盘账本时，已核验的补采单列为清场后回读，缺测保留 `null`。

| 基线 | 序列 | 角色 | 采样时点 | 用途 | 模型 | 文件系统 | 实配 GiB |
| --- | --- | --- | --- | --- | --- | --- | --- |
| B1 | S1 | D | 运行期 | checkpoint | K | xfs | null |
| B1 | S1 | D | 运行期 | checkpoint | D | xfs | null |
| B1 | S1 | D | 运行期 | checkpoint | G | nfs4 | null |
| B1 | S1 | D | 运行期 | jit | D | xfs | 1.765 |
| B1 | S1 | D | 运行期 | jit | G | xfs | 0.048 |
| B1 | S1 | D | 运行期 | jit | K | xfs | 14.245 |
| B1 | S1 | D | 运行期 | store | G | xfs | 705.572 |
| B1 | S1 | D | 运行期 | store | K | xfs | 574.654 |
| B1 | S1 | D | 运行期 | store | D | xfs | 817.465 |
| B1 | S1 | P | 运行期 | checkpoint | K | xfs | null |
| B1 | S1 | P | 运行期 | checkpoint | D | nfs4 | null |
| B1 | S1 | P | 运行期 | checkpoint | G | nfs4 | null |
| B1 | S1 | P | 运行期 | jit | D | xfs | 2.581 |
| B1 | S1 | P | 运行期 | jit | G | xfs | 0.048 |
| B1 | S1 | P | 运行期 | jit | K | xfs | 12.757 |
| B1 | S1 | P | 运行期 | store | G | xfs | 705.572 |
| B1 | S1 | P | 运行期 | store | K | xfs | 574.654 |
| B1 | S1 | P | 运行期 | store | D | xfs | 817.465 |
| B1 | S2 | D | 运行期 | checkpoint | K | xfs | null |
| B1 | S2 | D | 运行期 | checkpoint | G | xfs | null |
| B1 | S2 | D | 运行期 | checkpoint | D | xfs | null |
| B1 | S2 | D | 运行期 | jit | D | xfs | 3.171 |
| B1 | S2 | D | 运行期 | jit | G | xfs | 0.048 |
| B1 | S2 | D | 运行期 | jit | K | xfs | 18.206 |
| B1 | S2 | D | 运行期 | store | G | xfs | 705.572 |
| B1 | S2 | D | 运行期 | store | K | xfs | 574.654 |
| B1 | S2 | D | 运行期 | store | D | xfs | 817.465 |
| B1 | S2 | P | 运行期 | checkpoint | K | xfs | null |
| B1 | S2 | P | 运行期 | checkpoint | G | xfs | null |
| B1 | S2 | P | 运行期 | checkpoint | D | xfs | null |
| B1 | S2 | P | 运行期 | jit | D | xfs | 3.975 |
| B1 | S2 | P | 运行期 | jit | G | xfs | 0.048 |
| B1 | S2 | P | 运行期 | jit | K | xfs | 16.709 |
| B1 | S2 | P | 运行期 | store | G | xfs | 705.572 |
| B1 | S2 | P | 运行期 | store | K | xfs | 574.654 |
| B1 | S2 | P | 运行期 | store | D | xfs | 817.465 |
| B1 | S3 | D | 运行期 | checkpoint | K | xfs | null |
| B1 | S3 | D | 运行期 | checkpoint | G | xfs | null |
| B1 | S3 | D | 运行期 | checkpoint | D | xfs | null |
| B1 | S3 | D | 运行期 | jit | D | xfs | 4.015 |
| B1 | S3 | D | 运行期 | jit | G | xfs | 0.048 |
| B1 | S3 | D | 运行期 | jit | K | xfs | 19.982 |
| B1 | S3 | D | 运行期 | store | G | xfs | 705.572 |
| B1 | S3 | D | 运行期 | store | K | xfs | 574.654 |
| B1 | S3 | D | 运行期 | store | D | xfs | 817.465 |
| B1 | S3 | P | 运行期 | checkpoint | K | xfs | null |
| B1 | S3 | P | 运行期 | checkpoint | G | xfs | null |
| B1 | S3 | P | 运行期 | checkpoint | D | xfs | null |
| B1 | S3 | P | 运行期 | jit | D | xfs | 4.810 |
| B1 | S3 | P | 运行期 | jit | G | xfs | 0.048 |
| B1 | S3 | P | 运行期 | jit | K | xfs | 18.481 |
| B1 | S3 | P | 运行期 | store | G | xfs | 705.572 |
| B1 | S3 | P | 运行期 | store | K | xfs | 574.654 |
| B1 | S3 | P | 运行期 | store | D | xfs | 817.465 |
| B2 | S1 | D | 清场后回读 | checkpoint | K | xfs | null |
| B2 | S1 | D | 清场后回读 | checkpoint | G | xfs | null |
| B2 | S1 | D | 清场后回读 | checkpoint | D | xfs | null |
| B2 | S1 | D | 清场后回读 | jit | D | xfs | 4.297 |
| B2 | S1 | D | 清场后回读 | jit | G | xfs | 0.048 |
| B2 | S1 | D | 清场后回读 | jit | K | xfs | 20.710 |
| B2 | S1 | P | 清场后回读 | checkpoint | K | xfs | null |
| B2 | S1 | P | 清场后回读 | checkpoint | G | xfs | null |
| B2 | S1 | P | 清场后回读 | checkpoint | D | xfs | null |
| B2 | S1 | P | 清场后回读 | jit | D | xfs | 5.089 |
| B2 | S1 | P | 清场后回读 | jit | G | xfs | 0.048 |
| B2 | S1 | P | 清场后回读 | jit | K | xfs | 19.207 |
| B2 | S2 | D | 清场后回读 | checkpoint | K | xfs | null |
| B2 | S2 | D | 清场后回读 | checkpoint | G | xfs | null |
| B2 | S2 | D | 清场后回读 | checkpoint | D | xfs | null |
| B2 | S2 | D | 清场后回读 | jit | D | xfs | 4.578 |
| B2 | S2 | D | 清场后回读 | jit | G | xfs | 0.048 |
| B2 | S2 | D | 清场后回读 | jit | K | xfs | 21.439 |
| B2 | S2 | P | 清场后回读 | checkpoint | K | xfs | null |
| B2 | S2 | P | 清场后回读 | checkpoint | G | xfs | null |
| B2 | S2 | P | 清场后回读 | checkpoint | D | xfs | null |
| B2 | S2 | P | 清场后回读 | jit | D | xfs | 5.368 |
| B2 | S2 | P | 清场后回读 | jit | G | xfs | 0.048 |
| B2 | S2 | P | 清场后回读 | jit | K | xfs | 19.934 |
| B2 | S3 | D | 清场后回读 | checkpoint | K | xfs | null |
| B2 | S3 | D | 清场后回读 | checkpoint | G | xfs | null |
| B2 | S3 | D | 清场后回读 | checkpoint | D | xfs | null |
| B2 | S3 | D | 清场后回读 | jit | D | xfs | 4.859 |
| B2 | S3 | D | 清场后回读 | jit | G | xfs | 0.048 |
| B2 | S3 | D | 清场后回读 | jit | K | xfs | 22.167 |
| B2 | S3 | P | 清场后回读 | checkpoint | K | xfs | null |
| B2 | S3 | P | 清场后回读 | checkpoint | G | xfs | null |
| B2 | S3 | P | 清场后回读 | checkpoint | D | xfs | null |
| B2 | S3 | P | 清场后回读 | jit | D | xfs | 5.646 |
| B2 | S3 | P | 清场后回读 | jit | G | xfs | 0.048 |
| B2 | S3 | P | 清场后回读 | jit | K | xfs | 20.660 |


| 基线 | 序列 | 角色 | 采样时点 | 镜像 ID | 逻辑 GiB |
| --- | --- | --- | --- | --- | --- |
| B1 | S1 | D | 运行期 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B1 | S1 | D | 运行期 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B1 | S1 | P | 运行期 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B1 | S1 | P | 运行期 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B1 | S2 | D | 运行期 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B1 | S2 | D | 运行期 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B1 | S2 | P | 运行期 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B1 | S2 | P | 运行期 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B1 | S3 | D | 运行期 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B1 | S3 | D | 运行期 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B1 | S3 | P | 运行期 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B1 | S3 | P | 运行期 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B2 | S1 | D | 清场后回读 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B2 | S1 | D | 清场后回读 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B2 | S1 | P | 清场后回读 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B2 | S1 | P | 清场后回读 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B2 | S2 | D | 清场后回读 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B2 | S2 | D | 清场后回读 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B2 | S2 | P | 清场后回读 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B2 | S2 | P | 清场后回读 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B2 | S3 | D | 清场后回读 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B2 | S3 | D | 清场后回读 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B2 | S3 | P | 清场后回读 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B2 | S3 | P | 清场后回读 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |

逐段 CSV 保留已回读的 JIT 缓存前后字节，原生命中率未观测时保留 `null`。

## 已纳入索引的失败轮

| run ID | 失败记录 |
| --- | --- |
| PD-V6-B1-V7C-S2-20261130T105054Z | ["ValueError: P/D operation failed or omitted a role: {'P': {'ok': False, 'receipt': {'ok': False, 'returncode': 1, 'stdout': '/archive/volume2/pd-1p1d-baselines/runs/PD-V6-B1-V7C-S2-20261130T105054Z/00-G/cold-P.stdout', 'stderr': '/archive/volume2/pd-1p1d-baselines/runs/PD-V6-B1-V7C-S2-20261130T105054Z/00-G/cold-P.stderr'}}, 'D': {'ok': False, 'receipt': {'ok': False, 'returncode': 1, 'stdout': '/archive/volume2/pd-1p1d-baselines/runs/PD-V6-B1-V7C-S2-20261130T105054Z/00-G/cold-D.stdout', 'stderr': '/archive/volume2/pd-1p1d-baselines/runs/PD-V6-B1-V7C-S2-20261130T105054Z/00-G/cold-D.stderr'}}}"] |
| PD-V6-B1-V7C-S2-20261130T111617Z | ['ValueError: P returned an unsuccessful or misbound started receipt', 'one or more owned components failed to stop normally'] |
| PD-V6-B1-V7C-S3-20261130T125121Z | ['ValueError: P returned an unsuccessful or misbound started receipt', 'one or more owned components failed to stop normally'] |
| PD-V6-B2-V7B-S3-20261130T050636Z | [] |


[逐段数据](segments.csv) · [证据索引](evidence-index.json)
