# 三模型适配

双机 1P+1D 使用 Kimi-K2.6、GLM-5.3 和 DeepSeek-V4-Pro。每个目录提供固定权重与镜像合同、角色 overlay 索引和 Store 转换入口。

[Kimi-K2.6](kimi-k2.6/README.md) · [GLM-5.3](glm-5.3/README.md) · [DeepSeek-V4-Pro](deepseek-v4-pro/README.md)

先按复现说明确认大文件路径和来源。合同中的 SafeTensors 字节数只计权重分片，Store 字节数计已验收目录内的全部常规文件。 [合同 Schema](model-contract.schema.json) · [813 GiB 双机复现](../experiments/three-model-switching/weight-store-and-sleep-l2/reproduce/README.md)
