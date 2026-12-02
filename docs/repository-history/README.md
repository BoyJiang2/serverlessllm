# 仓库历史记录

- [REORGANIZATION.json](REORGANIZATION.json) 记录早期 GLM 与 Kimi 目录迁移、文件校验及测试情况。
- [REORGANIZATION-REVIEW.json](REORGANIZATION-REVIEW.json) 记录该次迁移的独立审阅、结论与范围。

两个文件是历史审计记录。当前实验的配置、结果与复现入口见 [仓库首页](../../README.md)。历史实验及其原始发布路径可从 [V11 固定证据快照](https://github.com/BoyJiang2/serverlessllm/tree/a9eecbdc16f2dab446fb5bb3d568f80ef41bbee9) 查阅。

## 固定实验归档

归档标签固定原提交和完整文件树，便于按历史实验自己的版本查看代码、报告和证据。这里列出的历史结果使用各自的统计口径。

DeepSeek-V4-Pro 单机归档收录四条件实验与原生服务。当前公开源码也可从模型目录进入。 [单机归档](https://github.com/BoyJiang2/serverlessllm/tree/archive/deepseek-v4-pro-single-host-20261108) · [四条件协议](https://github.com/BoyJiang2/serverlessllm/blob/69910d3d4294cf9d69cc2f618671493476115106/docs/v4-formal-4x10.md) · [当前源码入口](../../deepseek-v4-pro/README.md)

三模型图 5 归档记录加载阶段的观测端点，并保留出图脚本。 [图 5 归档](https://github.com/BoyJiang2/serverlessllm/tree/archive/three-model-figure5-20261108) · [图 5 端点契约](https://github.com/BoyJiang2/serverlessllm/blob/0c17b0064eb32ae3e1e49d18268cf3ef07686a79/comparison/evidence/three-model-final-20261108/FIG5-CONTRACT.md) · [出图脚本](https://github.com/BoyJiang2/serverlessllm/blob/0c17b0064eb32ae3e1e49d18268cf3ef07686a79/comparison/evidence/three-model-final-20261108/reproduce.py)

三模型统一指标归档收录 GLM 补测，以及对应的报告、指标对照、复算说明和证据索引。 [统一指标归档](https://github.com/BoyJiang2/serverlessllm/tree/archive/three-model-unified-metrics-20261109) · [报告](https://github.com/BoyJiang2/serverlessllm/blob/870d7daac4071790874884d2b3a9bdfc3af00f95/comparison/evidence/three-model-final-20261108/REPORT.md) · [指标对照](https://github.com/BoyJiang2/serverlessllm/blob/870d7daac4071790874884d2b3a9bdfc3af00f95/comparison/evidence/three-model-final-20261108/METRIC-CROSSWALK.md) · [复算说明](https://github.com/BoyJiang2/serverlessllm/blob/870d7daac4071790874884d2b3a9bdfc3af00f95/comparison/evidence/three-model-final-20261108/REPRODUCTION.md) · [原始证据索引](https://github.com/BoyJiang2/serverlessllm/blob/870d7daac4071790874884d2b3a9bdfc3af00f95/comparison/evidence/three-model-final-20261108/EVIDENCE-INDEX.json)
