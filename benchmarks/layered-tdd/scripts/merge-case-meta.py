#!/usr/bin/env python3
"""Merge a case's static metadata (intent, oracle variant) into case.json."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> None:
    materialized, case_meta = Path(sys.argv[1]), Path(sys.argv[2])
    data = json.loads(materialized.read_text(encoding="utf-8"))
    data.update(json.loads(case_meta.read_text(encoding="utf-8")))
    materialized.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
