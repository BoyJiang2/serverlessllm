# 1C · 控制面放行边界

固定 vLLM 0.20.1 的 `EngineCore.sleep` 先暂停 scheduler，再调用 executor 释放显存。`EngineCore.wake_up(tags)` 在每次分标签唤醒后都会恢复调度。`EngineCore.collective_rpc` 只委派到 Worker，scheduler 的握手发布需要在 EngineCore 内显式调用。

沿用既有 Kimi 的权重映射、checkpoint 重载和 GPU KV 映射顺序。控制器应以同一事务执行双端动作。

1. 关闭两端业务准入，排空已有请求、NIXL 在途读写与握手、P 端 LMCache 操作。
2. 撤回两端 scheduler 的旧握手快照。P 端卸载 LMCache 的 Worker 注册并保留 Host 池，两端在 GPU KV 仍映射时解除 NIXL 传输句柄及内存注册。
3. 执行 Sleep L2 并核对旧 Worker 的 PID、启动时间和释放回执。
4. 分阶段复用原 executor 完成权重复映射、checkpoint 重载和 GPU KV 复映射。在同一批 Worker 重新注册 P 端 LMCache 与两端 NIXL，分别收齐八 rank。
5. 发布两端的新握手快照。验证业务票据携带新代次、旧票据被拒绝、注册视图和两端兼容哈希一致，才恢复 scheduler 和业务准入。
6. 用一个 560-token 请求核对 P 端 512-token Host KV 回读、D 端实收字节和块、正确完整响应。任一中间环节失败时维持关闭准入并保存回执。

源文件为 `vllm/v1/engine/core.py`、`vllm/v1/engine/async_llm.py`、`vllm/entrypoints/serve/sleep/api_router.py`、`vllm/entrypoints/serve/rpc/api_router.py`。冻结镜像的开发模式会挂载通用 `/collective_rpc`、`/sleep`、`/wake_up`。生命周期控制只走独立私有入口，复用既有 EngineCore 和 Worker 接点。业务路由授权不能代替生命周期入口的授权。

此文件记录控制契约。scheduler 发布、Worker 重绑、请求代次和 LMCache 子连接器选择的 CPU 证据分别归档。真实显存重映射、原 Worker 身份、双机传输和释放由 1C 验收。
