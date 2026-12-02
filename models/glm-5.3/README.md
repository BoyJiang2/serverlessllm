# GLM-5.3

## Model revision and sizes

Checkpoint revision `aca966e4e02791568aa6a4ced368624b3d897f42` contains 755,632,050,320 SafeTensors shard bytes. The verified B1 Store tree contains 97 regular files totaling 757,601,997,503 bytes. [Model contract](model-contract.json)

## Fixed image and vLLM

Use vLLM `0.30.0` and image config ID `sha256:d076d77d8dade699041dbcb6bb989a058e51b532e6367f13f80b5a4e63ee5c53`. The checkpoint path inside the container is `/mnt/raid/models/GLM-5.3`. [Overlay and patch hashes](pd-overlays/manifest.json)

## Two-host 1P+1D

Confirm the P/D site inputs before materializing the 813 GiB protocol. The overlay index records the bindings actually used by this model and links the shared controller sources. [Reproduction guide](../../experiments/three-model-switching/weight-store-and-sleep-l2/reproduce/README.md) · [Store conversion](store-convert/README.md)

## Historical single-model archive

GLM-5.1 FP8 has separate historical single-model evidence. [Historical archive](../../glm/README.md)
