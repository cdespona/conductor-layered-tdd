#!/usr/bin/env python3
"""Set an enforced budget_usd on materialized workflow copies.

Edits the `limits:` block of each workflow file in place (text-level, so the
`!file` tags and comments survive). Only benchmark copies are touched; the
canonical workflow keeps its own limits.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


def set_budget(text: str, budget: float) -> str:
    match = re.search(r"(?m)^(?P<indent>[ \t]*)limits:[ \t]*\n", text)
    if not match:
        raise SystemExit("workflow has no limits block")
    indent = match.group("indent") + "  "
    start = match.end()
    block_end = start
    for line in text[start:].splitlines(keepends=True):
        if line.strip() and not line.startswith(indent):
            break
        block_end += len(line)
    kept = [
        line for line in text[start:block_end].splitlines(keepends=True)
        if not re.match(rf"{indent}(budget_usd|budget_mode):", line)
    ]
    kept.append(f"{indent}budget_usd: {budget}\n")
    kept.append(f"{indent}budget_mode: enforce\n")
    return text[:start] + "".join(kept) + text[block_end:]


def main() -> None:
    budget = float(sys.argv[1])
    for name in sys.argv[2:]:
        path = Path(name)
        if path.is_file():
            path.write_text(set_budget(path.read_text(encoding="utf-8"), budget), encoding="utf-8")


if __name__ == "__main__":
    main()
