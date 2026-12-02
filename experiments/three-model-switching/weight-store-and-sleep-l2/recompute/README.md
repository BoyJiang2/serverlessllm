# v7 联合报告复算

报告使用 prefill-node 的 Prefill 原件与 decode-node 的 Decode 原件，六轮正式数据每个段位各一对。历史混合介质的 B2 S1、S2 只进入同段位历史对照。失败原件的路径、字节数和 SHA-256 见证据索引。

下面的原件重算需要获得完整的 Prefill／Decode 运行日志；发布目录中的回执投影用于查阅。先用本目录已有 CSV 离线重画，可参阅 [复现入口](../reproduce/README.md)。运行原件重算时使用原始回执，按需设置 SLLM_PREFILL_HOST、SLLM_DECODE_HOST 和 SLLM_R24_RUNTIME_ROOT。JIT 和 Store 路径可通过 SLLM_PREFILL_JIT_ROOT、SLLM_DECODE_JIT_ROOT 和 SLLM_DECODE_STORE_ROOTS 指定。

在 Prefill 节点上，进入此目录对应的源码检出，执行以下命令。两个输出目录使用新的临时路径。

```bash
set -euo pipefail
base="${SLLM_PREFILL_ROOT:?set the local Prefill archive root}"
export SLLM_PREFILL_RUNS="$base/runs"
export SLLM_DECODE_RUNS="${SLLM_DECODE_RUNS:?set the original Decode archive runs root}"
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
  "${SLLM_DECODE_SSH:?set the Decode SSH host}:${SLLM_DECODE_RUNS%/}/" "$tmp/decode-runs/"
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

离线出图阶段逐一核对输入正文与 CSV 的字节数和 SHA-256，保留四份 CSV 的原始字节。[联合报告](../FINAL-1P1D-S1S2S3-SUMMARY.md) · [证据索引](../evidence-index.json)
