"""Seal a trusted Studio blind suite from standard input with Windows user DPAPI."""

import argparse
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.evolution_gate import seal_suite


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vault", type=Path)
    args = parser.parse_args()
    payload = sys.stdin.buffer.read(512 * 1024 + 1)
    if len(payload) > 512 * 1024:
        parser.error("suite exceeds size limit")
    try:
        file = seal_suite(args.vault, json.loads(payload))
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        parser.exit(1, "Could not seal suite\n")
    print(file.name)


if __name__ == "__main__":
    main()
