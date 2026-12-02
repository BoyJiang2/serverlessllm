"""Render or run a TP8 Kimi postprocessed Store candidate in the fixed image."""

import argparse
import importlib.metadata
import json
from pathlib import Path
import shutil
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from store_tools import guard, verify_checkpoint, verify_store, write_once


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--model", type=Path, required=True)
    cli.add_argument("--store", type=Path, required=True)
    cli.add_argument("--execute", action="store_true")
    cli.add_argument("--guard", type=Path)
    args = cli.parse_args()
    if args.execute and args.guard is None:
        cli.error("--execute requires --guard from the owning container")
    model = verify_checkpoint(args.model, "K")
    store = args.store.resolve()
    if store.exists() or store.is_relative_to(model) or not store.parent.is_dir():
        raise ValueError("require a fresh Store path in an existing approved output directory")
    config = dict(model=str(model), tokenizer=str(model), trust_remote_code=True, dtype="bfloat16",
                  load_format="safetensors", tensor_parallel_size=8, pipeline_parallel_size=1,
                  distributed_executor_backend="mp", gpu_memory_utilization=0.90,
                  max_model_len=2048, max_num_batched_tokens=2048, max_num_seqs=1,
                  enforce_eager=True, enable_prefix_caching=False, worker_extension_cls="export_rank.KimiStoreExport")
    if not args.execute:
        print(json.dumps(config, indent=2))
        return
    deadline = guard(args.guard)
    if importlib.metadata.version("vllm") != "0.20.1":
        raise ValueError("the frozen Kimi converter requires vLLM 0.20.1")

    from vllm import LLM

    store.mkdir()
    shutil.copyfile(model / "config.json", store / "config.json")
    llm = LLM(**config)
    try:
        ranks = llm.collective_rpc("export_kimi_store_rank", timeout=max(1, (deadline-time.monotonic_ns())/1e9),
                                   args=(str(store), deadline))
        if sorted(ranks) != list(range(8)):
            raise ValueError("all eight Kimi ranks must finish export")
    finally:
        llm.llm_engine.engine_core.shutdown()
    observed = verify_store(store, "K", "P", candidate=True)
    write_once(store / "COMPLETE.json", dict(format="kimi-postprocessed-export-candidate", ranks=sorted(ranks),
                                            runtime_qualified=False, **observed))


if __name__ == "__main__":
    main()
