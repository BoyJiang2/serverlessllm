"""GLM-5.3 TP8 raw Store export for a guarded fixed-image container.

The rank sealing algorithm comes from the original GLM-5.3 exporter. A new
completion hash requires a separate B1 qualification before deployment.
"""

import argparse
import importlib.metadata
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from store_tools import BASELINE, REPRO, digest, guard, read, verify_checkpoint, verify_store, write_once

LOADER = BASELINE / "runtime/B1/b1-v6/loader-overlay/glm53_store_loader.py"
PLUGINS = "glm53_store_export"


def seal_store(store, identity, deadline):
    ranks = []
    for rank in range(8):
        directory = store / f'rank_{rank}'
        raw = json.loads((directory / 'raw_state.json').read_bytes())
        assert raw['identity'] == identity and raw['rank'] == rank
        assert raw['state'] == 'before_quantization_postprocessing'
        idx = json.loads((directory / 'tensor_index.json').read_bytes())
        canonical = {n: r for n, r in raw['tensors'].items() if r['bytes'] and 'alias' not in r}
        assert set(idx) == set(canonical) and canonical
        files, total = {}, 0
        for path in sorted(directory.iterdir()):
            assert time.monotonic_ns() < deadline
            stat = path.stat()
            files[path.name] = dict(bytes=stat.st_size, sha256=digest(path), mtime_ns=stat.st_mtime_ns)
            after = path.stat()
            assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
                stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if path.name.startswith('tensor.data_'):
                total += stat.st_size
                with path.open('rb') as stream:
                    os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        ranges = []
        for name, (offset, size, shape, stride, dtype) in idx.items():
            row = canonical[name]
            assert (size, shape, stride, dtype) == (row['bytes'], row['shape'], row['stride'], row['dtype'])
            ranges.append((offset, offset+size))
        ranges.sort()
        assert ranges[0][0] >= 0 and ranges[-1][1] <= total
        assert all(a[1] <= b[0] for a, b in zip(ranges, ranges[1:]))
        ranks.append(dict(rank=rank, files=files, payload_bytes=total, tensors=len(idx)))
    total = sum(r['payload_bytes'] for r in ranks)
    write_once(store / 'COMPLETE.json', dict(identity=identity, ranks=ranks, total_bytes=total))
    return total


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--model", required=True, type=Path)
    cli.add_argument("--store", required=True, type=Path)
    cli.add_argument("--execute", action="store_true")
    cli.add_argument("--guard", type=Path)
    args = cli.parse_args()
    if args.execute and args.guard is None:
        cli.error("--execute requires --guard from the owning container")
    model = verify_checkpoint(args.model, "G")
    store = args.store.resolve()
    if store.exists() or store.is_relative_to(model) or not store.parent.is_dir():
        raise ValueError("require a fresh Store path in an existing approved output directory")
    engine = dict(model=str(model), tokenizer=str(model), tokenizer_mode="auto",
                  safetensors_load_strategy="lazy", trust_remote_code=False, dtype="bfloat16",
                  tensor_parallel_size=8, pipeline_parallel_size=1, distributed_executor_backend="mp",
                  max_model_len=2048, max_num_seqs=1, max_num_batched_tokens=2048,
                  gpu_memory_utilization=0.90, kv_cache_dtype="fp8", kv_cache_memory_bytes=16 * 1024**3,
                  enforce_eager=True, enable_prefix_caching=False, seed=20261024,
                  load_format="sllm_glm53_raw_export")
    if not args.execute:
        print(json.dumps(engine, indent=2))
        return
    deadline = guard(args.guard)
    versions = (importlib.metadata.version("vllm"), importlib.metadata.version("torch"))
    if versions != ("0.30.0", "2.13.0+cu130"):
        raise ValueError(f"GLM export requires the fixed vLLM/Torch pair, found {versions}")
    if os.environ.get("VLLM_PLUGINS") != PLUGINS or os.environ.get("VLLM_USE_DEEP_GEMM_E8M0") != "1":
        raise ValueError("enable the explicit GLM raw export plugin and DeepGEMM E8M0")
    plugins = importlib.metadata.entry_points(group="vllm.general_plugins")
    if not any(p.name == PLUGINS and p.value == "glm53_store_loader:register" for p in plugins):
        raise ValueError("include this directory and the frozen raw loader directory on PYTHONPATH")
    output = Path("/output")
    if not output.is_dir() or any(output.iterdir()):
        raise ValueError("the fixed raw loader requires an empty writable /output")

    import glm53_store_loader
    from sllm_store import _C
    from vllm import LLM, SamplingParams

    metadata = read(REPRO / "manifest.json")["models"]["G"]
    if digest(Path(glm53_store_loader.__file__)) != digest(LOADER):
        raise ValueError("raw loader differs from the published source")
    identity = dict(format="sllm-glm53-fp8-raw-v1", revision=metadata["revision"],
                    config_sha256=digest(model / "config.json"), vllm=versions[0], torch=versions[1],
                    image=metadata["image_id"], extension_sha256=digest(Path(_C.__file__)),
                    tp=8, pp=1, e8m0=True, loader_sha256=digest(LOADER))
    engine["model_loader_extra_config"] = dict(store=str(store), identity=identity)
    store.mkdir()
    llm = LLM(**engine)
    try:
        tokenizer = llm.get_tokenizer()
        prompt = tokenizer.apply_chat_template(
            [dict(role="user", content="What is 17 + 25? Reply with only the number.")],
            tokenize=True, add_generation_prompt=True, reasoning_effort="low")
        ids = prompt if isinstance(prompt, list) else prompt["input_ids"]
        result, = llm.generate([dict(prompt_token_ids=ids)],
                               SamplingParams(max_tokens=256, temperature=0, seed=20261024),
                               use_tqdm=False)
        choice, = result.outputs
        if choice.finish_reason != "stop" or choice.text.rsplit("</think>", 1)[-1].strip() != "42":
            raise ValueError("GLM-5.3 business gold failed")
    finally:
        llm.llm_engine.engine_core.shutdown()
    seal_store(store, identity, deadline)
    observed = verify_store(store, "G", "P", candidate=True)
    print(json.dumps(dict(status="conversion_candidate", runtime_qualified=False, **observed)))


if __name__ == "__main__":
    main()
