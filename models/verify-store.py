"""Check the identity and metadata of an existing frozen Store tree."""

import argparse
import json
from pathlib import Path

from store_tools import verify_store


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("model_key", choices=("K", "G", "D"))
    cli.add_argument("role", choices=("P", "D"))
    cli.add_argument("store", type=Path)
    args = cli.parse_args()
    print(json.dumps(verify_store(args.store, args.model_key, args.role), indent=2))
