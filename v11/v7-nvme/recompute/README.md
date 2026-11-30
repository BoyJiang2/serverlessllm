# v7 联合报告复算

报告使用 qjhs003 的 Prefill 原件与 qjhs002 的 Decode 原件，六轮正式数据每个段位各一对。历史混合介质的 B2 S1、S2 只进入同段位历史对照。失败原件的路径、字节数和 SHA-256 见证据索引。

在 qjhs003 上，进入此目录对应的源码检出，执行以下命令。两个输出目录使用新的临时路径。

```bash
set -euo pipefail
base=/data/brick2/boyjiang/pd-1p1d-baselines
tmp=$(mktemp -d)
common=(
  --b1 "$base/receipts/PD-V7-B1-FORMAL-S1S2S3-20261130T133603Z.json"
  --b2 "$base/receipts/PD-V7-B2-NVME-FORMAL-S1S2S3-20261130T181751Z.json"
  --mixed-b2 "$base/receipts/PD-V7-B2-FORMAL-S1-20261129T040700Z.json"
  --mixed-b2 "$base/receipts/PD-V7-B2-FORMAL-S2-20261130T031731Z.json"
)
python3 -B render_v7_report.py "${common[@]}" --decode-files-from with-startup > "$tmp/decode-files"
mkdir "$tmp/decode-runs"
rsync -a --files-from="$tmp/decode-files" -e 'ssh -o BatchMode=yes -o ConnectTimeout=8' \
  172.31.0.4:/data/brick1/boyjiang/pd-1p1d-baselines/runs/ "$tmp/decode-runs/"
python3 -B render_v7_report.py "${common[@]}" --decode-runs "$tmp/decode-runs" \
  --failure "$base/runs/PD-V6-B1-V7C-S2-20261130T105054Z/result.json" \
  --failure "$base/runs/PD-V6-B1-V7C-S2-20261130T111617Z/result.json" \
  --failure "$base/runs/PD-V6-B1-V7C-S3-20261130T125121Z/result.json" \
  --failure "$base/runs/PD-V6-B2-V7B-S3-20261130T050636Z/result.json" \
  --out "$tmp/report-data"
```

将 `report-data` 复制到已有 Matplotlib 的机器。在本目录运行：

```bash
python -B render_v7_report.py --plot-from /path/to/report-data --out /path/to/report-charted
```

离线出图阶段逐一核对输入正文与 CSV 的字节数和 SHA-256，保留四份 CSV 的原始字节。归档报告位于 `qjhs003:/data/brick2/boyjiang/pd-1p1d-baselines/reports/v7-nvme-20261201`。[联合报告](../FINAL-1P1D-S1S2S3-SUMMARY.md) · [证据索引](../evidence-index.json)
