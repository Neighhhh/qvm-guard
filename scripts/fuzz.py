#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qvm_guard.fuzz import fuzz_model, fuzz_parser  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Fuzz the QVM Guard parser and model.")
    parser.add_argument(
        "--iterations", type=int, default=200_000, help="parser fuzz iterations"
    )
    parser.add_argument(
        "--model-iterations", type=int, default=5_000, help="model fuzz iterations"
    )
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    started = time.time()
    parser_failure = fuzz_parser(args.iterations, args.seed)
    model_failure = fuzz_model(args.model_iterations, args.seed + 1)

    if parser_failure is not None:
        index, text, error = parser_failure
        print(f"parser crash at iteration {index}: {error!r}", file=sys.stderr)
        print(repr(text), file=sys.stderr)
        return 1
    if model_failure is not None:
        index, text, error = model_failure
        print(f"model crash at iteration {index}: {error!r}", file=sys.stderr)
        print(repr(text), file=sys.stderr)
        return 1

    elapsed = time.time() - started
    print(f"parser: {args.iterations:,} inputs, 0 crashes")
    print(f"model:  {args.model_iterations:,} inputs, 0 crashes")
    print(f"elapsed: {elapsed:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
