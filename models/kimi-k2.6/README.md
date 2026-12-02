# Kimi-K2.6

## Model revision and sizes

Checkpoint revision `7eb5002f6aadc958aed6a9177b7ed26bb94011bb` contains 595,177,988,208 SafeTensors shard bytes. The verified B1 Store tree contains 104 regular files totaling 617,029,596,501 bytes. [Model contract](model-contract.json)

## Fixed image and vLLM

Use vLLM `0.20.1` and image config ID `sha256:7d6a368950d1685904baf87e86a2aa7f367c381901cf4a475936d03f2674ad6d`. The checkpoint path inside the container is `/mnt/raid/models/Kimi-K2.6`. [Overlay and patch hashes](pd-overlays/manifest.json)

## Two-host 1P+1D

Confirm the P/D site inputs before materializing the 813 GiB protocol. The overlay index records the bindings actually used by this model and links the shared controller sources. [Reproduction guide](../../experiments/three-model-switching/weight-store-and-sleep-l2/reproduce/README.md) · [Store conversion](store-convert/README.md)

## Historical single-model archive

Earlier single-host results use their original protocol. [Historical archive](../../kimi/README.md)
