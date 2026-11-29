"""Golden reports of the hand-made trees ``tests/data/test1`` ... ``test6``.

They record what the current version reports (characterization, false positives included),
so that a refactoring cannot change it unnoticed; a deliberate change of the analysis or of
the report regenerates them (``PYDFM_UPDATE_GOLDEN=1``) and the diff is reviewed. Paths are
made relative to ``tests/data`` and the order canonicalized: the report follows the order of
directory listings and of Python's string hashes, which vary between runs and file systems.
"""

import os
from pathlib import Path

import pytest
from support import DATA_DIR, TESTS_DIR, run_analysis

GOLDEN_DIR = TESTS_DIR / "golden"
TREES = [f"test{i}" for i in range(1, 7)]


def canonical_report(text: str, base: Path) -> str:
    """Return ``text`` (a report) with relative paths and blocks in a canonical order."""
    text = text.replace(f"{base}{os.sep}", "")
    lines: list[str] = []
    blocks: list[list[str]] = []

    def flush() -> None:
        likeness = [block for block in blocks if block[0].endswith("%")]
        groups = [block for block in blocks if not block[0].endswith("%")]
        likeness = [[block[0], *sorted(block[1:])] for block in likeness]
        likeness.sort(key=lambda block: (-float(block[0][:-1]), block[1:]))
        for block in sorted(sorted(block) for block in groups) + likeness:
            lines.extend([*block, ""])
        blocks.clear()

    for block_text in text.strip("\n").split("\n\n"):
        block = block_text.split("\n")
        if block[0].startswith("***"):
            flush()
            lines.extend([block[0], ""])
        else:
            blocks.append(block)
    flush()
    return "\n".join(lines)


@pytest.mark.parametrize("name", TREES)
def test_golden_report(name: str) -> None:
    result = run_analysis(DATA_DIR, [name])
    warnings = sorted(error.replace(f"{DATA_DIR}{os.sep}", "") for error in result.errors)
    actual = canonical_report(result.report, DATA_DIR) + "\n--- warnings ---\n"
    actual += "".join(f"{warning}\n" for warning in warnings)

    golden = GOLDEN_DIR / f"{name}.txt"
    if os.environ.get("PYDFM_UPDATE_GOLDEN"):
        golden.write_text(actual, encoding="utf-8")
        pytest.skip(f"{golden} updated")
    assert actual == golden.read_text(encoding="utf-8")
