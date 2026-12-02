# 1P + 1D 宿主机内存池极端档位消融规范（v7 全本地 NVMe · B1 / B2 五组对比）

> **主工作目录**：`qjhs003:/home/boyjiang/pd-1p1d-baselines/`  
> **与 `AGENTS.md` 的关系**：原 `AGENTS.md`（SHA-256 `99b8ee077526...`）对应的 v7 813 GiB 统一基线 6/6（B1 S1–S3、B2 NVMe S1–S3，固定提交 `3dbf87f372df7c7cf997d583db0fd556edb7f445`）、v6 两份正式回执及旧混合介质 B2 各轮均**永久冻结留档，严禁覆盖或删除**。本文件专用于本轮 **5 组宿主机内存池极端档位消融**。  
> **执行目标**：在 **1P + 1D（qjhs003 = P + Router，qjhs002 = D，两台 8×H20）** 上，沿用全本地 XFS/NVMe 权重源与已锁定生产参数，先完成 **阶段 0 纯 CPU 改造与完整预检**，再在统一序列 **`K → D → G → K → G → D → K`（即 `K-V4-GLM-K-GLM-V4-K`）** 上严格串行跑完 5 组极端档位。

---

## 0. 串行纪律、分组降档与硬门禁

1. **先 CPU 改造与完整预检，再实机占卡**：解除现有代码在计划生成、池启动与验收中对 `813 GiB` Host KV 与 `864 GiB` Store 的硬编码，**明确支持 P/D 双端 Store 容量不同（如组 3 `1,408 / 1,600 GiB`）**。确认双机 16 卡 `0 MiB` 与阶段 0 全部预检回执落盘前，严禁启动任何占卡容器。
2. **严格串行与独立轮次**：按 **组 1（`B1-MIN`）→ 组 2（`B1-MAX-KV`）→ 组 3（`B1-MAX-STORE`）→ 组 4（`B2-MIN-KV`）→ 组 5（`B2-MAX-KV`）** 串行执行，B1 与 B2 严禁并跑。每组使用独立 `run_id`、独立配置锁、独立启停 P 端 LMCache（及 B1 双机 Store 池），轮末双机 16 卡共同归零 `≥ 60s`（Chrony 偏移 `< 50 ms`），严禁跨组复用常驻池。
3. **分组降档与触线判定规则**：
   - 仅当出现**可证实的内存触线（`MemAvailable < 50 GiB` 或 OOM）**时允许按分组规则降档；**1 Hz 采样缺失/采集失败**须与内存触线严格分开判定，不得用降档掩盖采样故障。
   - **每次只调整触线节点上的对应池**，保留原失败 run ID 与完整回执，清场归零后以新 `run_id` 从首段复跑：
     - 组 2（`B1-MAX-KV`）：仅调 P 端 LMCache，每次下调 **`10–20 GiB`**；
     - 组 3（`B1-MAX-STORE`）：仅调触线节点的 Store 池，每次下调 **`16–32 GiB`**；
     - 组 5（`B2-MAX-KV`）：仅调 P 端 LMCache，每次下调 **`32 GiB`**。
   - 报告中统一表述为 **「本次最高通过档位」**，并列最近一次失败档位及调整记录。
4. **宿主机与盘位红线**：
   - 严禁向 `qjhs002:/data/brick0` 写入任何数据/缓存/运行产物；
   - 启动前用 `df -B1` 按实际盘位校验可用空间 **`≥ 50 GiB`**（重点覆盖 `qjhs003:/data/brick1`、`brick2` 与 `qjhs002:/data/brick1`、`brick3`）；
   - D 端 B1 V4 Store 唯一路径固定为 `qjhs002:/data/brick3/boyjiang/pd-1p1d-baselines/v4-store-conversion-20261107T020633Z`；
   - P 端 LMCache 保持 `MPOL_INTERLEAVE`（NUMA 交错），跨机 RoCE 固定 `UCX_IB_ROCE_REACHABILITY_MODE=route`、`UCX_IB_GID_INDEX=3` 与四轨分摊（`mlx5_1`–`mlx5_4`），GLM-5.3 保持 `NCCL_IB_DISABLE=1`；容器均加 `--log-opt max-size=100m --log-opt max-file=3`。

---

## 1. 5 组极端配置与统一序列

### 1.1 统一序列（`EXT` · 7 段 = 1 首段冷启 + 6 次正式切换）
- 序列：**`K → D → G → K → G → D → K`**（`K`=Kimi-K2.6，`D`=DeepSeek-V4-Pro，`G`=GLM-5.3）
- 第 1 段：`K` 首段原生 SafeTensors 冷启（冷页准入 `< 1%`）
- 第 2–7 段（6 次正式切换）：`2: K→D`、`3: D→G`、`4: G→K`、`5: K→G`、`6: G→D`、`7: D→K`
- **特别标注**：第 4 段（`G→K`）虽是 Kimi 的 **Host KV 回访**，但在 B1 里是**本轮首次通过 Store 加载 Kimi**，报告须单独标注，不得与后续回访混谈。

### 1.2 5 组池容量清单

| 组别 | 档位标识 | 基线 | `P Weight Store` | `D Weight Store` | `P Host KV (LMCache)` | `D Host KV` | 触线降档步长（仅调触线节点对应池） |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **组 1** | `B1-MIN` | B1 | `864 GiB` | `864 GiB` | `256 GiB` | `0 GiB` | 固定 |
| **组 2** | `B1-MAX-KV` | B1 | `864 GiB` | `864 GiB` | `853 GiB` | `0 GiB` | P 端 LMCache 每次 `-10` 至 `-20 GiB` |
| **组 3** | `B1-MAX-STORE` | B1 | `1,408 GiB` | `1,600 GiB` | `256 GiB` | `0 GiB` | 触线节点 Store 每次 `-16` 至 `-32 GiB` |
| **组 4** | `B2-MIN-KV` | B2 | `0 GiB` | `0 GiB` | `256 GiB` | `0 GiB` | 固定 |
| **组 5** | `B2-MAX-KV` | B2 | `0 GiB` | `0 GiB` | `1,600 GiB` | `0 GiB` | P 端 LMCache 每次 `-32 GiB` |

### 1.3 沿用不变的 v7 锁定参数与全本地 NVMe 权重源
- 持久化 JIT 缓存原地 bind-mount 复用 `qjhs003:/data/brick2/boyjiang/pd-1p1d-baselines/persistent-jit-cache/{K,G,D}/` 与 `qjhs002:/data/brick1/boyjiang/pd-1p1d-baselines/persistent-jit-cache/{K,G,D}/`。
- 公共引擎参数：`TP8 / DP1 / PP1`、`enable_prefix_caching=True`、P 关闭 CUDA Graph、D 捕图上限 `32`、最大并发 P `256` / D `512`。
- 全本地 XFS/NVMe 权重宿主机源（严禁回退 `/mnt/raid` NFS4）：
  - **Kimi-K2.6 (K)**：P `brick1/boyjiang/kimi-k2.6/checkpoint/7eb5002f...`、D `brick1/boyjiang/kimi-new/checkpoint/7eb5002f...`（`max_model_len=262144`、`batched=16384`、`gpu_mem=0.72/0.72`）
  - **GLM-5.3 (G)**：P/D `/data/brick1/boyjiang/models/GLM-5.3`（`max_model_len=65536`、`batched=16384`、`gpu_mem=0.72/0.72`）
  - **DeepSeek-V4-Pro (D)**：P `/data/brick2/boyjiang/models/DeepSeek-V4-Pro`、D `/data/brick3/models/DeepSeek-V4-Pro`（`max_model_len=131072`、`batched=8192`、`gpu_mem=0.81/0.85`）

---

## 2. 阶段 0 CPU 预检清单与实机验收口径

### 2.1 阶段 0 纯 CPU 预检（逐组落盘回执后方可进入实机）
1. 逐组干跑并核对 **P/D 实际启动命令**、**Store RPC 容量校验**（含组 3 双端异构容量 `1,408 / 1,600 GiB`）、**LMCache 锁页/匿名页回执判定** 与 **`result.json` 验收逻辑**；
2. 按实际加载路径用 `realpath + findmnt -T` 验收分片与容器实际绑定源均为本地 `xfs`（`/dev/nvme*`），挂载回执与权重哈希回执分开保存；
3. 用 `df -B1` 校验实际使用盘位余量 `≥ 50 GiB`，确认双机 16 卡实时 `0 MiB` 与预约窗口。

### 2.2 每组实机验收（两列独立 KV 验收）
- 7/7 金标通过；首段冷页准入（`< 1%`）；
- **两列独立 KV 验收**（同一切换段可同时成立，分列记录）：
  1. **跨模型旧 KV 零命中**：全部 **6/6** 正式切换段 `cross_model_zero_hit = True`；
  2. **同模型回访实读 512 token**：全部 **4/4** 回访段（第 4/5/6/7 段）按同一请求 ID 验证 P 端 LMCache 搬回 `512 token`、P→D NIXL 实传、D 端 `local_cache_tokens=0` 且 `computed_tokens=0`；
- 各档记录 **LMCache 实际锁页模式（pinned / 匿名页 fallback）与驻留字节**，模式变化纳入结果解释；
- 记录首段冷页比例、后续各段实际权重页驻留与 JIT 目录快照；
- 完整双机 1 Hz 内存采样与归因（`min(MemAvailable) ≥ 50 GiB` 与采样完整性独立判定），轮末 16 卡共同归零 `≥ 60s`。

---

## 3. 待验证假设、比较范围与必交产物

1. **待验证假设（严禁预设结论）**：
   - **B1 三档（`B1-MIN` / `B1-MAX-KV` / `B1-MAX-STORE`）**：验证组 3 扩容至 `1,408 / 1,600 GiB` 后哪些段出现全命中、部分命中或全未命中，逐段并列 P/D 实际命中字节、读入字节与切换时间（单独标注第 4 段首次经 Store 加载 Kimi）；验证组 2 高 Host KV 下的本次最高通过档位与内存余量。
   - **B2 两档（`B2-MIN-KV` / `B2-MAX-KV`）**：先检验重载前权重页驻留是否随 P 端 LMCache 扩容（`256 → 1,600 GiB`）而下降，再讨论 Sleep L2 唤醒耗时变化。
2. **比较范围**：
   - 五组各 `n=1`，主结果仅使用同序列（`K-D-G-K-G-D-K`）、同段位的配对差值；
   - 已冻结的历史 `813 GiB` S1–S3 因序列不同，**仅用于提供参考范围**，不与本轮做同段位直接配对。
3. **必交产物**：
   - 五组对比汇总报告、逐段 `segments.csv`、**拉起前待机驻留快照表**（RAM / 容器内存 / 存活与休眠 Worker 数 / 八卡 HBM 合计）、**纯恢复时间拆解表**（基于 `target_begin_ns → first_correct_ns`）、完整 1 Hz 内存（含 `Active(file)` / `Inactive(file)`）、磁盘与 JIT 账本、证据索引、GitHub 固定提交及完工清场回执。
