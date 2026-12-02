# 复算与核验

在 qjhs003 上执行，输出路径须为新目录。脚本从两端的原始运行目录读取证据和哈希。

```bash
python3 -B v11/v7-extreme/recompute/recompute_extreme.py \
  /home/boyjiang/pd-1p1d-baselines/pd-v7-extreme-tiers/receipts \
  /data/brick2/boyjiang/pd-1p1d-baselines/reports/v7-extreme-recomputed \
  --history-segments /data/brick2/boyjiang/pd-1p1d-baselines/reports/v7-nvme-20261201/segments.csv
```

五组运行采用同一顺序。原始时间戳、1 Hz 内存样本、缓存观测及磁盘与 JIT 账本见上一级的证据索引。发布回执绑定固定 GitHub 提交和 qjhs003 的原始清场回执。

首启对照使用各组主序列首段的 Kimi 样本。GLM 与 V4 使用独立的单段计划。
`prepare_extreme.py --cold-model G|D --main-receipt ...` 从该组已通过的运行目录派生，每次保留相同的池容量与 Worker 配置。
`preflight.py --main-result ...` 比对实际模型工件、Worker 参数及冷启步骤。单段回执保存在原始 `receipts/cold-starts` 下，复算时读取该目录。
