"""Run the existing guarded V4 grouped Store conversion entry."""

from pathlib import Path
import runpy


if __name__ == "__main__":
    entry = (Path(__file__).resolve().parents[3]
             / "deepseek-v4-pro/native/benchmarks/v4_store_conversion.py")
    runpy.run_path(str(entry), run_name="__main__")
