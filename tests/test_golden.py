"""Golden reports of the hand-made trees ``tests/data/test1`` ... ``test6``.

They record the text report of each tree, so that a change of the analysis or of the report
cannot go unnoticed: a deliberate change regenerates them (``PYDFM_UPDATE_GOLDEN=1``) and the
diff is reviewed. The report is deterministic (entries in name order, groups by decreasing
recoverable bytes); paths are made relative to ``tests/data``, and the scan times of the
roots are masked.
"""

import os
import re

import pytest
from support import DATA_DIR, TESTS_DIR, run_analysis

GOLDEN_DIR = TESTS_DIR / "golden"
TREES = [f"test{i}" for i in range(1, 7)]


@pytest.mark.parametrize("name", TREES)
def test_golden_report(name: str) -> None:
    result = run_analysis(DATA_DIR, [name])
    actual = result.report.replace(f"{DATA_DIR}{os.sep}", "")
    actual = re.sub(r" \(scanned [-0-9]+ [:0-9]+\)", " (scanned DATE)", actual)

    golden = GOLDEN_DIR / f"{name}.txt"
    if os.environ.get("PYDFM_UPDATE_GOLDEN"):
        golden.write_text(actual, encoding="utf-8")
        pytest.skip(f"{golden} updated")
    assert actual == golden.read_text(encoding="utf-8")
