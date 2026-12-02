# 双机运行环境与真实调用链

## 实验执行源码

双机启动、服务就绪和切换由 B1/B2 的 round 控制器协调。Worker 启动器读取逐轮的 P/D 计划和配套版本，入口负责解析 vLLM 参数。 [B1 round](B1/v6_round.py) · [B2 round](B2/v6_round.py) · [B2 Worker 启动](B2/v6_worker_command.py) · [vLLM CLI 与参数解析](B2/v6_worker_entry.py)

B1 在切换前启动和检查 Store 与 LMCache 服务，新 Worker 通过对应 loader 从权重池恢复。 [Store/LMCache 生命周期](B1/v6_sidecars.py) · [B1 Store 加载](B1/b1-v6/loader-overlay/) · [DeepSeek 原生 Store 与 C++ 源码](../../../../deepseek-v4-pro/native/sllm_store/)

B2 通过控制 socket 在原 Worker 上执行 Sleep L2 切换。V4 与 GLM-5.3 各自维护模型相关的恢复和 FD 绑定实现。 [原 Worker 切换](B2/phase1c_transition.py) · [Sleep 控制 socket](B2/phase1c-overlay/pd_1c_control_socket.py) · [V4 Sleep/FD/Store 实现](../../../../deepseek-v4-pro/pd-overlays/host-kv/) · [GLM 5.3 实现](../../../../glm/pd-overlays/host-kv/)

LMCache Host KV 常驻在 P 端，通过 multiprocess HTTP 服务管理共享池，并使用 VMM FD receiver。归档的服务入口源码 SHA 与发布计划一致。 [启动与池观测](B2/phase1b_lmcache.py) · [实际服务入口](lmcache/formal-nostore-813-reference/overlay/b2_shared_lmcache_server.py)

[source-index.json](source-index.json) 记录已核对的 B1/B2 源码封包、原始和发布 SHA-256。 [绑定来源清单](../reproduce/binding-sources.json) 逐项记录 12 份角色计划使用的部署参数、仓库源码和外部运行件，并链接私有包恢复回执。宿主机部署地址和目录用变量绑定。渲染时会核对源文件，并将 LMCache 启动器内的历史辅助源码 SHA 绑定到本次渲染后的文件。此动作保留原始归档 SHA。

## 重建与复验步骤

从仓库根目录使用 Python 3.10 或更新版本，软件归档恢复依赖 GNU tar 和 zstd。正式环境使用双端 Linux、CUDA/NVIDIA 驱动、Docker/NVIDIA Container Toolkit、8×H20/端、RDMA/NIXL 链路和可满足实验池规模的 RAM。B2 仅在 P 使用 813 GiB Host KV。B1 另外要求 P/D 的 864 GiB 权重 Store。

```bash
base=experiments/three-model-switching/weight-store-and-sleep-l2
python -B "$base/reproduce/check_bundle.py" verify
python -B "$base/runtime/rebuild.py" verify-sources
python -B "$base/runtime/rebuild.py" bindings > /tmp/pd-layout.json
python -B "$base/reproduce/check_bundle.py" bindings --baseline B2 --sequence S1 --role P > /tmp/pd-plan-p-bindings.json
```

填写本地部署目录、主机名和 RDMA 地址。需要同时为 D 指定 P/D 计划各自的只读挂载、checkpoint/Store 根和 JIT 路径。`VOLUME_PREFIX` 和 `VOLUME_SUFFIX` 用于生成旧代码的编号目录，四条 `VOLUME_0` 到 `VOLUME_3` 应采用同一套布局。所有路径可位于新站点或新宿主。

```bash
python -B "$base/runtime/rebuild.py" stage --layout /tmp/pd-layout.json --out /tmp/pd-runtime
python -B "$base/reproduce/check_bundle.py" materialize --baseline B2 --sequence S1 --role P --bindings /tmp/pd-plan-p-bindings.json --out /tmp/pd-plan-p.json
python -B "$base/runtime/rebuild.py" check-inputs --plan /tmp/pd-plan-p.json --artifacts /tmp/pd-artifacts.json
python -B "$base/runtime/rebuild.py" cpu-import --plan /tmp/pd-plan-p.json --runtime-root /tmp/pd-runtime/B2 --model K
```

换节点分别运行。要实际导入镜像，加 `--load-images`。要真正运行设备隐藏的导入验证，加 `cpu-import --execute`；调用原 Worker 命令，要求 runc、网络关闭、没有 GPU 或 RDMA 设备。每种模型、两端分别验证。B1 的 Store Worker 加 `--store`。之后才进入原 `v6_admission`、`v6_sidecars` 和 `v6_round` 的正式门禁，保留请求金标、真实 Host KV/RDMA 回执与双机释放观察。

`pd-artifacts.json` 的 `images` 键以完整 Docker image config ID 为键。每项必须包含本地 Docker save tar 的 `archive` 和经授权发行方给出的 `sha256`。检查器会校验 tar 和内部 config ID，并核对计划中用到的权重元数据、实际分片集合大小及本地挂载。它不替代正式 Store 完整性和 RDMA 检查。

## 依赖与当前缺口

- **Kimi/V4** 使用 vLLM 0.20.1、Torch 2.11.0+cu130。V4 构建档案含 [205 包锁](../../../../deepseek-v4-pro/native/docs/evidence/v4-runtime-contract-cpu/final/pylock.v4-final.toml) 与自定义 vLLM wheel 的 SHA-256。部署还使用外置 NIXL 0.10.1、LMCache 0.5.5 HMA overlay 和 CuMem 库。
- **GLM-5.3** 使用 vLLM 0.30.0、Torch 2.13.0+cu130。引擎镜像审计记录 NIXL 1.4.1 和 LMCache 0.5.5；实际方案还挂载修改后的 GLM runtime dist-packages。 [历史引擎审计](B2/receipts/stage0-engine-artifact-audit-20261122.json) · [固定镜像 ID 和权重 revision](../reproduce/manifest.json)
- 完成独立实机重建需要取得两份固定镜像的授权归档，或提供可复现到等价运行契约的完整基座构建输入。还需补齐外置 Python/native mount 工件和 B1 Store 已转换工件及验证清单。当前公开源码、锁和镜像 ID 能定位这些缺项；仓库没有可供新站点直接下载的固定镜像或完整 GLM 构建锁。
- 首次完整 B1/B2 的模型加载、RDMA、响应金标和双机释放仍需在目标环境验收。

## 2026-12-02 实际导入回执

两份固定 Docker 归档已在 P、D 各自的新 containerd 内容库导入。回执记录归档 SHA-256、完整 Docker config ID、manifest digest 和全部 layer 描述符。验证范围为实际内容导入与读回，容器层未在这个 rootless 内容库解包。

GLM runtime、外置 LMCache/NIXL、B1 Store bridge、CuMem 和模型软件挂载封成两份角色归档，并在新目录校验与解包。B1/B2 三模型各在 P/D 使用恢复的软件挂载和固定镜像进行真实无 GPU Worker 导入，合计 12/12 通过。首次出现的 Mooncake/CuMem 导入错误由只读挂载宿主 `libcuda.so.1` 解决，仍使用 runc、网络关闭和隐藏设备。双端 SLLM Store 原生扩展及 P 端 LMCache HTTP 服务与 VMM FD 入口共 3 项 CPU 导入通过。LMCache 复验使用普通 UID、删除全部 capability 和可写的 Numba 临时缓存，最终无 NVIDIA 字符设备、CUDA 未初始化。六份既有 B1 Store 的完成标记或 rank 布局以及文件元数据均已复核。完整大型权重和专用镜像按授权途径获取。 [脱敏回执](receipts/independent-image-import-20261202.json)

取得私有软件归档后，按所选角色回执写出一个 JSON，把 `runtime-dependencies` 和 `software-overlays` 映射到两份归档 SHA-256。运行：

```bash
python -B "$base/runtime/rebuild.py" restore-software \
  --bundle /path/to/authorized-role-bundle --sha256 /tmp/role-software-sha256.json \
  --binding-template /tmp/pd-plan-p-bindings.json --out /tmp/pd-software
```

使用生成的 `/tmp/pd-software/software-bindings.json` 补齐其余站点绑定后生成角色计划。执行真实的设备隐藏导入时，可加 `--host-libcuda /path/to/libcuda.so.1 --execute`。只绑定用户态驱动库。
