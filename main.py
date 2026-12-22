#!/usr/bin/env python3
"""Sandbox entrypoint: stage the predicted-race descriptor for the grader.

Copies PREDICTED.json sitting next to this file (falling back to
/bot/PREDICTED.json) into /output/PREDICTED.json. Standard library only,
fully deterministic: the bytes are copied verbatim, nothing is generated.
"""

import os
import shutil
import sys


def find_source():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "PREDICTED.json"),
        "/bot/PREDICTED.json",
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def main():
    source = find_source()
    if source is None:
        print("PREDICTED.json not found next to main.py or in /bot", file=sys.stderr)
        return 1
    os.makedirs("/output", exist_ok=True)
    destination = os.path.join("/output", "PREDICTED.json")
    # Stage via a temp file in the same directory, then rename, so a
    # reader never sees a half-written descriptor. copyfile (not copy2)
    # keeps source timestamps/metadata out of the result.
    staging = destination + ".tmp"
    shutil.copyfile(source, staging)
    os.replace(staging, destination)
    print(f"staged {source} -> {destination} ({os.path.getsize(destination)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
