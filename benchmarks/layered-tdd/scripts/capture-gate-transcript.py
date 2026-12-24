#!/usr/bin/env python3
"""Keep only the human-gate sections of a Conductor run log, styling included.

The output feeds the runner replay test: every gate and prompt a real run has
shown must stay recognisable. Add the transcript of each new benchmark run to
benchmarks/layered-tdd/tests/fixtures/gate-transcripts/.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

AGENT = re.compile(r"Agent: (?:\x1b\[[0-9;]*m)*(?P<name>\w+)")


def gate_sections(text: str) -> str:
    kept, inside = [], False
    for line in text.splitlines(keepends=True):
        match = AGENT.search(line)
        if match:
            inside = match.group("name").endswith("_gate")
        if inside:
            kept.append(line)
    return "".join(kept)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_log", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(gate_sections(args.run_log.read_text(encoding="utf-8", errors="replace")),
                           encoding="utf-8")


if __name__ == "__main__":
    main()
