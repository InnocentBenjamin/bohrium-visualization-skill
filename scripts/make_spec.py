#!/usr/bin/env python3
"""Generate a complete-delivery chart spec without hand transcription.

Thin wrapper over chart_audit.py --make-spec (same directory), so both
entry points stay identical:

    python3 make_spec.py --data data.csv --out chart_spec.json \
        --summary-out summary_table.md --caption-out caption.md
    python3 make_spec.py --data case.db --table iris --out chart_spec.json \
        --target petal_length --group species

Panels generated: (a) target distribution histogram, (b) key relationship
scatter/line, (c) group comparison box or mean+/-SD bar, (d) missing-value
quality panel, (e) correlation heatmap when >=4 numeric columns.
Checksums, group aggregates, bin counts and the summary table are computed
from source data; run chart_audit.py on the result before plotting.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chart_audit  # noqa: E402

if __name__ == "__main__":
    sys.exit(chart_audit.main(["--make-spec"] + sys.argv[1:]))
