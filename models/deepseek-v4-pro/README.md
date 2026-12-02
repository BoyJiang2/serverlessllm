# DeepSeek-V4-Pro

## Model revision and sizes

Checkpoint revision `b5968e9190ef611bbf34a7229255be88a0e937c1` contains 864,721,029,744 SafeTensors shard bytes. The verified B1 Store tree contains 1,508 regular files totaling 877,743,671,307 bytes. [Model contract](model-contract.json)

## Fixed image and vLLM

Use vLLM `0.20.1` and image config ID `sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d`. The checkpoint path inside the container is `/mnt/raid/models/DeepSeek-V4-Pro`. [Overlay and patch hashes](pd-overlays/manifest.json)

## Two-host 1P+1D

Confirm the P/D site inputs before materializing the 813 GiB protocol. The overlay index records the bindings actually used by this model and links the shared controller sources. [Reproduction guide](../../experiments/three-model-switching/weight-store-and-sleep-l2/reproduce/README.md) · [Store conversion](store-convert/README.md)

## Historical single-model archive

Earlier single-host results use their original protocol. [Historical archive](../../deepseek-v4-pro/README.md)
