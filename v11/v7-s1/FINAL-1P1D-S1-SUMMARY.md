# v7 三模型 1P+1D 切换验收 · 813 GiB 首批 · S1

qjhs003 为 Prefill 与 Router，qjhs002 为 Decode。两端各 8 张 H20，P 端常驻 813 GiB Host KV。B2 首次从 SafeTensors 冷读，回访在原 Worker 唤醒 Sleep L2 并重载。B1 正式序列首段同样为 SafeTensors 冷读，随后六段由双机各自 864 GiB Store 恢复到新 Worker。

## 验收结论

B2 与 B1 各验收 1 个首段、6 个切换和 7/7 金标。各基线 4 个回访的同一请求均从 P 端 Host KV 搬回 512 token，再由 P→D NIXL 实传，D 端本地缓存及本地重算均为 0。每轮完成双机 16 卡至少 60 秒共同归零。

S1 六次切换累计 B1 为 **1842.463 s**，B2 为 **5581.344 s**。B1 相对 B2 的差值为 **-3738.881 s（-67.0%）**。累计范围为第 2–7 段的 `T_total`，首段和建池在下表单列。

B1 六次切换均为双端 Store 全未命中。对比反映本轮的未命中恢复与 Sleep L2 路径。

S1 每个位置有一对观测。原始回执、派发配置和逐段复算见 [证据索引](evidence-index.json)。

![首段冷启与逐段切换](b1-b2-switch-sequences.png)

## 表 E1 · 实际派发配置

配置来自各轮 P/D 派发计划，计划与可回读的 Worker 原件见证据索引。单独的并发触顶、JIT 命中率和逐请求 Graph 回放均为未观测。

| 基线 | 角色 | 模型 | 启动路径 | 镜像 ID | TP/DP/EP/PP | 上下文上限 | 批 token | GPU 预算比例 | KV dtype | Prefix/Graph |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B2 | P | DeepSeek-V4-Pro | SafeTensors | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 8/1/0/1 | 131072 | 8192 | 0.81 | fp8 | True/False |
| B2 | P | GLM-5.3 | SafeTensors | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 8/1/0/1 | 65536 | 16384 | 0.72 | fp8 | True/False |
| B2 | P | Kimi-K2.6 | SafeTensors | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 8/1/0/1 | 262144 | 16384 | 0.72 | null | True/False |
| B2 | D | DeepSeek-V4-Pro | SafeTensors | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 8/1/0/1 | 131072 | 8192 | 0.85 | fp8 | True/True |
| B2 | D | GLM-5.3 | SafeTensors | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 8/1/0/1 | 65536 | 16384 | 0.72 | fp8 | True/True |
| B2 | D | Kimi-K2.6 | SafeTensors | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 8/1/0/1 | 262144 | 16384 | 0.72 | null | True/True |
| B1 | P | DeepSeek-V4-Pro | SafeTensors | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 8/1/0/1 | 131072 | 8192 | 0.81 | fp8 | True/False |
| B1 | P | GLM-5.3 | SafeTensors | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 8/1/0/1 | 65536 | 16384 | 0.72 | fp8 | True/False |
| B1 | P | Kimi-K2.6 | SafeTensors | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 8/1/0/1 | 262144 | 16384 | 0.72 | null | True/False |
| B1 | P | DeepSeek-V4-Pro | Store | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 8/1/0/1 | 131072 | 8192 | 0.81 | fp8 | True/False |
| B1 | P | GLM-5.3 | Store | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 8/1/0/1 | 65536 | 16384 | 0.72 | fp8 | True/False |
| B1 | P | Kimi-K2.6 | Store | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 8/1/0/1 | 262144 | 16384 | 0.72 | null | True/False |
| B1 | D | DeepSeek-V4-Pro | SafeTensors | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 8/1/0/1 | 131072 | 8192 | 0.85 | fp8 | True/True |
| B1 | D | GLM-5.3 | SafeTensors | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 8/1/0/1 | 65536 | 16384 | 0.72 | fp8 | True/True |
| B1 | D | Kimi-K2.6 | SafeTensors | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 8/1/0/1 | 262144 | 16384 | 0.72 | null | True/True |
| B1 | D | DeepSeek-V4-Pro | Store | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 8/1/0/1 | 131072 | 8192 | 0.85 | fp8 | True/True |
| B1 | D | GLM-5.3 | Store | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 8/1/0/1 | 65536 | 16384 | 0.72 | fp8 | True/True |
| B1 | D | Kimi-K2.6 | Store | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 8/1/0/1 | 262144 | 16384 | 0.72 | null | True/True |


| 基线 | 轮次 | 协议 KV-L3 |
| --- | --- | --- |
| B2 | S1 | 未接入 |
| B1 | S1 | 未接入 |

## 补充验收观测

独立 32K 请求和固定 50 题的结果为未观测（`null`）。S1 金标和跨机 KV 按本轮逐段回执统计。
## 常驻池准备

B1 的 P 端依次启动 LMCache 和 Store，D 端 Store 可与 P 端准备并行。准备墙钟取 P 控制器实测。

| 基线 | 序列 | P LMCache s | P Store s | D Store s | 准备墙钟 s | P Host KV 注册 GiB | Store P/D 注册 GiB |
| --- | --- | --- | --- | --- | --- | --- | --- |
| B2 | S1 | 218.380 | null | null | 218.654 | 0.000 | null/null |
| B1 | S1 | 232.292 | 353.083 | 303.982 | 586.907 | 0.000 | 864.000/864.000 |

## 表 E2 · 首段独立冷启

首段从 P 发出启动指令计至控制器收到 Router 转发的首个正确完整响应。两端的冷页准入随原件索引保留。

| 基线 | 序列 | 模型 | T_total s | T_net s |
| --- | --- | --- | --- | --- |
| B2 | S1 | Kimi-K2.6 | 1354.555 | 1354.555 |
| B1 | S1 | Kimi-K2.6 | 1736.188 | 1736.188 |

## 表 E3 · 正式切换

T_total 为切换指令至首个正确完整响应。T_net 仅扣可证实为人为观察且阻塞后续启动的时间。本批无此类可扣时间，必要释放与无法归因的门禁时间保留。轮末共同归零位于切换窗外。第 1 段是上表的首段。

| 基线 | 序列 | 段 | 源模型 → 目标模型 | T_total s | T_net s | Host KV token | P/D Store 状态 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| B2 | S1 | 2 | Kimi-K2.6 → GLM-5.3 | 705.965 | 705.965 | 0 | null/null |
| B2 | S1 | 3 | GLM-5.3 → DeepSeek-V4-Pro | 749.311 | 749.311 | 0 | null/null |
| B2 | S1 | 4 | DeepSeek-V4-Pro → GLM-5.3 | 611.540 | 611.540 | 512 | null/null |
| B2 | S1 | 5 | GLM-5.3 → Kimi-K2.6 | 1411.380 | 1411.380 | 512 | null/null |
| B2 | S1 | 6 | Kimi-K2.6 → DeepSeek-V4-Pro | 620.174 | 620.174 | 512 | null/null |
| B2 | S1 | 7 | DeepSeek-V4-Pro → Kimi-K2.6 | 1482.973 | 1482.973 | 512 | null/null |
| B1 | S1 | 2 | Kimi-K2.6 → GLM-5.3 | 290.752 | 290.752 | 0 | full_miss/full_miss |
| B1 | S1 | 3 | GLM-5.3 → DeepSeek-V4-Pro | 439.321 | 439.321 | 0 | full_miss/full_miss |
| B1 | S1 | 4 | DeepSeek-V4-Pro → GLM-5.3 | 282.617 | 282.617 | 512 | full_miss/full_miss |
| B1 | S1 | 5 | GLM-5.3 → Kimi-K2.6 | 387.823 | 387.823 | 512 | full_miss/full_miss |
| B1 | S1 | 6 | Kimi-K2.6 → DeepSeek-V4-Pro | 245.372 | 245.372 | 512 | full_miss/full_miss |
| B1 | S1 | 7 | DeepSeek-V4-Pro → Kimi-K2.6 | 196.578 | 196.578 | 512 | full_miss/full_miss |

### B1 按双端 Store 状态分组

整段切换时间只在相同 P/D 命中组合内汇总。Store 读入字节按原生文件读取完成记录。该字段描述进入 Store 的权重 payload，底层物理介质实际读取字节需额外取证。

| P/D Store 状态 | 有效位置 n | B1 T_net 中位数 s | 同位置 B2 T_net 中位数 s | 逐对差 B1−B2 中位数 s | P/D 命中字节合计 GiB | P/D 读入字节合计 GiB |
| --- | --- | --- | --- | --- | --- | --- |
| full_miss/full_miss | 6 | 286.685 | 727.638 | -395.008 | 0.000/0.000 | 4195.286/4195.286 |

分组差值由同序列同段位逐对计算。每个位置只有一对结果，权重加载路径、引擎与数据介质差异随证据索引保留。
## 表 E4 · 八 rank 端点与缺测

[逐段 CSV](segments.csv) 分别列 P/D 权重准备、checkpoint 重载、显存探测包络与 rank 最大值、GPU KV 分配、可服务及正确响应。三段门禁归因也在 CSV 中单列。缺完整原生端点或该路径无此阶段时，保留 `null`。

| 基线 | 阶段（有端点/正式段数） | P | D |
| --- | --- | --- | --- |
| B1 | weights_s | 7/7 | 7/7 |
| B1 | gpu_memory_probe_s | 0/7 | 0/7 |
| B1 | gpu_kv_alloc_s | 7/7 | 7/7 |
| B1 | kv_registration_s | 0/7 | 0/7 |
| B1 | graph_capture_s | 0/7 | 0/7 |
| B1 | graph_capture_after_first_response_s | 0/7 | 0/7 |
| B2 | weights_s | 7/7 | 7/7 |
| B2 | gpu_memory_probe_s | 0/7 | 0/7 |
| B2 | gpu_kv_alloc_s | 7/7 | 7/7 |
| B2 | kv_registration_s | 0/7 | 0/7 |
| B2 | graph_capture_s | 0/7 | 0/7 |
| B2 | graph_capture_after_first_response_s | 0/7 | 0/7 |


| 基线 | 序列/段 | 目标 | 旧 Worker 退出 P/D s | 权重准备 P/D s | 显存探测 P/D s | GPU KV 分配 P/D s | 切换到可服务 s | 可服务到正确响应 s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B2 | S1/1 | Kimi-K2.6 | null/null | 1098.731/1117.199 | null/null | 97.359/7.182 | 1352.946 | 1.609 |
| B2 | S1/2 | GLM-5.3 | null/null | 473.393/471.942 | null/null | 69.019/8.468 | 705.321 | 0.645 |
| B2 | S1/3 | DeepSeek-V4-Pro | null/null | 473.430/575.762 | null/null | 70.853/11.242 | 748.490 | 0.821 |
| B2 | S1/4 | GLM-5.3 | null/null | 559.477/197.637 | null/null | 0.179/0.102 | 610.892 | 0.648 |
| B2 | S1/5 | Kimi-K2.6 | null/null | 1270.193/565.575 | null/null | 0.267/0.251 | 1410.396 | 0.984 |
| B2 | S1/6 | DeepSeek-V4-Pro | null/null | 506.565/221.424 | null/null | 0.291/0.316 | 617.907 | 2.267 |
| B2 | S1/7 | Kimi-K2.6 | null/null | 1279.740/588.669 | null/null | 0.275/0.255 | 1481.742 | 1.231 |
| B1 | S1/1 | Kimi-K2.6 | null/null | 1086.574/1111.873 | null/null | 459.918/35.997 | 1734.600 | 1.588 |
| B1 | S1/2 | GLM-5.3 | 12.331/6.757 | 121.133/120.166 | null/null | 7.432/7.139 | 290.009 | 0.743 |
| B1 | S1/3 | DeepSeek-V4-Pro | 3.403/3.557 | 140.322/138.788 | null/null | 7.454/45.389 | 438.498 | 0.822 |
| B1 | S1/4 | GLM-5.3 | 7.141/6.982 | 121.176/119.959 | null/null | 7.381/7.112 | 281.897 | 0.720 |
| B1 | S1/5 | Kimi-K2.6 | 3.340/3.360 | 97.036/96.530 | null/null | 52.087/8.355 | 385.749 | 2.074 |
| B1 | S1/6 | DeepSeek-V4-Pro | 7.474/6.744 | 140.509/138.237 | null/null | 8.281/7.556 | 244.559 | 0.813 |
| B1 | S1/7 | Kimi-K2.6 | 6.824/6.953 | 96.938/96.164 | null/null | 8.268/8.602 | 195.307 | 1.271 |

## 双机 1 Hz 内存与释放

整机占用为 MemTotal − MemAvailable。容器 cgroup 三列与宿主机字段使用同一台节点的同一峰值样本。集群合计使用 P/D 共同采样槽。没有两端原始数据时保留 `null`，两个节点的独立峰值无法直接相加。

| 基线 | 序列 | 角色 | 峰值 UTC | 峰值 GiB | 最低可用 GiB | 1 Hz 样本 | AnonPages | SUnreclaim | PageTables | Shmem | Cached | Active(file) | Inactive(file) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B2 | S1 | P | 2026-11-29T05:40:45.000+00:00 | 953.812 | 969.471 | 7263 | 890.887 | 5.207 | 9.939 | 9.209 | 977.180 | 379.668 | 588.353 |
| B2 | S1 | D | 2026-11-29T05:36:04.000+00:00 | 148.208 | 1775.075 | 7263 | 85.970 | 6.611 | 8.287 | 6.261 | 1777.296 | 1019.701 | 751.357 |
| B1 | S1 | P | 2026-11-29T16:09:32.000+00:00 | 1828.543 | 94.740 | 4310 | 1712.482 | 71.438 | 3.478 | 2.929 | 83.910 | 52.020 | 29.033 |
| B1 | S1 | D | 2026-11-29T15:37:45.000+00:00 | 1021.229 | 902.054 | 4310 | 901.929 | 72.458 | 1.900 | 3.195 | 879.874 | 568.830 | 307.879 |


| 基线 | 序列 | 角色 | 活跃容器 | current GiB | anon+shmem GiB | file−shmem GiB |
| --- | --- | --- | --- | --- | --- | --- |
| B2 | S1 | P | lmcache | 815.365 | 813.602 | 0.143 |
| B2 | S1 | P | worker-D | 813.187 | 26.621 | 776.686 |
| B2 | S1 | P | worker-K | 173.022 | 25.912 | 145.650 |
| B2 | S1 | P | worker-G | 65.540 | 19.763 | 44.241 |
| B2 | S1 | D | worker-D | 813.960 | 26.037 | 778.101 |
| B2 | S1 | D | worker-K | 513.237 | 29.529 | 482.214 |
| B2 | S1 | D | worker-G | 532.474 | 23.287 | 507.416 |
| B1 | S1 | P | lmcache | 816.215 | 813.982 | 0.596 |
| B1 | S1 | P | store | 867.023 | 865.295 | 0.006 |
| B1 | S1 | P | worker-K | 28.227 | 27.542 | 0.481 |
| B1 | S1 | D | store | 866.975 | 865.248 | 0.011 |
| B1 | S1 | D | worker-K | 510.621 | 31.949 | 477.205 |


| 基线 | 序列 | run ID | 配对槽峰值 GiB | P/D 整机峰值 GiB | 共同归零 s |
| --- | --- | --- | --- | --- | --- |
| B2 | S1 | PD-V6-B2-V7B-S1-20261129T040700Z | 1099.674 | 953.812/148.208 | 78.970 |
| B1 | S1 | PD-V6-B1-V7C-S1-20261129T090844Z | 2849.098 | 1828.543/1021.229 | 78.978 |

### 待命、恢复与服务阶段峰值

待命期从双端常驻池就绪计至首段派发。恢复期从每段派发计至 Router 可服务，含首段启动。服务期从可服务计至控制器收到首个金标。三类边界都取 P 单调时钟。段间空窗按原采样窗留在整轮峰值，轮末共同归零另列。

P 仅纳入完整采样窗。D 仅采用两端共槽且通过时钟检查的完整样本，其采样窗与保守时钟余量均须落在对应阶段的 P 壁钟包络内。集群相加使用同一合格槽的 P/D 值。实际采样时点、差值及每个峰值的宿主机字节字段见证据索引。缺原始轨迹、时钟或合格样本时，相应峰值保留 `null`。

| 基线 | 序列 | 阶段 | P 峰 GiB | D 峰 GiB | 集群同槽峰 GiB | P/D/配对完整样本 | 节点峰时 Active(file) P/D GiB | 节点峰时 Inactive(file) P/D GiB |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B2 | S1 | 待命期 | null | null | null | 0/0/0 | null/null | null/null |
| B2 | S1 | 恢复期 | 953.812 | 148.208 | 1097.943 | 6928/6914/6914 | 379.668/1019.701 | 588.353/751.357 |
| B2 | S1 | 服务期 | 951.711 | null | null | 8/0/0 | 492.356/null | 421.082/null |
| B1 | S1 | 待命期 | null | null | null | 0/0/0 | null/null | null/null |
| B1 | S1 | 恢复期 | 1827.850 | 1019.901 | 2847.202 | 3572/3558/3558 | 51.833/568.830 | 28.528/307.848 |
| B1 | S1 | 服务期 | 1828.158 | null | null | 9/0/0 | 52.019/null | 29.043/null |

## 磁盘介质、镜像与持久化 JIT

镜像体积按 Docker 报告的每个镜像逻辑体积单列。共享层明细在原生账本保留，镜像体积无法直接相加。权重 Store 与 JIT 实际分配在各类别内按设备及 inode 去重。启动器未归档运行期磁盘账本时，已核验的补采单列为清场后回读，缺测保留 `null`。

| 基线 | 序列 | 角色 | 采样时点 | 用途 | 模型 | 文件系统 | 实配 GiB |
| --- | --- | --- | --- | --- | --- | --- | --- |
| B2 | S1 | D | 清场后回读 | checkpoint | K | xfs | null |
| B2 | S1 | D | 清场后回读 | checkpoint | D | xfs | null |
| B2 | S1 | D | 清场后回读 | checkpoint | G | nfs4 | null |
| B2 | S1 | D | 清场后回读 | jit | D | xfs | 1.202 |
| B2 | S1 | D | 清场后回读 | jit | G | xfs | 0.048 |
| B2 | S1 | D | 清场后回读 | jit | K | xfs | 9.555 |
| B2 | S1 | P | 清场后回读 | checkpoint | K | xfs | null |
| B2 | S1 | P | 清场后回读 | checkpoint | D | nfs4 | null |
| B2 | S1 | P | 清场后回读 | checkpoint | G | nfs4 | null |
| B2 | S1 | P | 清场后回读 | jit | D | xfs | 2.024 |
| B2 | S1 | P | 清场后回读 | jit | G | xfs | 0.048 |
| B2 | S1 | P | 清场后回读 | jit | K | xfs | 8.080 |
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


| 基线 | 序列 | 角色 | 采样时点 | 镜像 ID | 逻辑 GiB |
| --- | --- | --- | --- | --- | --- |
| B2 | S1 | D | 清场后回读 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B2 | S1 | D | 清场后回读 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B2 | S1 | P | 清场后回读 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B2 | S1 | P | 清场后回读 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B1 | S1 | D | 运行期 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B1 | S1 | D | 运行期 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |
| B1 | S1 | P | 运行期 | sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d | 19.658 |
| B1 | S1 | P | 运行期 | sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53 | 20.150 |

逐段 CSV 保留已回读的 JIT 缓存前后字节，原生命中率未观测时保留 `null`。

## 已纳入索引的失败轮

| run ID | 失败记录 |
| --- | --- |
| PD-V6-B2-V7B-S1-20261129T020210Z | ['one or more owned components failed to stop normally'] |
| PD-V6-B1-V7C-S1-20261129T061054Z | ['ValueError: P returned an unsuccessful or misbound started receipt', 'one or more owned components failed to stop normally'] |
| PD-V6-B1-V7C-S1-20261129T070824Z | ['ValueError: P returned an unsuccessful or misbound started receipt', 'one or more owned components failed to stop normally'] |
| PD-V6-B1-V7C-S1-20261129T082636Z | ['ValueError: old B1 container did not exit and release'] |


[逐段数据](segments.csv) · [证据索引](evidence-index.json)
