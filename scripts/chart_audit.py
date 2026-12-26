#!/usr/bin/env python3
"""Zero-dependency audit + profiling + spec generation for research charts.

One file, Python 3 standard library only. Modes:

    # audit data against a chart spec (single-panel or panels[] multi-panel)
    python3 chart_audit.py --data data.csv --spec chart_spec.json
    python3 chart_audit.py --data case.db --table iris --spec chart_spec.json

    # profile a dataset (shape, missing, duplicates, mean/SD/quantiles,
    # categorical levels, pairwise correlations, suggested target/group)
    python3 chart_audit.py --profile --data data.csv
    python3 chart_audit.py --profile --data case.db --table iris

    # generate a complete auditable spec skeleton (panels + checksums +
    # group aggregates + summary table + caption draft) -- no transcription
    python3 chart_audit.py --make-spec --data data.csv --out chart_spec.json \
        --summary-out summary_table.md --caption-out caption.md

    # extract one SQLite table to CSV, recording table/rows/sha256
    python3 chart_audit.py --extract --data case.db --table iris --out data.csv

    # one-command SAFE BASELINE delivery (step 1 only, not finished work):
    # make-spec + audit + plot.py + copy code + result.json (every
    # output_contract field) + validate; any failure still writes an honest
    # partial/no_chart result.json and exits 1 with the fix to apply.
    # Step 2 (mandatory, see SKILL.md): refine/check against task+dictionary,
    # re-run this same command with --target/--group/--title if needed.
    python3 chart_audit.py --deliver --data data.csv \
        --case /input/case.json --out-dir /app/output

    python3 chart_audit.py --self-test

Exit code 0 = pass, 1 = audit failed / incomplete, 2 = usage / IO error.
A JSON report is printed to stdout in audit mode.

Design rule (anti false-pass): empty data, unparseable numbers, missing
labels/units, value/checksum/aggregate mismatches, undeclared missing-value
handling, clipped axes and misleading truncated bar axes are ERRORS, never
silent passes. Two former hard errors are now WARNINGS because they do not
by themselves falsify the chart: dropping >20% missing rows under a declared
policy, and an axis span >10x the data span (compression, not clipping).
Actual clipping of drawn values remains an error.

Spec v2 summary (full schema in SKILL.md):
- Either a legacy single panel (chart_type/series at top level) or
  {"panels": [panel, ...]} where each panel is audited independently.
- Series verification, cheapest first: "checksum" {n,sum,min,max} over raw y
  (default when n > 30) and "x_checksum" over raw numeric/datetime x;
  "values" verbatim list (small n); "group_values"/"group_sd"/"group_n"
  for group_by + aggregation; "bins"+"bin_counts" for histograms;
  "matrix" for heatmaps. A series declaring none of these is refused.
- "categories" lists the UNIQUE levels of a categorical x/group column
  (order of first appearance), or is omitted. Per-row lists are accepted
  for backward compatibility but warned about.
- "transform": {"type": "standardize|log10|ln", "applies_to": "x|y|both|
  columns", "params": {...}} is recomputed from source: standardize params
  (mean/sd) must match the raw column; drawn/aggregated values are the
  transformed ones; checksums always describe the RAW source values.
- Axis coverage is checked against the values actually drawn (aggregates
  +/- SD, histogram counts, heatmap matrix vs colorbar), not raw rows.
"""
import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

CHART_TYPES = {"bar", "line", "scatter", "box", "histogram", "heatmap"}
MISSING_POLICIES = {"drop", "keep_gap", "impute_mean", "impute_median", "error"}
MISSING_TOKENS = {"", "na", "n/a", "nan", "null", "none", "-", "--"}
AGGREGATIONS = {"mean", "median", "count", "sum", "none",
                "missing_count", "correlation"}
# Word aliases only, matched case-insensitively; unit SYMBOLS keep their
# exact case (MPa is not mpa, mg is not Mg) and are compared case-sensitively.
UNIT_ALIASES = {
    "degc": "°C", "celsius": "°C", "℃": "°C",
    "percent": "%", "percentage": "%",
    "dimensionless": "", "unitless": "", "无量纲": "",
    "seconds": "s", "second": "s", "sec": "s",
    "minutes": "min", "minute": "min",
    "hours": "h", "hour": "h",
    "meters": "m", "metres": "m", "meter": "m",
    "milligrams": "mg", "grams": "g", "kilograms": "kg",
}
DUPLICATE_ROWS_DEFINITION = ("excess rows beyond the first occurrence of "
                             "each identical row")
DATETIME_FORMATS = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d",
                    "%Y/%m/%d %H:%M:%S", "%Y/%m/%d", "%Y-%m-%dT%H:%M")
TARGET_HINT = re.compile(
    r"target|outcome|response|dependent|strength|yield|目标|因变量|强度|响应", re.I)
GROUP_HINT = re.compile(
    r"class|species|cultivar|group|category|label|treatment|类别|组别|分组|品种|处理", re.I)


# ---------------------------------------------------------------- helpers
def norm_unit(u):
    """Canonical unit, case preserved: only known word aliases are mapped
    (case-insensitively); symbols pass through verbatim so MPa stays MPa
    and the header-vs-spec comparison stays case-sensitive."""
    if u is None:
        return None
    s = str(u).strip()
    return UNIT_ALIASES.get(s.lower(), s)


def canon_level(raw):
    """Canonical category label: integer-valued decimal labels from
    float-typed sources (Wine class '1.0') become '1'; other labels
    (including codes like '001') pass through stripped but unchanged."""
    s = str(raw).strip()
    if re.fullmatch(r"-?\d+\.0+", s):
        return str(int(float(s)))
    return s


def level_sort_key(label):
    """Numeric levels sort by value (age 1,3,7,14,28,...), never
    lexicographically (1,14,180,28,...); text levels keep string order
    after numeric ones when mixed."""
    v = parse_number(label)
    return (0, v, "") if v is not None else (1, 0.0, str(label))


def sort_levels(labels):
    """Order group/category levels: numerically when every level is a
    number (ordinal groups such as Concrete age), else order of first
    appearance is preserved by the caller passing appearance order and
    this returning it unchanged for non-numeric levels."""
    labels = list(labels)
    if labels and all(parse_number(x) is not None for x in labels):
        return sorted(labels, key=level_sort_key)
    return labels


def header_unit(header):
    """Unit declared in a header like 'temperature (°C)' or 'mass [mg]'."""
    m = re.search(r"[\(（\[]\s*([^\)）\]]+?)\s*[\)）\]]\s*$", header.strip())
    if not m:
        m = re.search(r"/\s*([A-Za-z°%][\w°%]*)\s*$", header.strip())
    return norm_unit(m.group(1)) if m else None


def base_label(header):
    """Column name without a trailing (unit) suffix, for axis labels."""
    return re.sub(r"\s*[\(（\[][^\)）\]]*[\)）\]]\s*$", "", header.strip()) or header.strip()


def is_missing(raw):
    return raw is None or str(raw).strip().lower() in MISSING_TOKENS


def parse_number(raw):
    """Float or None. Thousands separators / % signs are NOT silently
    accepted: clean upstream so values match the source verbatim."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if math.isfinite(raw) else None
    try:
        v = float(str(raw).strip())
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def parse_datetime(raw):
    s = str(raw).strip()
    for fmt in DATETIME_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def mean(vs):
    return sum(vs) / len(vs)


def sd(vs):
    """Sample SD (ddof=1); 0.0 for n=1 by declared convention."""
    if len(vs) < 2:
        return 0.0
    m = mean(vs)
    return math.sqrt(sum((v - m) ** 2 for v in vs) / (len(vs) - 1))


def quantile(sorted_vs, q):
    """Linear-interpolation quantile (numpy default method)."""
    if not sorted_vs:
        return None
    if len(sorted_vs) == 1:
        return sorted_vs[0]
    pos = q * (len(sorted_vs) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_vs) - 1)
    return sorted_vs[lo] + (sorted_vs[hi] - sorted_vs[lo]) * (pos - lo)


def describe(vs):
    sv = sorted(vs)
    return {"n": len(vs), "mean": mean(vs), "sd": sd(vs),
            "median": quantile(sv, 0.5), "q1": quantile(sv, 0.25),
            "q3": quantile(sv, 0.75), "min": sv[0], "max": sv[-1]}


def pearson(xs, ys):
    if len(xs) < 3:
        return None
    mx, my = mean(xs), mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(sxx * syy)


def close(a, b, tol=1e-6):
    return a is not None and b is not None and abs(a - b) <= tol * max(1.0, abs(b))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class Report:
    def __init__(self):
        self.errors = []
        self.warnings = []
        self.checks = 0
        self.meta = {}
        self.panel_stats = []
        self.quality = {}

    def err(self, msg):
        self.errors.append(msg)

    def warn(self, msg):
        self.warnings.append(msg)

    def ok(self):
        self.checks += 1


# ---------------------------------------------------------------- loading
def list_sqlite_tables(path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    finally:
        con.close()


def load_sqlite(path, rep, table=None):
    try:
        tables = list_sqlite_tables(path)
        if not tables:
            rep.err("sqlite database contains no user tables")
            return None, None
        if table is None and len(tables) > 1:
            rep.err(f"database has multiple tables {tables}; pass --table or "
                    f"declare source_table in spec (refusing to guess)")
            return None, None
        table = table or tables[0]
        if table not in tables:
            rep.err(f"table {table!r} not in database tables {tables}")
            return None, None
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        cur = con.execute(f'SELECT * FROM "{table}"')
        header = [d[0] for d in cur.description]
        rows = cur.fetchall()
        con.close()
    except sqlite3.Error as e:
        rep.err(f"cannot read sqlite database: {e}")
        return None, None
    if not rows:
        rep.err(f"sqlite table {table!r} is empty (no data rows)")
        return None, None
    data = [dict(zip(header, ["" if v is None else str(v) for v in r])) for r in rows]
    rep.meta["source_table"] = table
    rep.meta["sqlite_tables"] = tables
    rep.ok()
    return header, data


def load_data(path, rep, table=None):
    """CSV/TSV/TXT, JSON/JSONL, SQLite (.db/.sqlite). Excel is NOT read:
    convert to CSV first (see SKILL.md) so values stay verbatim."""
    lower = str(path).lower()
    if lower.endswith((".db", ".sqlite", ".sqlite3")):
        return load_sqlite(path, rep, table)
    if lower.endswith((".xlsx", ".xls")):
        rep.err("Excel input is not read directly; export the sheet to CSV "
                "first and audit the CSV (values must stay verbatim)")
        return None, None
    if lower.endswith((".json", ".jsonl")):
        try:
            text = open(path, encoding="utf-8-sig").read()
            records = ([json.loads(l) for l in text.splitlines() if l.strip()]
                       if lower.endswith(".jsonl") else json.loads(text))
            if isinstance(records, dict):
                records = records.get("data") or records.get("records") or []
            if not records or not all(isinstance(r, dict) for r in records):
                rep.err("JSON data must be a non-empty array of objects")
                return None, None
            header = list(records[0].keys())
            data = [{h: ("" if r.get(h) is None else str(r.get(h))) for h in header}
                    for r in records]
            rep.ok()
            return header, data
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
            rep.err(f"cannot read JSON data file: {e}")
            return None, None
    text = None
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = open(path, encoding=enc).read()
            break
        except (OSError, UnicodeDecodeError):
            continue
    if text is None:
        rep.err("cannot read data file (tried utf-8 and gb18030)")
        return None, None
    sample = text[:4096]
    delim = max([",", "\t", ";"], key=lambda d: sample.count(d))
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delim)
            if any(c.strip() for c in r)]
    if len(rows) < 2:
        rep.err("data file is empty or has no data rows (header only / no rows)")
        return None, None
    header = [h.strip() for h in rows[0]]
    if not header or any(not h for h in header):
        rep.err("data header contains empty column names")
        return None, None
    if len(set(header)) != len(header):
        rep.err("data header contains duplicate column names")
        return None, None
    data = []
    for i, r in enumerate(rows[1:], start=2):
        if len(r) != len(header):
            rep.err(f"row {i}: expected {len(header)} fields, got {len(r)}")
            return None, None
        data.append(dict(zip(header, r)))
    rep.ok()
    return header, data


load_csv = load_data  # backward-compatible alias


def extract_table(db_path, table, out_path):
    """Extract one SQLite table to CSV; return provenance record."""
    tables = list_sqlite_tables(db_path)
    if table is None:
        if len(tables) != 1:
            return {"ok": False, "tables": tables,
                    "errors": [f"database has tables {tables}; pass --table"]}
        table = tables[0]
    if table not in tables:
        return {"ok": False, "tables": tables,
                "errors": [f"table {table!r} not in {tables}"]}
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    cur = con.execute(f'SELECT * FROM "{table}"')
    header = [d[0] for d in cur.description]
    rows = cur.fetchall()
    con.close()
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        for r in rows:
            w.writerow(["" if v is None else v for v in r])
    return {"ok": True, "source_db": str(db_path), "source_table": table,
            "tables": tables, "rows": len(rows), "columns": header,
            "extracted_csv": str(out_path), "sha256": sha256_file(out_path)}


# ------------------------------------------------------- column profiling
def classify_columns(header, data):
    """kind: numeric | categorical | datetime. A numeric column whose name
    hints class/label/group and which has <=12 integer levels is treated as
    categorical (e.g. Wine cultivar 1/2/3); other low-cardinality numerics
    stay numeric and may serve as ordinal grouping (e.g. Concrete age)."""
    info = {}
    for h in header:
        vals = [row[h] for row in data]
        present = [v.strip() for v in vals if not is_missing(v)]
        missing = len(vals) - len(present)
        nums = [parse_number(v) for v in present]
        all_num = bool(present) and all(n is not None for n in nums)
        levels = {}
        for v in present:
            levels[canon_level(v)] = levels.get(canon_level(v), 0) + 1
        if present and all(parse_datetime(v) is not None for v in present) \
                and not all_num:
            kind = "datetime"
        elif all_num and GROUP_HINT.search(h) and len(levels) <= 12 \
                and all(float(n).is_integer() for n in nums):
            kind = "categorical"
        elif all_num:
            kind = "numeric"
        else:
            kind = "categorical"
        entry = {"kind": kind, "missing": missing, "n": len(present),
                 "unique": len(levels), "unit_in_header": header_unit(h)}
        if kind == "numeric":
            entry.update(describe(nums))
            entry["zeros"] = sum(1 for n in nums if n == 0)
            entry["negatives"] = sum(1 for n in nums if n < 0)
            entry["integer_levels"] = sorted(set(nums)) if len(set(nums)) <= 30 \
                and all(float(n).is_integer() for n in nums) else None
        elif kind == "categorical":
            entry["levels"] = dict(sorted(levels.items(), key=lambda kv: -kv[1])[:20])
            entry["level_order"] = sort_levels(
                list(dict.fromkeys(canon_level(v) for v in present)))
        else:
            dts = [parse_datetime(v) for v in present]
            entry["min"] = min(dts).isoformat()
            entry["max"] = max(dts).isoformat()
        info[h] = entry
    return info


def numeric_pairs(header, data, cols):
    pairs = []
    for i, a in enumerate(cols):
        for b in cols[i + 1:]:
            xs, ys = [], []
            for row in data:
                x, y = parse_number(row[a]), parse_number(row[b])
                if x is not None and y is not None:
                    xs.append(x)
                    ys.append(y)
            r = pearson(xs, ys)
            if r is not None:
                pairs.append({"x": a, "y": b, "r": r, "n": len(xs)})
    return sorted(pairs, key=lambda p: -abs(p["r"]))


def suggest_group(header, info, max_levels=12):
    """Categorical group column; max_levels=None lifts the <=12 cap (used
    as make-spec fallback so >12 categories get top-11+Other pooling
    instead of silently dropping the grouping). ID-like columns (every
    row unique) are never suggested."""
    cats = [h for h in header if info[h]["kind"] == "categorical"
            and info[h]["unique"] >= 2
            and (max_levels is None or info[h]["unique"] <= max_levels)
            and (max_levels is not None
                 or info[h]["unique"] < max(info[h]["n"], 2))]
    hinted = [h for h in cats if GROUP_HINT.search(h)]
    if hinted:
        return hinted[0]
    return cats[0] if cats else None


def eta_squared(data, value_col, group_col):
    groups = {}
    allv = []
    for row in data:
        v = parse_number(row[value_col])
        if v is None or is_missing(row[group_col]):
            continue
        groups.setdefault(canon_level(row[group_col]), []).append(v)
        allv.append(v)
    if len(groups) < 2 or len(allv) < 3:
        return None
    grand = mean(allv)
    ss_tot = sum((v - grand) ** 2 for v in allv)
    if ss_tot == 0:
        return None
    ss_between = sum(len(vs) * (mean(vs) - grand) ** 2 for vs in groups.values())
    return ss_between / ss_tot


def suggest_target(header, data, info, group):
    """Rule order: name hint > most group-discriminating (eta^2) numeric
    when a group column exists > last numeric column. Never a group col."""
    nums = [h for h in header if info[h]["kind"] == "numeric"]
    if not nums:
        return None
    hinted = [h for h in nums if TARGET_HINT.search(h)]
    if hinted:
        return hinted[0]
    if group:
        scored = [(eta_squared(data, h, group) or -1, h) for h in nums]
        scored.sort(reverse=True)
        if scored and scored[0][0] > 0:
            return scored[0][1]
    return nums[-1]


def count_duplicate_rows(header, data):
    """Excess duplicate rows: rows beyond the first occurrence of each
    identical row (3 identical rows count as 2, not 3)."""
    seen, dup = set(), 0
    for row in data:
        key = tuple(row[h] for h in header)
        if key in seen:
            dup += 1
        seen.add(key)
    return dup


def profile(data_path, table=None):
    rep = Report()
    header, data = load_data(data_path, rep, table)
    if header is None:
        return {"ok": False, "errors": rep.errors}
    dup = count_duplicate_rows(header, data)
    info = classify_columns(header, data)
    nums = [h for h in header if info[h]["kind"] == "numeric"]
    group = suggest_group(header, info)
    return {"ok": True, "rows": len(data), "columns": header,
            "duplicate_rows": dup,
            "duplicate_rows_definition": DUPLICATE_ROWS_DEFINITION,
            "column_profiles": info,
            "correlations": numeric_pairs(header, data, nums)[:15],
            "suggested_group": group,
            "suggested_target": suggest_target(header, data, info, group),
            "source_table": rep.meta.get("source_table")}


# ---------------------------------------------------------------- transform
def apply_transform(rep, transform, axis_letter, raw_values, where):
    """Return drawn values for one axis ('x'/'y') after the declared
    transform, recomputing standardize params against the raw values.
    No transform -> raw values unchanged."""
    if not transform:
        return list(raw_values)
    if not isinstance(transform, dict):
        rep.err(f"{where}.transform must be an object")
        return list(raw_values)
    ttype = transform.get("type", "none")
    applies = transform.get("applies_to", "y")
    if ttype == "none" or applies not in (axis_letter, "both"):
        return list(raw_values)
    params = transform.get("params") or {}
    if ttype == "standardize":
        if len(raw_values) < 2:
            rep.err(f"{where}.transform standardize needs n>=2")
            return list(raw_values)
        m, s = mean(raw_values), sd(raw_values)
        if s == 0:
            rep.err(f"{where}.transform standardize on constant column (sd=0)")
            return list(raw_values)
        if not close(parse_number(params.get("mean")), m) or \
                not close(parse_number(params.get("sd")), s):
            rep.err(f"{where}.transform.params mean/sd {params} do not match "
                    f"recomputed mean={m} sd={s} (declare recomputed params)")
        else:
            rep.ok()
        return [(v - m) / s for v in raw_values]
    if ttype in ("log10", "ln", "log"):
        if any(v <= 0 for v in raw_values):
            rep.err(f"{where}.transform {ttype} requires strictly positive "
                    f"values; data contains <= 0")
            return list(raw_values)
        fn = math.log10 if ttype == "log10" else math.log
        rep.ok()
        return [fn(v) for v in raw_values]
    rep.err(f"{where}.transform.type must be standardize/log10/ln/none, got {ttype!r}")
    return list(raw_values)


def transform_of(panel, series):
    return series.get("transform") or panel.get("transform")


# ---------------------------------------------------------------- axis check
def check_axis(rep, panel, axis_name, values, chart_type, where,
               categorical=False, datetime_values=None):
    """values = numbers actually drawn on this axis (aggregates, counts,
    transformed values). Categorical axes declare scale 'categorical' and
    no min/max. Datetime axes declare ISO min/max."""
    axis = panel.get(axis_name)
    if categorical:
        if axis is None or (isinstance(axis, dict)
                            and axis.get("scale", "categorical") == "categorical"):
            rep.ok()
            return
        rep.warn(f"{where}.{axis_name}: categorical axis should declare "
                 f"scale 'categorical' without numeric min/max")
        return
    if not isinstance(axis, dict):
        rep.err(f"{where}.{axis_name} missing or not an object")
        return
    scale = axis.get("scale", "linear")
    if datetime_values:
        lo, hi = parse_datetime(axis.get("min", "")), parse_datetime(axis.get("max", ""))
        if lo is None or hi is None:
            rep.err(f"{where}.{axis_name} datetime axis must declare ISO "
                    f"min/max strings, got {axis.get('min')!r}/{axis.get('max')!r}")
            return
        if hi <= lo:
            rep.err(f"{where}.{axis_name}: max must be after min")
            return
        if lo > min(datetime_values) or hi < max(datetime_values):
            rep.err(f"{where}.{axis_name} range [{axis['min']}, {axis['max']}] "
                    f"does not cover data datetimes "
                    f"[{min(datetime_values).isoformat()}, "
                    f"{max(datetime_values).isoformat()}] (points clipped)")
        else:
            rep.ok()
        return
    if scale not in ("linear", "log"):
        rep.err(f"{where}.{axis_name}.scale must be 'linear' or 'log', got {scale!r}")
        return
    lo, hi = axis.get("min"), axis.get("max")
    if lo is None or hi is None:
        rep.err(f"{where}.{axis_name} must declare both min and max (no implicit range)")
        return
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
               and math.isfinite(v) for v in (lo, hi)):
        rep.err(f"{where}.{axis_name}.min/max must be finite numbers")
        return
    if scale == "log" and lo <= 0:
        rep.err(f"{where}.{axis_name} log scale requires min > 0, got {lo}")
        return
    if hi <= lo:
        rep.err(f"{where}.{axis_name}: max ({hi}) must be greater than min ({lo})")
        return
    horizontal = panel.get("orientation") == "horizontal"
    value_axis = "x_axis" if (chart_type == "bar" and horizontal) else "y_axis"
    is_bar_value = chart_type == "bar" and axis_name == value_axis
    if values:
        vmin, vmax = min(values), max(values)
        justified = (is_bar_value and lo != 0
                     and str(panel.get("truncated_axis_justification", "")).strip())
        if hi < vmax or (lo > vmin and not justified):
            rep.err(f"{where}.{axis_name} range [{lo}, {hi}] does not cover "
                    f"drawn values [{vmin}, {vmax}] (points/bars clipped)")
        else:
            rep.ok()
        if scale == "log" and vmin <= 0:
            rep.err(f"{where}.{axis_name} uses log scale but drawn values contain <= 0")
        span = vmax - vmin
        if span > 0 and (hi - lo) > 10 * span and not (is_bar_value and lo == 0):
            rep.warn(f"{where}.{axis_name} span [{lo}, {hi}] is >10x drawn-data "
                     f"span [{vmin}, {vmax}]; data will look compressed "
                     f"(warning, not clipping)")
    if is_bar_value:
        if values and min(values) < 0:
            if not (lo <= 0 <= hi):
                rep.err(f"{where}: bar chart with negative values: value axis must include 0")
            else:
                rep.ok()
        elif lo != 0:
            just = str(panel.get("truncated_axis_justification", "")).strip()
            if not just:
                rep.err(f"{where}: bar value-axis min is not 0 and no "
                        f"truncated_axis_justification (misleading truncation)")
            elif len(just) < 20:
                rep.err(f"{where}: truncated_axis_justification must be a "
                        f"substantive explanation (>=20 chars)")
            elif values and lo > 0.8 * max(values):
                rep.err(f"{where}: bar value-axis min={lo} truncates away most "
                        f"of the bars (data max {max(values)}); refusing")
            else:
                rep.warn(f"{where}: bar value axis truncated at {lo}; justification: {just}")
                rep.ok()
        else:
            rep.ok()


# ---------------------------------------------------------------- series audit
def _checksum_check(rep, declared, raw_values, where, field):
    if not isinstance(declared, dict):
        rep.err(f"{where}.{field} must be an object {{n,sum,min,max}}")
        return
    expect = {"n": len(raw_values), "sum": sum(raw_values),
              "min": min(raw_values), "max": max(raw_values)}
    bad = [k for k in expect
           if parse_number(declared.get(k)) is None
           or not close(parse_number(declared.get(k)), expect[k])]
    if bad:
        rep.err(f"{where}.{field} mismatch on {bad}: declared {declared} "
                f"vs recomputed {expect}")
    else:
        rep.ok()


def _categories_check(rep, declared, level_order, where):
    """categories = unique levels (any order, set must match) or, legacy,
    the full per-row list (warned)."""
    if declared is None:
        return
    if not isinstance(declared, list) or not declared:
        rep.err(f"{where}.categories must be a non-empty list of unique levels or omitted")
        return
    decl = [canon_level(c) for c in declared]
    if len(set(decl)) == len(decl):
        if set(decl) != set(level_order):
            rep.err(f"{where}.categories {decl} != unique data levels {level_order}")
        else:
            rep.ok()
    else:
        rep.warn(f"{where}.categories repeats levels; declare unique levels "
                 f"only (or omit categories)")
        if set(decl) != set(level_order):
            rep.err(f"{where}.categories levels {sorted(set(decl))} != data "
                    f"levels {level_order}")


def _aggregate(agg, vs):
    if agg == "mean":
        return mean(vs)
    if agg == "median":
        return quantile(sorted(vs), 0.5)
    if agg == "count":
        return float(len(vs))
    if agg == "sum":
        return sum(vs)
    return None


def audit_series(rep, header, data, panel, s, where, policy):
    """Audit one series; return dict with drawn x/y values + stats."""
    chart_type = panel.get("chart_type")
    out = {"drawn_x": [], "drawn_y": [], "x_categorical": False,
           "x_datetime": [], "stats": {}}
    if not isinstance(s, dict):
        rep.err(f"{where} is not an object")
        return out
    if not str(s.get("name", "")).strip():
        rep.err(f"{where}.name missing or empty")
    agg = s.get("aggregation")
    if agg is not None and agg not in AGGREGATIONS:
        rep.err(f"{where}.aggregation must be one of {sorted(AGGREGATIONS)}, got {agg!r}")
        return out
    transform = transform_of(panel, s)

    # ---- quality panel: missing count per column -------------------------
    if agg == "missing_count":
        cols = s.get("columns") or header
        bad_cols = [c for c in cols if c not in header]
        if bad_cols:
            rep.err(f"{where}.columns not in data header: {bad_cols}")
            return out
        expect = {c: sum(1 for row in data if is_missing(row[c])) for c in cols}
        declared = s.get("group_values")
        if not isinstance(declared, dict) or not declared:
            rep.err(f"{where}.group_values required for missing_count "
                    f"(recomputed per-column missing counts)")
        else:
            bad = [c for c in cols
                   if parse_number(declared.get(c)) != expect[c]]
            extra = set(declared) - set(cols)
            if bad or extra:
                rep.err(f"{where}.group_values mismatch recomputed missing "
                        f"counts for {bad}; unknown columns {sorted(extra)}")
            else:
                rep.ok()
        _categories_check(rep, s.get("categories"), list(cols), where)
        out["drawn_y"] = [float(expect[c]) for c in cols]
        out["x_categorical"] = True
        out["stats"] = {"missing_by_column": expect, "rows": len(data)}
        return out

    # ---- heatmap matrix (correlation or group x column means) ------------
    if chart_type == "heatmap" or agg == "correlation":
        cols = s.get("columns") or []
        if len(cols) < 2 or any(c not in header for c in cols):
            rep.err(f"{where}.columns must list >=2 data columns for heatmap, got {cols}")
            return out
        declared = s.get("matrix")
        if not isinstance(declared, dict) or not declared:
            rep.err(f"{where}.matrix required for heatmap (recomputed and compared)")
            return out
        expect = {}
        if agg == "correlation":
            for a in cols:
                expect[a] = {}
                for b in cols:
                    xs, ys = [], []
                    for row in data:
                        x, y = parse_number(row[a]), parse_number(row[b])
                        if x is not None and y is not None:
                            xs.append(x)
                            ys.append(y)
                    r = 1.0 if a == b else pearson(xs, ys)
                    if r is None:
                        rep.err(f"{where}: correlation undefined for {a!r} vs {b!r} "
                                f"(constant column or n<3)")
                        return out
                    expect[a][b] = r
            out["stats"] = {"correlation_columns": cols}
        else:
            group_by = s.get("group_by")
            if group_by not in header:
                rep.err(f"{where}.group_by={group_by!r} not in data header (heatmap rows)")
                return out
            if agg not in ("mean", "median"):
                rep.err(f"{where}.aggregation must be mean/median for group heatmap")
                return out
            # optional per-column standardization before aggregating
            col_values = {}
            for c in cols:
                raw = [parse_number(row[c]) for row in data
                       if not is_missing(row[c]) and parse_number(row[c]) is not None]
                if transform and transform.get("type") == "standardize" \
                        and transform.get("applies_to") == "columns":
                    params = (transform.get("params") or {}).get(c) or {}
                    m, sdv = mean(raw), sd(raw)
                    if not close(parse_number(params.get("mean")), m) or \
                            not close(parse_number(params.get("sd")), sdv):
                        rep.err(f"{where}.transform.params[{c!r}] {params} != "
                                f"recomputed mean={m} sd={sdv}")
                    col_values[c] = (m, sdv)
                else:
                    col_values[c] = (0.0, 1.0)
            groups = {}
            for row in data:
                if is_missing(row[group_by]):
                    continue
                g = canon_level(row[group_by])
                for c in cols:
                    v = parse_number(row[c])
                    if v is None:
                        continue
                    m, sdv = col_values[c]
                    groups.setdefault(g, {}).setdefault(c, []).append((v - m) / sdv)
            for g, per_col in groups.items():
                expect[g] = {c: _aggregate(agg, vs) for c, vs in per_col.items()}
            out["stats"] = {"heatmap_groups": sort_levels(list(expect)),
                            "columns": cols}
        if agg != "correlation":  # group-row keys: '1.0' declared == '1'
            declared = {canon_level(k): v for k, v in declared.items()}
        bad = []
        for rkey, rowvals in expect.items():
            for ckey, v in rowvals.items():
                dv = parse_number((declared.get(rkey) or {}).get(ckey))
                if dv is None or not close(dv, v):
                    bad.append(f"{rkey}/{ckey}")
        extra = set(declared) - set(expect)
        if bad or extra:
            rep.err(f"{where}.matrix mismatch recomputed values at {bad[:8]}"
                    f"{'...' if len(bad) > 8 else ''}; unknown rows {sorted(extra)}")
        else:
            rep.ok()
        out["drawn_y"] = [v for rowvals in expect.values() for v in rowvals.values()]
        out["x_categorical"] = True
        return out

    # ---- ordinary series --------------------------------------------------
    xcol, ycol = s.get("x_column"), s.get("y_column")
    if chart_type == "histogram" and ycol is None:
        ycol = xcol  # histogram of x_column; y axis is counts
    for field, col in (("x_column", xcol), ("y_column", ycol)):
        if col not in header:
            rep.err(f"{where}.{field}={col!r} not found in data header {header}")
    if xcol not in header or ycol not in header:
        return out
    for col, unit_field in ((xcol, "x_unit"), (ycol, "y_unit")):
        if chart_type == "histogram" and unit_field == "y_unit":
            continue
        hu, su = header_unit(col), norm_unit(panel.get(unit_field))
        if hu is not None and su is not None and hu != su:
            rep.err(f"unit mismatch for column {col!r}: header declares {hu!r} "
                    f"but {where} panel {unit_field} is {su!r}")
        elif hu is not None:
            rep.ok()

    group_by = s.get("group_by")
    if group_by is not None and group_by not in header:
        rep.err(f"{where}.group_by={group_by!r} not found in data header")
        group_by = None
    if group_by is not None and agg is None:
        agg = "none"  # grouping for color/marker only (scatter/line/box)

    xs_raw, ys_raw, cats_raw, dts_raw, group_raw = [], [], [], [], []
    missing_rows = []
    x_is_datetime = None
    for i, row in enumerate(data, start=2):
        xv_raw, yv_raw = row[xcol], row[ycol]
        gv_raw = row[group_by] if group_by else None
        if is_missing(xv_raw) or is_missing(yv_raw) or \
                (group_by and is_missing(gv_raw)):
            missing_rows.append(i)
            continue
        yv = parse_number(yv_raw)
        if yv is None:
            rep.err(f"row {i}: y value {yv_raw!r} in column {ycol!r} is not a finite number")
            continue
        xv = parse_number(xv_raw)
        dt = parse_datetime(xv_raw) if xv is None else None
        if chart_type in ("line", "scatter", "histogram") and xv is None and dt is None:
            rep.err(f"row {i}: x value {xv_raw!r} in column {xcol!r} is neither "
                    f"a finite number nor an ISO datetime")
            continue
        if x_is_datetime is None:
            x_is_datetime = dt is not None
        xs_raw.append(xv)
        dts_raw.append(dt)
        cats_raw.append(canon_level(xv_raw))
        ys_raw.append(yv)
        group_raw.append(canon_level(gv_raw) if group_by else None)

    if missing_rows:
        if policy is None:
            rep.err(f"{where} has missing values at rows {missing_rows} but "
                    f"missing_value_policy is not declared")
        elif policy == "error":
            rep.err(f"{where} has missing values at rows {missing_rows} and "
                    f"policy is 'error'")
        elif len(missing_rows) > 0.2 * len(data):
            rep.warn(f"{where}: policy '{policy}' discards "
                     f"{len(missing_rows)}/{len(data)} rows (>20%); declared "
                     f"in spec/caption, warning not silent deletion")
            rep.ok()
        else:
            rep.warn(f"{where}: {len(missing_rows)} missing row(s) handled by "
                     f"policy '{policy}'")
            rep.ok()
    if not ys_raw:
        rep.err(f"{where} has zero usable data points")
        return out
    if len(ys_raw) < 2 and chart_type in ("line", "scatter"):
        rep.err(f"{where} has only {len(ys_raw)} point(s); {chart_type} needs at least 2")
    else:
        rep.ok()

    # verification declarations (raw source values)
    if (s.get("values") is None and s.get("checksum") is None
            and s.get("group_values") is None and s.get("bin_counts") is None):
        rep.err(f"{where} declares neither values, checksum, group_values nor "
                f"bin_counts; unverifiable series are refused (use checksum "
                f"when n > 30, generated by --make-spec)")
    if s.get("checksum") is not None:
        _checksum_check(rep, s["checksum"], ys_raw, where, "checksum")
    if s.get("x_checksum") is not None:
        if x_is_datetime:
            decl = s["x_checksum"]
            dts = [d for d in dts_raw if d is not None]
            if not isinstance(decl, dict) or decl.get("n") != len(dts) or \
                    parse_datetime(decl.get("min", "")) != min(dts) or \
                    parse_datetime(decl.get("max", "")) != max(dts):
                rep.err(f"{where}.x_checksum {decl} != recomputed datetime "
                        f"n={len(dts)} min={min(dts).isoformat()} max={max(dts).isoformat()}")
            else:
                rep.ok()
        elif all(x is not None for x in xs_raw):
            _checksum_check(rep, s["x_checksum"], xs_raw, where, "x_checksum")
        else:
            rep.warn(f"{where}.x_checksum ignored: x is categorical "
                     f"(declare categories instead)")
    declared = s.get("values")
    if declared is not None:
        if not isinstance(declared, list) or len(declared) != len(ys_raw):
            rep.err(f"{where}.values length "
                    f"{len(declared) if isinstance(declared, list) else 'n/a'} "
                    f"!= data points {len(ys_raw)}")
        else:
            bad = [j for j, (d, y) in enumerate(zip(declared, ys_raw))
                   if parse_number(d) is None or parse_number(d) != y]
            if bad:
                rep.err(f"{where}.values mismatch data at positions {bad} "
                        f"(declared values must match source exactly)")
            else:
                rep.ok()
            if len(ys_raw) > 30:
                rep.warn(f"{where}: n={len(ys_raw)} > 30; prefer checksum over "
                         f"transcribing every value")

    # transformed (drawn) values: transform first, then aggregate
    ys_drawn_all = apply_transform(rep, transform, "y", ys_raw, where)
    if chart_type == "histogram":
        xs_for_bins = apply_transform(rep, transform, "x", xs_raw, where)
    elif all(x is not None for x in xs_raw) and not x_is_datetime:
        xs_drawn = apply_transform(rep, transform, "x", xs_raw, where)
    else:
        xs_drawn = []

    level_col = group_by or (xcol if chart_type in ("bar", "box") else None)
    level_order = []
    if level_col:
        src = group_raw if group_by else cats_raw
        level_order = sort_levels(
            list(dict.fromkeys(v for v in src if v is not None)))
    _categories_check(rep, s.get("categories"), level_order, where)

    stats = {"n": len(ys_raw), "missing_rows": len(missing_rows),
             "y": describe(ys_raw)}
    if group_by:
        per_group = {}
        for g, y in zip(group_raw, ys_raw):
            per_group.setdefault(g, []).append(y)
        stats["groups"] = {g: describe(per_group[g])
                           for g in sort_levels(list(per_group))}
    if chart_type in ("scatter", "line") and xs_drawn and len(xs_raw) == len(ys_raw):
        r = pearson([x for x in xs_raw if x is not None], ys_raw) \
            if all(x is not None for x in xs_raw) else None
        if r is not None:
            stats["pearson_r"] = r
            stats["pearson_n"] = len(ys_raw)
    out["stats"] = stats

    # ---- histogram --------------------------------------------------------
    if chart_type == "histogram":
        bins = s.get("bins") or {}
        edges = bins.get("edges") if isinstance(bins, dict) else None
        if not isinstance(edges, list) or len(edges) < 2 or \
                any(parse_number(e) is None for e in edges):
            rep.err(f"{where}.bins.edges required for histogram "
                    f"(declared edges are recomputed; --make-spec generates them)")
            return out
        edges = [float(e) for e in edges]
        if any(edges[i + 1] <= edges[i] for i in range(len(edges) - 1)):
            rep.err(f"{where}.bins.edges must be strictly increasing")
            return out
        counts = [0] * (len(edges) - 1)
        outside = 0
        for v in xs_for_bins:
            if v < edges[0] or v > edges[-1]:
                outside += 1
                continue
            for j in range(len(edges) - 1):
                if edges[j] <= v < edges[j + 1] or \
                        (j == len(edges) - 2 and v == edges[-1]):
                    counts[j] += 1
                    break
        if outside:
            rep.err(f"{where}: {outside} value(s) fall outside histogram "
                    f"bin edges [{edges[0]}, {edges[-1]}] (would be dropped)")
        declared_counts = s.get("bin_counts")
        if declared_counts is None:
            rep.err(f"{where}.bin_counts required (recomputed from edges)")
        elif list(declared_counts) != counts:
            rep.err(f"{where}.bin_counts {declared_counts} != recomputed {counts}")
        else:
            rep.ok()
        out["drawn_x"] = edges
        out["drawn_y"] = [float(c) for c in counts]
        out["stats"]["bin_edges"] = edges
        out["stats"]["bin_counts"] = counts
        return out

    # ---- grouped aggregation (bar/box) ------------------------------------
    if group_by and agg not in (None, "none"):
        groups = {}
        for g, y in zip(group_raw, ys_drawn_all):
            groups.setdefault(g, []).append(y)
        limit = s.get("category_limit") or {}
        max_cats = limit.get("max") if isinstance(limit, dict) else None
        other_label = (limit.get("other_label") or "Other") if isinstance(limit, dict) else "Other"
        if len(groups) > 12 and not max_cats:
            rep.warn(f"{where}: {len(groups)} categories > 12; declare "
                     f"category_limit (top-N + '{other_label}') or use a "
                     f"horizontal sorted bar")
        if max_cats and len(groups) > max_cats:
            # deterministic ranking: aggregate desc, level order as tie-break
            ranked = sorted(groups, key=lambda g: (
                -_aggregate(agg, groups[g]), level_sort_key(g)))
            keep, rest = ranked[:max_cats - 1], ranked[max_cats - 1:]
            pooled = [y for g in rest for y in groups[g]]
            groups = {g: groups[g] for g in keep}
            groups[other_label] = pooled
            stats["category_limit_applied"] = {"kept": keep, "pooled_into_other": rest}
        else:
            groups = {g: groups[g] for g in sort_levels(list(groups))}
        expect_vals = {g: _aggregate(agg, vs) for g, vs in groups.items()}
        declared_groups = s.get("group_values")
        if isinstance(declared_groups, dict):
            declared_groups = {canon_level(k): v
                               for k, v in declared_groups.items()}
        if not isinstance(declared_groups, dict) or not declared_groups:
            rep.err(f"{where}.group_values required with aggregation={agg} "
                    f"(declared aggregates are recomputed and compared)")
        else:
            bad = [g for g, v in expect_vals.items()
                   if parse_number(declared_groups.get(g)) is None
                   or not close(parse_number(declared_groups.get(g)), v)]
            extra = set(declared_groups) - set(expect_vals)
            if bad or extra:
                rep.err(f"{where}.group_values mismatch recomputed {agg} for "
                        f"groups {bad}; unknown groups {sorted(extra)}")
            else:
                rep.ok()
        if s.get("group_sd") is not None:
            declared_sd = {canon_level(k): v for k, v in s["group_sd"].items()}
            bad = [g for g, vs in groups.items()
                   if parse_number(declared_sd.get(g)) is None
                   or not close(parse_number(declared_sd.get(g)), sd(vs))]
            if bad:
                rep.err(f"{where}.group_sd mismatch recomputed sample SD for {bad}")
            else:
                rep.ok()
        if s.get("group_n") is not None:
            declared_n = {canon_level(k): v for k, v in s["group_n"].items()}
            bad = [g for g, vs in groups.items()
                   if declared_n.get(g) != len(vs)]
            if bad:
                rep.err(f"{where}.group_n mismatch recomputed counts for {bad}")
            else:
                rep.ok()
        drawn = list(expect_vals.values())
        if s.get("group_sd") is not None:
            drawn += [expect_vals[g] + sd(vs) for g, vs in groups.items()]
            drawn += [expect_vals[g] - sd(vs) for g, vs in groups.items()
                      if chart_type != "bar"]  # bar error below 0 is axis, not clip
        out["drawn_y"] = drawn
        out["x_categorical"] = True
        return out

    # ---- raw points / box by category --------------------------------------
    if chart_type == "box":
        # box of y per x-category (or per group_by); axis must cover raw y
        out["drawn_y"] = ys_drawn_all
        out["x_categorical"] = True
        per_cat = {}
        src = group_raw if group_by else cats_raw
        for g, y in zip(src, ys_raw):
            per_cat.setdefault(g, []).append(y)
        stats["groups"] = {g: describe(per_cat[g])
                           for g in sort_levels(list(per_cat))}
        small = [g for g, vs in per_cat.items() if len(vs) < 3]
        if small:
            rep.warn(f"{where}: box groups with n<3 {small}; show raw points "
                     f"and state small n in caption")
        if len(per_cat) > 12:
            rep.warn(f"{where}: {len(per_cat)} box categories > 12; consider "
                     f"aggregated horizontal bar with category_limit")
        return out
    if chart_type == "bar":
        out["drawn_y"] = ys_drawn_all
        out["x_categorical"] = not all(x is not None for x in xs_raw)
        out["drawn_x"] = xs_drawn
        return out
    # line / scatter
    out["drawn_y"] = ys_drawn_all
    if x_is_datetime:
        out["x_datetime"] = [d for d in dts_raw if d is not None]
    else:
        out["drawn_x"] = xs_drawn
    return out


def audit_panel(rep, header, data, panel, where, policy):
    if not isinstance(panel, dict):
        rep.err(f"{where} is not an object")
        return
    chart_type = panel.get("chart_type")
    if chart_type not in CHART_TYPES:
        rep.err(f"{where}.chart_type must be one of {sorted(CHART_TYPES)}, "
                f"got {chart_type!r}")
    else:
        rep.ok()
    for field in ("title", "x_label", "y_label"):
        if not str(panel.get(field, "")).strip():
            rep.err(f"{where}.{field} missing or empty (title and axis labels required)")
        else:
            rep.ok()
    for field in ("x_unit", "y_unit"):
        if field not in panel or panel[field] is None or str(panel[field]).strip() == "":
            rep.err(f"{where}.{field} missing; declare the unit explicitly "
                    f"(use 'dimensionless' when there is none)")
        else:
            rep.ok()
    if not str(panel.get("chart_choice_reason", "")).strip():
        rep.err(f"{where}.chart_choice_reason is required (which decision "
                f"rule chose this chart, and what was rejected)")
    series_list = panel.get("series")
    if not isinstance(series_list, list) or not series_list:
        rep.err(f"{where}.series missing or empty (at least one series required)")
        return
    seen = set()
    for si, s in enumerate(series_list):
        if isinstance(s, dict):
            key = json.dumps(s, sort_keys=True, ensure_ascii=False)
            if key in seen:
                rep.err(f"{where}.series[{si}] duplicates an earlier series verbatim")
            seen.add(key)
    drawn_x, drawn_y, x_cat, x_dts = [], [], False, []
    panel_stats = {"panel": panel.get("panel_id") or where,
                   "label": panel.get("label"), "chart_type": chart_type,
                   "title": panel.get("title"), "series": []}
    for si, s in enumerate(series_list):
        res = audit_series(rep, header, data, panel, s,
                           f"{where}.series[{si}]", policy)
        drawn_x.extend(res["drawn_x"])
        drawn_y.extend(res["drawn_y"])
        x_cat = x_cat or res["x_categorical"]
        x_dts.extend(res["x_datetime"])
        panel_stats["series"].append(
            {"name": s.get("name") if isinstance(s, dict) else None,
             **res["stats"]})
    rep.panel_stats.append(panel_stats)

    horizontal = panel.get("orientation") == "horizontal" and chart_type == "bar"
    if chart_type == "heatmap":
        check_axis(rep, panel, "x_axis", [], chart_type, where, categorical=True)
        check_axis(rep, panel, "y_axis", [], chart_type, where, categorical=True)
        cb = panel.get("colorbar")
        if not isinstance(cb, dict) or parse_number(cb.get("min")) is None \
                or parse_number(cb.get("max")) is None \
                or not str(cb.get("label", "")).strip():
            rep.err(f"{where}.colorbar must declare min/max/label (heatmap "
                    f"values are checked against it)")
        elif drawn_y and (cb["min"] > min(drawn_y) or cb["max"] < max(drawn_y)):
            rep.err(f"{where}.colorbar range [{cb['min']}, {cb['max']}] does "
                    f"not cover matrix values [{min(drawn_y)}, {max(drawn_y)}]")
        else:
            rep.ok()
    elif horizontal:
        check_axis(rep, panel, "x_axis", drawn_y, chart_type, where)
        check_axis(rep, panel, "y_axis", [], chart_type, where, categorical=True)
    else:
        check_axis(rep, panel, "x_axis", drawn_x, chart_type, where,
                   categorical=x_cat, datetime_values=x_dts or None)
        check_axis(rep, panel, "y_axis", drawn_y, chart_type, where)

    eb = panel.get("error_bars")
    if isinstance(eb, dict) and eb.get("present"):
        if eb.get("type") not in ("sd", "se", "ci95", "range"):
            rep.err(f"{where}.error_bars.type must be sd/se/ci95/range when present")
        ecol = eb.get("column")
        if ecol:
            if ecol not in header:
                rep.err(f"{where}.error_bars.column={ecol!r} not found in data header")
            else:
                bad = [i for i, row in enumerate(data, start=2)
                       if is_missing(row[ecol]) or parse_number(row[ecol]) is None
                       or parse_number(row[ecol]) < 0]
                if bad:
                    rep.err(f"error bar column {ecol!r} has missing/negative/"
                            f"non-numeric values at rows {bad}")
                else:
                    rep.ok()
                    yaxis = panel.get("y_axis") or {}
                    if drawn_y and isinstance(yaxis.get("max"), (int, float)):
                        max_err = max(parse_number(row[ecol]) for row in data
                                      if not is_missing(row[ecol]))
                        if max(drawn_y) + max_err > yaxis["max"]:
                            rep.err(f"{where}: error bars extend beyond "
                                    f"y_axis.max (would be clipped)")
        elif eb.get("type") == "sd" and any(
                isinstance(s, dict) and s.get("group_sd") for s in series_list):
            rep.ok()  # aggregated mean +/- SD, group_sd already recomputed
        else:
            rep.err(f"{where}.error_bars present but no column and no "
                    f"group_sd: error bars must come from real data")


def audit_summary_table(rep, header, data, summary):
    """spec.summary_table numbers are recomputed, never trusted."""
    if summary is None:
        return
    if not isinstance(summary, dict):
        rep.err("spec.summary_table must be an object")
        return
    for entry in summary.get("numeric_columns") or []:
        col = entry.get("column")
        if col not in header:
            rep.err(f"summary_table column {col!r} not in data header")
            continue
        vals = [parse_number(row[col]) for row in data
                if not is_missing(row[col]) and parse_number(row[col]) is not None]
        expect = describe(vals)
        expect["missing"] = sum(1 for row in data if is_missing(row[col]))
        bad = [k for k in ("n", "missing", "mean", "sd", "median", "q1", "q3",
                           "min", "max")
               if parse_number(entry.get(k)) is None
               or not close(parse_number(entry.get(k)), expect[k])]
        if bad:
            rep.err(f"summary_table[{col!r}] mismatch recomputed on {bad}")
        else:
            rep.ok()
    gt = summary.get("group_target") or {}
    if gt:
        gcol, tcol = gt.get("group_column"), gt.get("target_column")
        if gcol not in header or tcol not in header:
            rep.err(f"summary_table.group_target columns {gcol!r}/{tcol!r} not in header")
        else:
            groups = {}
            for row in data:
                v = parse_number(row[tcol])
                if v is None or is_missing(row[gcol]):
                    continue
                groups.setdefault(canon_level(row[gcol]), []).append(v)
            for entry in gt.get("groups") or []:
                g = canon_level(entry.get("group"))
                if g not in groups:
                    rep.err(f"summary_table group {g!r} not in data")
                    continue
                expect = describe(groups[g])
                bad = [k for k in ("n", "mean", "sd", "median", "q1", "q3")
                       if parse_number(entry.get(k)) is None
                       or not close(parse_number(entry.get(k)), expect[k])]
                if bad:
                    rep.err(f"summary_table group {g!r} mismatch recomputed on {bad}")
                else:
                    rep.ok()


def audit(data_path, spec_path, table=None, command=None):
    rep = Report()
    try:
        with open(spec_path, encoding="utf-8") as f:
            spec = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        rep.err(f"cannot read spec file: {e}")
        return rep
    if not isinstance(spec, dict) or not spec:
        rep.err("spec is empty or not a JSON object")
        return rep
    header, data = load_data(
        data_path, rep, table if table is not None else spec.get("source_table"))
    if header is None:
        return rep
    # provenance metadata for the audit report
    try:
        rep.meta.update({
            "input_file": str(data_path), "input_sha256": sha256_file(data_path),
            "input_bytes": os.path.getsize(data_path),
            "spec_file": str(spec_path), "spec_sha256": sha256_file(spec_path),
            "rows": len(data), "columns": header,
            "command": command or " ".join(sys.argv),
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        })
    except OSError:
        pass
    dup = count_duplicate_rows(header, data)
    rep.quality = {
        "rows": len(data), "duplicate_rows": dup,
        "duplicate_rows_definition": DUPLICATE_ROWS_DEFINITION,
        "missing_by_column": {h: sum(1 for r in data if is_missing(r[h]))
                              for h in header},
    }
    policy = spec.get("missing_value_policy")
    if policy is None:
        rep.err("spec.missing_value_policy is required (declare it, even if 'error')")
    elif policy not in MISSING_POLICIES:
        rep.err(f"spec.missing_value_policy must be one of {sorted(MISSING_POLICIES)}")
    else:
        rep.ok()
    panels = spec.get("panels")
    if panels is not None:
        if not isinstance(panels, list) or not panels:
            rep.err("spec.panels must be a non-empty list when present")
            return rep
        if len(panels) == 1:
            rep.warn("spec.panels has a single panel; a complete delivery "
                     "normally needs distribution/relationship/group/quality "
                     "panels (see SKILL.md minimum complete delivery)")
        for pi, panel in enumerate(panels):
            audit_panel(rep, header, data, panel, f"panels[{pi}]", policy)
    else:
        audit_panel(rep, header, data, spec, "spec", policy)
    audit_summary_table(rep, header, data, spec.get("summary_table"))
    return rep


def audit_report_dict(rep):
    return {"ok": not rep.errors, "checks_passed": rep.checks,
            "errors": rep.errors, "warnings": rep.warnings,
            "meta": rep.meta, "quality": rep.quality,
            "panel_stats": rep.panel_stats}


# ---------------------------------------------------------------- make-spec
def _padded_range(lo, hi, frac=0.05):
    span = hi - lo
    pad = frac * span if span > 0 else max(0.5, abs(lo) * 0.05)
    return lo - pad, hi + pad


def _unit_of(col):
    return header_unit(col) or "dimensionless"


def _checksum(vals):
    return {"n": len(vals), "sum": sum(vals), "min": min(vals), "max": max(vals)}


def _fd_edges(vals):
    """Freedman-Diaconis bin edges, clamped to 5..30 bins."""
    sv = sorted(vals)
    iqr = quantile(sv, 0.75) - quantile(sv, 0.25)
    n = len(vals)
    if iqr > 0 and n > 1:
        width = 2 * iqr / (n ** (1 / 3))
        nbins = int(math.ceil((sv[-1] - sv[0]) / width)) if width > 0 else 10
    else:
        nbins = int(math.ceil(math.sqrt(n))) if n > 1 else 1
    nbins = max(5, min(30, nbins)) if sv[-1] > sv[0] else 1
    if sv[-1] == sv[0]:
        return [sv[0] - 0.5, sv[0] + 0.5]
    step = (sv[-1] - sv[0]) / nbins
    return [sv[0] + i * step for i in range(nbins)] + [sv[-1]]


def _bin_counts(vals, edges):
    counts = [0] * (len(edges) - 1)
    for v in vals:
        for j in range(len(edges) - 1):
            if edges[j] <= v < edges[j + 1] or \
                    (j == len(edges) - 2 and v == edges[-1]):
                counts[j] += 1
                break
    return counts


def make_spec(data_path, table=None, target=None, group=None, title=None):
    """Deterministic complete-delivery spec: distribution / key relationship
    / group comparison / quality-missing panels (+ correlation heatmap when
    >=4 numeric columns), summary table, caption draft. Returns
    (spec, summary_md, caption_md) or (None, errors, None)."""
    rep = Report()
    header, data = load_data(data_path, rep, table)
    if header is None:
        return None, rep.errors, None
    info = classify_columns(header, data)
    nums = [h for h in header if info[h]["kind"] == "numeric"]
    if not nums:
        return None, ["no numeric column: no chart can be made (no_chart path)"], None
    # <=12-level group preferred; fall back to a >12-level categorical so
    # the grouping is pooled top-11+Other, never silently dropped.
    explicit_group = group or None
    explicit_target = target or None
    group = group or suggest_group(header, info) \
        or suggest_group(header, info, max_levels=None)
    if group is not None and group not in header:
        return None, [f"group column {group!r} not in header {header}"], None
    target = target or suggest_target(header, data, info, group)
    if target not in nums:
        return None, [f"target column {target!r} is not numeric"], None
    dt_cols = [h for h in header if info[h]["kind"] == "datetime"]
    pairs = numeric_pairs(header, data, nums)
    # predictors ranked by |r| with target
    pred_rank = []
    for p in pairs:
        if p["x"] == target:
            pred_rank.append((abs(p["r"]), p["y"], p["r"], p["n"]))
        elif p["y"] == target:
            pred_rank.append((abs(p["r"]), p["x"], p["r"], p["n"]))
    pred_rank.sort(reverse=True)

    def col_values(col, other=None):
        xs, ys = [], []
        for row in data:
            v = parse_number(row[col])
            if v is None:
                continue
            if other is not None:
                o = parse_number(row[other])
                if o is None:
                    continue
                xs.append(o)
            ys.append(v)
        return xs, ys

    def group_values(col):
        groups = {}
        for row in data:
            v = parse_number(row[col])
            if v is None or is_missing(row[group]):
                continue
            groups.setdefault(canon_level(row[group]), []).append(v)
        # ordinal/numeric levels in numeric order (age 1,3,7,14,...),
        # text levels in order of first appearance
        return {g: groups[g] for g in sort_levels(list(groups))}

    group_levels = list(group_values(target)) if group else []
    group_fallback_note = None
    if group and not group_levels:
        # Group column unusable with this target (group missing on every
        # row where the target is present, or vice versa). An explicitly
        # requested group is a recoverable error naming the fix; an
        # auto-suggested one falls back to the no-group panel set instead
        # of crashing on min() of an empty grouping.
        if explicit_group:
            return None, [f"group column {group!r} has zero rows where both "
                          f"the group and target {target!r} are present; "
                          f"choose another --group/--target"], None
        group_fallback_note = (
            f"auto-suggested group {group!r} dropped: zero rows where both "
            f"group and target {target!r} are present; no-group panel "
            f"set delivered instead")
        group = None
        if not explicit_target:
            target = suggest_target(header, data, info, None)
            if target not in nums:
                return None, [f"target column {target!r} is not numeric"], None
            pred_rank = []
            for p in pairs:
                if p["x"] == target:
                    pred_rank.append((abs(p["r"]), p["y"], p["r"], p["n"]))
                elif p["y"] == target:
                    pred_rank.append((abs(p["r"]), p["x"], p["r"], p["n"]))
            pred_rank.sort(reverse=True)
    panels = []
    labels = "abcdefgh"

    def add_panel(panel):
        panel["panel_id"] = f"panel_{labels[len(panels)]}"
        panel["label"] = labels[len(panels)]
        panels.append(panel)
        return panel

    # (a) distribution of target
    _, tvals = col_values(target)
    edges = _fd_edges(tvals)
    counts = _bin_counts(tvals, edges)
    add_panel({
        "chart_type": "histogram",
        "title": f"Distribution of {base_label(target)}",
        "x_label": base_label(target), "x_unit": _unit_of(target),
        "y_label": "Count", "y_unit": "dimensionless",
        "x_axis": {"min": edges[0], "max": edges[-1], "scale": "linear"},
        "y_axis": {"min": 0, "max": max(counts) * 1.15 + 0.5, "scale": "linear"},
        "chart_choice_reason": "single numeric target: histogram shows "
                               "distribution/skew; bar of means rejected "
                               "(hides spread); bin rule Freedman-Diaconis",
        "series": [{"name": base_label(target), "x_column": target,
                    "checksum": _checksum(tvals),
                    "x_checksum": _checksum(tvals),
                    "bins": {"edges": edges, "rule": "freedman-diaconis"},
                    "bin_counts": counts}],
    })

    # (b) key relationship: datetime line, else top-|r| scatter
    if dt_cols:
        dcol = dt_cols[0]
        pts = [(parse_datetime(row[dcol]), parse_number(row[target]))
               for row in data
               if parse_datetime(row[dcol]) and parse_number(row[target]) is not None]
        pts.sort()
        lo, hi = _padded_range(min(p[1] for p in pts), max(p[1] for p in pts))
        add_panel({
            "chart_type": "line",
            "title": f"{base_label(target)} over time",
            "x_label": base_label(dcol), "x_unit": "dimensionless",
            "y_label": base_label(target), "y_unit": _unit_of(target),
            "x_axis": {"min": pts[0][0].isoformat(), "max": pts[-1][0].isoformat(),
                       "scale": "datetime"},
            "y_axis": {"min": lo, "max": hi, "scale": "linear"},
            "chart_choice_reason": "datetime x with numeric y: line + markers; "
                                   "grouped bars rejected (time is ordered)",
            "series": [{"name": base_label(target), "x_column": dcol,
                        "y_column": target,
                        "checksum": _checksum([p[1] for p in pts]),
                        "x_checksum": {"n": len(pts),
                                       "min": pts[0][0].isoformat(),
                                       "max": pts[-1][0].isoformat()}}],
        })
    if pred_rank:
        _, pred, r, rn = pred_rank[0]
        xs, ys = col_values(target, other=pred)
        if group and len(group_levels) <= 12:
            # Series is colored by group, so audit/plot drop rows whose
            # group is missing; checksums and axis ranges must describe
            # exactly those drawn rows, not every x/y-complete row.
            pts = [(parse_number(row[pred]), parse_number(row[target]))
                   for row in data
                   if parse_number(row[pred]) is not None
                   and parse_number(row[target]) is not None
                   and not is_missing(row[group])]
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
        xlo, xhi = _padded_range(min(xs), max(xs))
        ylo, yhi = _padded_range(min(ys), max(ys))
        series = {"name": f"{base_label(target)} vs {base_label(pred)}",
                  "x_column": pred, "y_column": target,
                  "checksum": _checksum(ys), "x_checksum": _checksum(xs)}
        reason = (f"strongest linear association with target "
                  f"(|r| ranking): scatter; line rejected (x not ordered "
                  f"measurements of one series)")
        if group and len(group_levels) <= 12:
            series["group_by"] = group
            series["aggregation"] = "none"
            series["categories"] = group_levels
            reason += f"; color+marker per {group} level"
        elif group:
            reason += (f"; {len(group_levels)} {group} levels not colored "
                       f"here (>12); pooled top-11+Other in group panel")
        add_panel({
            "chart_type": "scatter",
            "title": f"{base_label(target)} vs {base_label(pred)}",
            "x_label": base_label(pred), "x_unit": _unit_of(pred),
            "y_label": base_label(target), "y_unit": _unit_of(target),
            "x_axis": {"min": xlo, "max": xhi, "scale": "linear"},
            "y_axis": {"min": ylo, "max": yhi, "scale": "linear"},
            "chart_choice_reason": reason,
            "series": [series],
        })

    # (c) group comparison: box (replicates) or aggregated bar; ordinal
    # fallback (e.g. Concrete age levels) when no categorical group exists.
    if group:
        groups = group_values(target)
        min_n = min(len(vs) for vs in groups.values())
        # Drawn/audited rows are those with group present; a target value
        # on a group-missing row must not enter the box checksum or axis.
        gvals = [v for vs in groups.values() for v in vs]
        ylo, yhi = _padded_range(min(gvals), max(gvals))
        if len(groups) <= 12 and min_n >= 3:
            add_panel({
                "chart_type": "box",
                "title": f"{base_label(target)} by {base_label(group)}",
                "x_label": base_label(group), "x_unit": "dimensionless",
                "y_label": base_label(target), "y_unit": _unit_of(target),
                "x_axis": {"scale": "categorical"},
                "y_axis": {"min": ylo, "max": yhi, "scale": "linear"},
                "chart_choice_reason": "categorical group with replicates: "
                                       "box + jittered raw points; mean-only "
                                       "bar rejected (hides distribution)",
                "series": [{"name": base_label(target), "x_column": group,
                            "y_column": target, "group_by": group,
                            "aggregation": "none",
                            "checksum": _checksum(gvals),
                            "categories": list(groups)}],
            })
        else:
            drawn_groups = groups
            pooled_groups = []
            if len(groups) > 12:
                # top-11 by mean + pooled "Other" (same deterministic
                # ranking the audit recomputes); grouping never dropped
                ranked = sorted(groups, key=lambda g: (
                    -mean(groups[g]), level_sort_key(g)))
                keep, pooled_groups = ranked[:11], ranked[11:]
                drawn_groups = {g: groups[g] for g in keep}
                drawn_groups["Other"] = [v for g in pooled_groups
                                         for v in groups[g]]
            gv = {g: mean(vs) for g, vs in drawn_groups.items()}
            gsd = {g: sd(vs) for g, vs in drawn_groups.items()}
            gn = {g: len(vs) for g, vs in drawn_groups.items()}
            top = max(gv[g] + gsd[g] for g in gv)
            series = {"name": base_label(target), "x_column": group,
                      "y_column": target, "group_by": group,
                      "aggregation": "mean", "group_values": gv,
                      "group_sd": gsd, "group_n": gn,
                      "categories": list(groups)}
            if pooled_groups:
                series["pooled_groups"] = pooled_groups
            panel = {
                "chart_type": "bar",
                "title": f"Mean {base_label(target)} by {base_label(group)}",
                "x_label": base_label(group), "x_unit": "dimensionless",
                "y_label": base_label(target), "y_unit": _unit_of(target),
                "x_axis": {"scale": "categorical"},
                "y_axis": {"min": 0, "max": top * 1.15 + 0.5, "scale": "linear"},
                "error_bars": {"present": True, "type": "sd"},
                "chart_choice_reason": "group comparison with small n or many "
                                       "levels: aggregated mean bar +/- SD "
                                       "with n labels; box rejected "
                                       "(too few points per group or >12 levels)",
                "series": [series],
            }
            if len(groups) > 12:
                panel["orientation"] = "horizontal"
                panel["x_axis"] = {"min": 0, "max": top * 1.15 + 0.5,
                                   "scale": "linear"}
                panel["y_axis"] = {"scale": "categorical"}
                panel["x_label"], panel["y_label"] = panel["y_label"], panel["x_label"]
                panel["x_unit"], panel["y_unit"] = panel["y_unit"], panel["x_unit"]
                series["category_limit"] = {"max": 12, "other_label": "Other"}
            add_panel(panel)
    else:
        ordinal = [h for h in nums if h != target
                   and info[h].get("integer_levels")
                   and 3 <= len(info[h]["integer_levels"]) <= 30]
        if ordinal:
            ocol = ordinal[0]
            groups = {}
            for row in data:
                v = parse_number(row[target])
                if v is None or is_missing(row[ocol]):
                    continue
                groups.setdefault(canon_level(row[ocol]), []).append(v)
            # ordinal levels in numeric order: age 1,3,7,14,28,56,90,180,365
            groups = {g: groups[g] for g in sort_levels(list(groups))}
            gv = {g: mean(vs) for g, vs in groups.items()}
            gsd = {g: sd(vs) for g, vs in groups.items()}
            gn = {g: len(vs) for g, vs in groups.items()}
            top = max(gv[g] + gsd[g] for g in gv)
            add_panel({
                "chart_type": "bar",
                "title": f"Mean {base_label(target)} by {base_label(ocol)} level",
                "x_label": base_label(ocol), "x_unit": _unit_of(ocol),
                "y_label": base_label(target), "y_unit": _unit_of(target),
                "x_axis": {"scale": "categorical"},
                "y_axis": {"min": 0, "max": top * 1.15 + 0.5, "scale": "linear"},
                "error_bars": {"present": True, "type": "sd"},
                "chart_choice_reason": "no categorical column; discrete "
                                       "ordinal levels treated as categories "
                                       "(not a continuous line): mean +/- SD "
                                       "bar per level with n labels",
                "series": [{"name": base_label(target), "x_column": ocol,
                            "y_column": target, "group_by": ocol,
                            "aggregation": "mean", "group_values": gv,
                            "group_sd": gsd, "group_n": gn,
                            "categories": list(groups)}],
            })
        elif len(pred_rank) > 1:
            _, pred2, _, _ = pred_rank[1]
            xs, ys = col_values(target, other=pred2)
            xlo, xhi = _padded_range(min(xs), max(xs))
            ylo, yhi = _padded_range(min(ys), max(ys))
            add_panel({
                "chart_type": "scatter",
                "title": f"{base_label(target)} vs {base_label(pred2)}",
                "x_label": base_label(pred2), "x_unit": _unit_of(pred2),
                "y_label": base_label(target), "y_unit": _unit_of(target),
                "x_axis": {"min": xlo, "max": xhi, "scale": "linear"},
                "y_axis": {"min": ylo, "max": yhi, "scale": "linear"},
                "chart_choice_reason": "no categorical/ordinal grouping "
                                       "column: second-ranked relationship "
                                       "scatter instead of inventing groups",
                "series": [{"name": base_label(target), "x_column": pred2,
                            "y_column": target, "checksum": _checksum(ys),
                            "x_checksum": _checksum(xs)}],
            })

    # (d) quality / missing panel
    missing = {h: info[h]["missing"] for h in header}
    add_panel({
        "chart_type": "bar",
        "title": "Missing values per column",
        "x_label": "Column", "x_unit": "dimensionless",
        "y_label": "Missing count", "y_unit": "dimensionless",
        "x_axis": {"scale": "categorical"},
        "y_axis": {"min": 0, "max": max(max(missing.values()), 1) * 1.15 + 0.5,
                   "scale": "linear"},
        "chart_choice_reason": "data-quality panel: missing counts per column "
                               "recomputed from source; zero bars are shown, "
                               "not hidden",
        "series": [{"name": "missing count", "aggregation": "missing_count",
                    "columns": header, "group_values": missing,
                    "categories": header}],
    })

    # (e) correlation heatmap when enough numeric columns
    if len(nums) >= 4:
        matrix = {}
        ok_heat = True
        for a in nums:
            matrix[a] = {}
            for b in nums:
                xs, ys = [], []
                for row in data:
                    x, y = parse_number(row[a]), parse_number(row[b])
                    if x is not None and y is not None:
                        xs.append(x)
                        ys.append(y)
                r = 1.0 if a == b else pearson(xs, ys)
                if r is None:
                    ok_heat = False
                    break
                matrix[a][b] = r
            if not ok_heat:
                break
        if ok_heat:
            add_panel({
                "chart_type": "heatmap",
                "title": "Pearson correlation between numeric columns",
                "x_label": "Column", "x_unit": "dimensionless",
                "y_label": "Column", "y_unit": "dimensionless",
                "x_axis": {"scale": "categorical"},
                "y_axis": {"scale": "categorical"},
                "colorbar": {"min": -1, "max": 1, "label": "Pearson r",
                             "unit": "dimensionless"},
                "chart_choice_reason": ">=4 numeric columns on different "
                                       "scales: correlation heatmap (unitless "
                                       "r) instead of shared-axis overlay or "
                                       "dual axis",
                "series": [{"name": "correlation", "aggregation": "correlation",
                            "columns": nums, "matrix": matrix}],
            })

    dup = count_duplicate_rows(header, data)
    any_missing = any(missing.values())
    spec = {
        "title": title or f"{base_label(target)}: distribution, relationships, "
                          f"group comparison and data quality",
        "missing_value_policy": "drop" if any_missing else "error",
        "target_column": target,
        "group_column": group,
        "panels": panels,
        "summary_table": {
            "numeric_columns": [
                {"column": h, **{k: info[h][k] for k in
                                 ("n", "missing", "mean", "sd", "median",
                                  "q1", "q3", "min", "max")}}
                for h in nums],
        },
        "notes": [
            f"target={target!r} group={group!r} chosen by documented "
            f"variable-selection rules (override with --target/--group)",
            f"rows={len(data)} duplicate_rows={dup} "
            f"({DUPLICATE_ROWS_DEFINITION}) "
            f"missing_total={sum(missing.values())}",
            "checksums describe raw source values; generated by "
            "chart_audit.py --make-spec, no hand transcription",
        ] + ([group_fallback_note] if group_fallback_note else []),
    }
    if rep.meta.get("source_table"):
        spec["source_table"] = rep.meta["source_table"]
    if group:
        groups = group_values(target)
        spec["summary_table"]["group_target"] = {
            "group_column": group, "target_column": target,
            "groups": [{"group": g, **{k: describe(vs)[k] for k in
                                       ("n", "mean", "sd", "median", "q1", "q3")}}
                       for g, vs in groups.items()],
        }
    summary_md = render_summary_md(spec, info, header, len(data), dup, missing)
    caption_md = render_caption_md(spec, data, info, target, group, dup, missing)
    return spec, summary_md, caption_md


def _fmt(v):
    if v is None:
        return "not_reported"
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def render_summary_md(spec, info, header, n_rows, dup, missing):
    lines = [f"# Summary statistics (n = {n_rows} rows, "
             f"duplicate rows = {dup} [{DUPLICATE_ROWS_DEFINITION}])", "",
             "Generated by `chart_audit.py --make-spec`; every number is "
             "recomputed by the audit from source data.", "",
             "| column | n | missing | mean | SD | median | Q1 | Q3 | min | max |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for e in spec["summary_table"]["numeric_columns"]:
        lines.append("| " + " | ".join(
            [e["column"]] + [_fmt(e[k]) for k in
                             ("n", "missing", "mean", "sd", "median",
                              "q1", "q3", "min", "max")]) + " |")
    gt = spec["summary_table"].get("group_target")
    if gt:
        lines += ["", f"## {gt['target_column']} by {gt['group_column']}", "",
                  "| group | n | mean | SD | median | Q1 | Q3 |",
                  "|---|---|---|---|---|---|---|"]
        for g in gt["groups"]:
            lines.append("| " + " | ".join(
                [str(g["group"])] + [_fmt(g[k]) for k in
                                     ("n", "mean", "sd", "median", "q1", "q3")]) + " |")
    cats = [h for h in header if info[h]["kind"] == "categorical"]
    if cats:
        lines += ["", "## Categorical columns", ""]
        for h in cats:
            levels = ", ".join(f"{k}: {v}" for k, v in info[h]["levels"].items())
            lines.append(f"- {h} (missing {info[h]['missing']}): {levels}")
    lines.append("")
    return "\n".join(lines)


def render_caption_md(spec, data, info, target, group, dup, missing):
    """Caption draft with the mandatory statistics line per panel. No
    significance claim is made: no test was run."""
    tinfo = info[target]
    lines = [f"Figure 1. {spec['title']}.", ""]
    for panel in spec["panels"]:
        s = panel["series"][0]
        head = f"({panel['label']}) {panel['title']}."
        ct = panel["chart_type"]
        if ct == "histogram":
            stat = (f"n = {tinfo['n']}, mean = {_fmt(tinfo['mean'])}, "
                    f"SD = {_fmt(tinfo['sd'])}, median = {_fmt(tinfo['median'])}, "
                    f"IQR = [{_fmt(tinfo['q1'])}, {_fmt(tinfo['q3'])}]; "
                    f"bins: Freedman-Diaconis, {len(s['bin_counts'])} bins.")
        elif ct == "scatter":
            xs, ys = [], []
            for row in data:
                x, y = parse_number(row[s["x_column"]]), parse_number(row[s["y_column"]])
                # match the drawn points: group-colored series drops
                # group-missing rows, so caption r/n must too
                if s.get("group_by") and is_missing(row[s["group_by"]]):
                    continue
                if x is not None and y is not None:
                    xs.append(x)
                    ys.append(y)
            r = pearson(xs, ys)
            stat = (f"Pearson r = {_fmt(r)} (n = {len(xs)}); points are raw "
                    f"observations" +
                    (f", color/marker per {s['group_by']} level."
                     if s.get("group_by") else "."))
        elif ct == "box":
            parts = []
            box_groups = spec["summary_table"]["group_target"]["groups"]
            order = sort_levels([str(g["group"]) for g in box_groups])
            box_groups = sorted(box_groups,
                                  key=lambda g: order.index(str(g["group"])))
            for g in box_groups:
                parts.append(f"{g['group']}: n = {g['n']}, median = "
                             f"{_fmt(g['median'])}, IQR = [{_fmt(g['q1'])}, "
                             f"{_fmt(g['q3'])}], mean = {_fmt(g['mean'])} "
                             f"+/- SD {_fmt(g['sd'])}")
            stat = "; ".join(parts) + ". Boxes: median/IQR, points: raw observations (jittered)."
        elif ct == "bar" and s.get("aggregation") == "mean":
            # same order as the figure: numeric levels ascending, or
            # ranked top-11 + Other when pooled
            keys = list(s["group_values"]) if s.get("pooled_groups") \
                else sort_levels(list(s["group_values"]))
            parts = [f"{g}: n = {s['group_n'][g]}, mean = {_fmt(s['group_values'][g])} "
                     f"+/- SD {_fmt(s['group_sd'][g])}" for g in keys]
            stat = "; ".join(parts) + ". Error bars: +/- 1 SD."
            if s.get("pooled_groups"):
                stat += (f" 'Other' pools the {len(s['pooled_groups'])} "
                         f"remaining categories "
                         f"({', '.join(s['pooled_groups'])}); top 11 by mean "
                         f"shown individually.")
        elif ct == "bar" and s.get("aggregation") == "missing_count":
            stat = (f"missing values total = {sum(missing.values())} across "
                    f"{len(missing)} columns; duplicate rows = {dup} "
                    f"({DUPLICATE_ROWS_DEFINITION}); "
                    f"rows = {len(data)}.")
        elif ct == "heatmap":
            stat = ("cell values are Pearson r recomputed pairwise from "
                    "source data; no significance test was performed.")
        elif ct == "line":
            stat = f"n = {s['checksum']['n']} time points; markers are raw observations."
        else:
            stat = f"n = {len(data)}."
        lines.append(f"{head} {stat}")
    lines += ["",
              f"Missing-value policy: {spec['missing_value_policy']} "
              f"(missing total = {sum(missing.values())}, duplicate rows = {dup} "
              f"[{DUPLICATE_ROWS_DEFINITION}], "
              f"duplicates retained, not removed). "
              f"No significance test was performed; no p-values are claimed. "
              f"Units are as declared in the source headers "
              f"('dimensionless' where none is declared)."]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- deliver
# One-command safe baseline. This is step 1 of 2 (see SKILL.md): it removes
# the mechanical failure modes (missed cp, hand-written result.json dropped
# contract fields, crash with no output) so the agent's remaining effort
# goes to the mandatory step-2 refinement check against the task/data
# dictionary. It deliberately adds NO chart features beyond make-spec.
REFINEMENT_PENDING = (
    "REFINEMENT CHECK PENDING (step 2 mandatory): verify target/group/"
    "predictor, titles and units against task.md + data dictionary, visually "
    "inspect figure.png, check caption statistics and audit warnings; then "
    "replace this line with what was checked/changed (re-run --deliver with "
    "--target/--group/--title/--refinement-note if anything mismatched). "
    "Do not deliver with this line still present.")
REQUIRED_OUTPUT_FILES = ["figure.png", "figure.pdf", "plot.py",
                         "chart_audit.py", "chart_spec.json", "caption.md",
                         "audit_report.json", "summary_table.md",
                         "result.json"]


def _read_case(case_path):
    """Tolerant case.json read: strict JSON first; on failure salvage
    case_id + output_contract field names so result.json stays complete."""
    if not case_path:
        return {}
    try:
        with open(case_path, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        return {"_parse_warning": f"case file unreadable: {e}"}
    try:
        case = json.loads(text)
        if isinstance(case, dict):
            return case
        return {"_parse_warning": "case.json is not a JSON object"}
    except json.JSONDecodeError as e:
        case = {"_parse_warning": f"case.json unparseable ({e}); "
                                  "case_id/fields salvaged by pattern"}
        m = re.search(r'"case_id"\s*:\s*"([^"]+)"', text)
        if m:
            case["case_id"] = m.group(1)
        fields = re.findall(r'"name"\s*:\s*"([^"]+)"', text)
        if not fields:
            seg = re.search(r'"output_contract"\s*:\s*(\{.*?\}|\[.*?\])',
                            text, re.S)
            if seg:
                fields = re.findall(r'"([A-Za-z_][A-Za-z0-9_]*)"\s*[:,]',
                                    seg.group(1))
        if fields:
            case["output_contract"] = {"fields": list(dict.fromkeys(fields))}
        return case


def _contract_fields(case):
    if not case or not isinstance(case, dict):
        return []
    contract = case.get("output_contract") or case.get("contract") or {}
    fields = []
    if isinstance(contract, dict):
        raw = contract.get("fields") or contract.get("required_fields") \
            or contract.get("required") or contract.get("outputs")
        if isinstance(raw, list):
            fields = raw
        elif isinstance(raw, dict):
            fields = list(raw.keys())
        else:
            fields = [k for k in contract
                      if k not in ("description", "notes", "type")]
    elif isinstance(contract, list):
        fields = contract
    out = []
    for x in fields:
        name = (x.get("name") or x.get("field") or x.get("key")) \
            if isinstance(x, dict) else x
        if name and str(name) not in out:
            out.append(str(name))
    return out


def _contract_value(field, known, summary_text):
    """Substantive value for an output_contract field: known facts first,
    keyword-matched real content next, a self-contained computed summary
    last -- never a bare placeholder or file pointer alone."""
    if field in known:
        return known[field]
    low = field.lower()
    if any(k in low for k in ("figure", "chart", "plot", "image")):
        return known.get("chart_type", summary_text)
    if any(k in low for k in ("caption", "interpret", "finding",
                              "conclusion", "insight", "summary",
                              "description", "result_text", "answer")):
        return summary_text
    if any(k in low for k in ("method", "approach", "rationale",
                              "chart_choice", "selection")):
        return ("Panels and variables chosen by the documented decision "
                "table / variable-selection rules in chart_spec.json "
                "(chart_choice_reason per panel); every number generated "
                "and recomputed by chart_audit.py, no hand transcription. "
                + summary_text)
    if any(k in low for k in ("quality", "missing", "duplicate",
                              "outlier", "anomal")):
        return known.get("data_quality", summary_text)
    if any(k in low for k in ("limit", "caveat", "uncertain", "weakness")):
        return known.get("limits") or known.get("uncertainty", summary_text)
    if any(k in low for k in ("assumption",)):
        return known.get("assumptions", summary_text)
    if any(k in low for k in ("warning",)):
        return known.get("warnings", [])
    if any(k in low for k in ("source", "provenance", "input")):
        return known.get("sources", summary_text)
    if any(k in low for k in ("change", "transform", "clean")):
        return known.get("change_records", summary_text)
    if any(k in low for k in ("file", "artifact", "output", "deliverable")):
        return known.get("files", [])
    if any(k in low for k in ("audit", "verif", "check", "reproduc")):
        return {"audit_ok": known.get("audit_ok"),
                "how": "re-run chart_audit.py --data <data> --spec "
                       "chart_spec.json and plot.py --data <data> --spec "
                       "chart_spec.json --out figure"}
    if any(k in low for k in ("statistic", "descriptive", "summary_stat",
                              "table")):
        return ("summary_table.md (per-column n/missing/mean/SD/median/"
                "Q1/Q3/min/max and target by group); caption.md carries "
                "the per-panel statistics lines. " + summary_text)
    if any(k in low for k in ("variable", "target", "group", "predictor",
                              "column")):
        return {"target_column": known.get("target_column"),
                "group_column": known.get("group_column")}
    if any(k in low for k in ("sample", "n_rows", "row_count", "size")):
        return known.get("rows")
    if any(k in low for k in ("recommend", "next_step", "action")):
        return ("Read caption.md statistics lines with the figure; no "
                "significance test was performed, so group differences "
                "are descriptive until a named test is run.")
    return summary_text


def _write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def _deliver_result(case, known, summary_text):
    result = dict(known)
    for field in _contract_fields(case):
        if field not in result:
            result[field] = _contract_value(field, known, summary_text)
    return result


def deliver(data_path, out_dir, case_path=None, table=None, target=None,
            group=None, title=None, refinement_note=None):
    """Safe-baseline delivery; never raises. Returns (report, exit_code).
    Exit 0 = complete baseline written (step-2 refinement still mandatory);
    exit 1 = partial/no_chart written, report['action_required'] says what
    to fix and re-run (recoverable errors must be fixed, not accepted)."""
    case = _read_case(case_path)
    case_id = case.get("case_id", "unknown")
    limits = []
    if case.get("_parse_warning"):
        limits.append(case["_parse_warning"])
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        return ({"ok": False, "status": "partial",
                 "action_required": f"cannot create output dir {out_dir}: {e}",
                 "limits": [str(e)]}, 1)

    def finish(known, summary_text, action):
        result = _deliver_result(case, known, summary_text)
        try:
            _write_json(os.path.join(out_dir, "result.json"), result)
        except OSError as e:
            limits.append(f"cannot write result.json: {e}")
        report = {"ok": known.get("status") == "ok",
                  "status": known.get("status"), "out_dir": out_dir,
                  "case_id": case_id,
                  "target_column": known.get("target_column"),
                  "group_column": known.get("group_column"),
                  "panels": known.get("panels", []),
                  "audit_ok": known.get("audit_ok"),
                  "warnings": known.get("warnings", []),
                  "limits": result.get("limits", limits),
                  "files": result.get("files", []),
                  "action_required": action}
        return report, 0 if report["ok"] else 1

    def copy_code():
        copied = []
        for name in ("plot.py", "chart_audit.py"):
            src = os.path.join(here, name)
            dst = os.path.join(out_dir, name)
            try:
                if os.path.isfile(src) and \
                        os.path.abspath(src) != os.path.abspath(dst):
                    shutil.copyfile(src, dst)
                if os.path.isfile(dst):
                    copied.append(name)
            except OSError as e:
                limits.append(f"cannot copy {name} into output: {e}")
        return copied

    try:
        spec, summary_md, caption_md = make_spec(
            data_path, table=table, target=target, group=group, title=title)
        if spec is None:
            errors = summary_md if isinstance(summary_md, list) else [str(summary_md)]
            no_chart = any(any(tok in e.lower() for tok in
                               ("no numeric", "no chart", "empty",
                                "no rows", "no usable"))
                           for e in errors)
            status = "no_chart" if no_chart else "partial"
            limits.extend(errors)
            copy_code()
            with open(os.path.join(out_dir, "caption.md"), "w",
                      encoding="utf-8") as f:
                f.write("# No chart produced\n\nInput "
                        f"`{data_path}`"
                        + (f" table `{table}`" if table else "")
                        + " could not be charted:\n\n"
                        + "".join(f"- {e}\n" for e in errors)
                        + "\nn = not_reported; no values were invented and "
                          "no significance test was performed.\n")
            _write_json(os.path.join(out_dir, "audit_report.json"),
                        {"ok": False, "errors": errors, "warnings": []})
            summary_text = (f"No chart produced for case {case_id}: "
                            + "; ".join(errors)
                            + ". See caption.md; no values invented.")
            known = {
                "case_id": case_id, "status": status, "audit_ok": False,
                "chart_type": "none (no_chart)" if no_chart else "none",
                "target_column": target, "group_column": group, "rows": None,
                "files": sorted(set(os.listdir(out_dir)) | {"result.json"}),
                "sources": [f"input: {data_path}"
                            + (f" table: {table}" if table else "")],
                "assumptions": [refinement_note or REFINEMENT_PENDING],
                "warnings": [], "uncertainty": "; ".join(errors),
                "change_records": ["no data values changed; no chart made"],
                "data_quality": errors, "limits": list(limits),
            }
            action = ("RECOVERABLE? If the error names a wrong column/table/"
                      "path, fix it and re-run --deliver; only accept "
                      f"{status} if the input truly has no usable numeric "
                      "data. Then still do the step-2 check on caption.md.")
            return finish(known, summary_text, action)

        spec_path = os.path.join(out_dir, "chart_spec.json")
        _write_json(spec_path, spec)
        with open(os.path.join(out_dir, "summary_table.md"), "w",
                  encoding="utf-8") as f:
            f.write(summary_md)
        with open(os.path.join(out_dir, "caption.md"), "w",
                  encoding="utf-8") as f:
            f.write(caption_md)
        rep = audit(data_path, spec_path, table=table,
                    command="chart_audit.py --deliver (safe baseline)")
        audit_dict = audit_report_dict(rep)
        _write_json(os.path.join(out_dir, "audit_report.json"), audit_dict)
        warnings = list(rep.warnings)
        if rep.errors:
            limits.append("audit errors: " + "; ".join(rep.errors))
        # plot via sibling plot.py (matplotlib); failure degrades, not crash
        plot_py = os.path.join(here, "plot.py")
        if os.path.isfile(plot_py):
            cmd = [sys.executable, plot_py, "--data", str(data_path),
                   "--spec", spec_path,
                   "--out", os.path.join(out_dir, "figure")]
            if table:
                cmd += ["--table", table]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      timeout=300)
                if proc.returncode != 0:
                    tail = (proc.stderr or proc.stdout or "").strip()[-500:]
                    limits.append(f"plot.py failed (exit {proc.returncode}): "
                                  f"{tail}")
                elif proc.stderr.strip():
                    warnings.append("plot.py: " + proc.stderr.strip()[-500:])
            except (OSError, subprocess.TimeoutExpired) as e:
                limits.append(f"plot.py could not run: {e}")
        else:
            limits.append("plot.py not found next to chart_audit.py; "
                          "figure not rendered")
        copy_code()
        for name in REQUIRED_OUTPUT_FILES:
            if name != "result.json" and not os.path.isfile(
                    os.path.join(out_dir, name)):
                limits.append(f"missing required file {name}")
        panels = [f"({pn['label']}) {pn['chart_type']}: {pn['title']}"
                  for pn in spec["panels"]]
        quality = rep.quality or {}
        missing_total = sum((quality.get("missing_by_column") or {}).values())
        rows = quality.get("rows")
        try:
            digest = sha256_file(data_path)
        except OSError:
            digest = "unavailable"
        summary_text = (
            f"Multi-panel figure ({'; '.join(panels)}) for target "
            f"{spec['target_column']!r}"
            + (f" grouped by {spec['group_column']!r}"
               if spec.get("group_column") else " (no group column)")
            + f", from {rows} rows of {data_path}"
            + (f" table {table}" if table else "")
            + f"; missing total = {missing_total}, duplicate rows = "
              f"{quality.get('duplicate_rows')} "
              f"({DUPLICATE_ROWS_DEFINITION}, retained); audit "
              f"ok = {not rep.errors}. Per-panel statistics (n, mean/SD, "
              "median/IQR, r) are in caption.md, full descriptives in "
              "summary_table.md. No significance test was performed; no "
              "p-values are claimed.")
        assumptions = list(spec.get("notes", []))
        assumptions.append(refinement_note or REFINEMENT_PENDING)
        known = {
            "case_id": case_id,
            "status": "ok" if not limits else "partial",
            "audit_ok": not rep.errors,
            "chart_type": "multi-panel: " + "; ".join(panels),
            "panels": panels,
            "target_column": spec["target_column"],
            "group_column": spec.get("group_column"),
            "rows": rows,
            "files": [n for n in REQUIRED_OUTPUT_FILES
                      if n == "result.json" or os.path.isfile(
                          os.path.join(out_dir, n))],
            "sources": [f"input: {data_path}"
                        + (f" table: {table}" if table else "")
                        + f" rows: {rows} sha256: {digest}"],
            "assumptions": assumptions,
            "warnings": warnings,
            "uncertainty": ("; ".join(warnings) if warnings else
                            "none beyond the declared missing/duplicate "
                            "counts; units as declared in source headers "
                            "('dimensionless' where none)"),
            "change_records": [
                f"missing_value_policy: {spec['missing_value_policy']} "
                f"(missing total = {missing_total})",
                f"duplicate rows = {quality.get('duplicate_rows')} "
                f"({DUPLICATE_ROWS_DEFINITION}); retained, not removed",
                "no source values changed; spec/caption/summary generated "
                "by chart_audit.py --deliver, no hand transcription"],
            "data_quality": {
                "rows": rows,
                "duplicate_rows": quality.get("duplicate_rows"),
                "missing_by_column": quality.get("missing_by_column")},
            "limits": list(limits),
        }
        # write provisional result, then let validate_output.py judge it
        _write_json(os.path.join(out_dir, "result.json"),
                    _deliver_result(case, known, summary_text))
        validator = os.path.join(here, "validate_output.py")
        if os.path.isfile(validator):
            cmd = [sys.executable, validator, "--output-dir", out_dir,
                   "--fix-result"]
            if case_path:
                cmd += ["--case", case_path]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      timeout=120)
                vrep = json.loads(proc.stdout) if proc.stdout.strip() else {}
                if vrep.get("status_recommendation") == "partial":
                    known["status"] = "partial"
                    for lim in vrep.get("limits", []):
                        if lim not in limits:
                            limits.append(lim)
                    known["limits"] = list(limits)
            except (OSError, subprocess.TimeoutExpired,
                    json.JSONDecodeError) as e:
                warnings.append(f"validate_output.py could not run: {e}")
                known["warnings"] = warnings
        if known["status"] == "ok":
            action = ("STEP 2 MANDATORY refinement check (baseline is NOT "
                      "finished work): compare target/group/predictor, "
                      "titles, units against task.md + data dictionary; "
                      "visually inspect figure.png (overlap/clipping/tofu/"
                      "crowded or low-information panels); verify caption "
                      "statistics + audit warnings. Mismatch => re-run "
                      "--deliver with --target/--group/--title and "
                      "--refinement-note '<what changed>'; match => re-run "
                      "or edit result.json assumptions to replace the "
                      "REFINEMENT CHECK PENDING line with what was checked "
                      "and why the default design was kept. Then re-run "
                      "validate_output.py.")
        else:
            action = ("PARTIAL baseline written (no crash). Fix the limits "
                      "above if recoverable (wrong column/table/path, plot "
                      "failure) and re-run --deliver; do not accept partial "
                      "for a fixable error. Then do the step-2 refinement "
                      "check before delivering.")
        return finish(known, summary_text, action)
    except Exception as e:  # last-resort anti-crash: honest partial result
        limits.append(f"deliver failed: {type(e).__name__}: {e}")
        try:
            copy_code()
            if not os.path.isfile(os.path.join(out_dir, "caption.md")):
                with open(os.path.join(out_dir, "caption.md"), "w",
                          encoding="utf-8") as f:
                    f.write("# Partial delivery\n\nBaseline generation "
                            f"failed: {e}\n\nn = not_reported; no values "
                            "were invented.\n")
        except Exception:
            pass
        summary_text = (f"Partial delivery for case {case_id}: baseline "
                        f"generation failed ({e}); see limits. No values "
                        "were invented.")
        known = {
            "case_id": case_id, "status": "partial", "audit_ok": False,
            "chart_type": "none", "target_column": target,
            "group_column": group, "rows": None,
            "files": sorted(set(os.listdir(out_dir)) | {"result.json"})
            if os.path.isdir(out_dir) else ["result.json"],
            "sources": [f"input: {data_path}"],
            "assumptions": [refinement_note or REFINEMENT_PENDING],
            "warnings": [], "uncertainty": str(e),
            "change_records": ["no source values changed"],
            "data_quality": [str(e)], "limits": list(limits),
        }
        return finish(known, summary_text,
                      "Fix the failure in limits and re-run --deliver; "
                      "this partial result is a safety net, not a delivery.")


# ---------------------------------------------------------------- self-test
GOOD_CSV = "time (min),yield (%)\n0,12.5\n10,38.0\n20,61.5\n30,80.0\n"
GOOD_SPEC = {
    "chart_type": "line", "title": "Yield over time",
    "x_label": "Time", "x_unit": "min", "y_label": "Yield", "y_unit": "%",
    "x_axis": {"min": 0, "max": 30, "scale": "linear"},
    "y_axis": {"min": 0, "max": 100, "scale": "linear"},
    "missing_value_policy": "error",
    "chart_choice_reason": "ordered numeric x, numeric y, >=3 points: line + markers",
    "series": [{"name": "run A", "x_column": "time (min)", "y_column": "yield (%)",
                "values": [12.5, 38.0, 61.5, 80.0]}],
}
GROUP_CSV = ("species,petal (cm)\nsetosa,1.4\nsetosa,1.4\nsetosa,1.3\n"
             "versicolor,4.7\nversicolor,4.5\nversicolor,4.2\n"
             "virginica,6.0\nvirginica,5.1\nvirginica,5.9\n")


def _case(tmp, name, csv_text, spec_obj):
    d = os.path.join(tmp, name + ".csv")
    s = os.path.join(tmp, name + ".json")
    with open(d, "w", encoding="utf-8") as f:
        f.write(csv_text)
    with open(s, "w", encoding="utf-8") as f:
        json.dump(spec_obj, f)
    return audit(d, s)


def _mut(spec, fn):
    import copy
    s = copy.deepcopy(spec)
    fn(s)
    return s


def _group_spec(chart_type, agg):
    spec = {
        "chart_type": chart_type, "title": "Petal by species",
        "x_label": "Species", "x_unit": "dimensionless",
        "y_label": "Petal", "y_unit": "cm",
        "x_axis": {"scale": "categorical"},
        "y_axis": {"min": 0, "max": 7, "scale": "linear"},
        "missing_value_policy": "error",
        "chart_choice_reason": "categorical group with replicates",
        "series": [{"name": "petal", "x_column": "species",
                    "y_column": "petal (cm)", "group_by": "species",
                    "aggregation": agg,
                    "categories": ["setosa", "versicolor", "virginica"],
                    "checksum": {"n": 9, "sum": 34.5, "min": 1.3, "max": 6.0}}],
    }
    if agg == "mean":
        spec["series"][0]["group_values"] = {
            "setosa": 4.1 / 3, "versicolor": 13.4 / 3, "virginica": 17.0 / 3}
        spec["series"][0]["group_sd"] = {
            "setosa": sd([1.4, 1.4, 1.3]), "versicolor": sd([4.7, 4.5, 4.2]),
            "virginica": sd([6.0, 5.1, 5.9])}
        spec["series"][0]["group_n"] = {"setosa": 3, "versicolor": 3,
                                        "virginica": 3}
        spec["error_bars"] = {"present": True, "type": "sd"}
    return spec


def self_test():
    cases = []  # (name, csv, spec, should_pass, expect_warning_substr or None)
    def add(name, csv_text, spec, ok, warn=None):
        cases.append((name, csv_text, spec, ok, warn))

    add("good", GOOD_CSV, GOOD_SPEC, True)
    add("empty_data", "time (min),yield (%)\n", GOOD_SPEC, False)
    add("blank_file", "", GOOD_SPEC, False)
    add("value_mismatch", GOOD_CSV, _mut(
        GOOD_SPEC, lambda s: s["series"][0].update(values=[12.5, 38.0, 61.5, 81.0])), False)
    add("missing_label", GOOD_CSV, _mut(GOOD_SPEC, lambda s: s.update(y_label="")), False)
    add("missing_unit", GOOD_CSV, _mut(GOOD_SPEC, lambda s: s.pop("y_unit")), False)
    add("unit_mismatch", GOOD_CSV, _mut(GOOD_SPEC, lambda s: s.update(y_unit="mg")), False)
    # unit symbols keep case: MPa in header, MPa in spec passes, mpa fails
    mpa_csv = "age (day),strength (MPa)\n1,10.0\n7,20.0\n28,30.0\n"
    mpa_spec = {
        "chart_type": "line", "title": "Strength by age",
        "x_label": "Age", "x_unit": "day",
        "y_label": "Strength", "y_unit": "MPa",
        "x_axis": {"min": 0, "max": 30, "scale": "linear"},
        "y_axis": {"min": 0, "max": 40, "scale": "linear"},
        "missing_value_policy": "error",
        "chart_choice_reason": "ordered numeric x, numeric y: line + markers",
        "series": [{"name": "strength", "x_column": "age (day)",
                    "y_column": "strength (MPa)",
                    "values": [10.0, 20.0, 30.0]}],
    }
    add("unit_case_preserved_mpa", mpa_csv, mpa_spec, True)
    add("unit_case_mismatch_mpa_lower", mpa_csv,
        _mut(mpa_spec, lambda s: s.update(y_unit="mpa")), False)
    # Wine-style float class labels: data '1.0' is category '1'
    wine_csv = ("class,alcohol\n1.0,14.0\n1.0,13.0\n1.0,14.5\n"
                "2.0,12.0\n2.0,12.5\n2.0,11.5\n3.0,13.5\n3.0,13.0\n3.0,14.0\n")
    wine_spec = {
        "chart_type": "box", "title": "Alcohol by class",
        "x_label": "Class", "x_unit": "dimensionless",
        "y_label": "Alcohol", "y_unit": "dimensionless",
        "x_axis": {"scale": "categorical"},
        "y_axis": {"min": 10, "max": 16, "scale": "linear"},
        "missing_value_policy": "error",
        "chart_choice_reason": "categorical group with replicates: box",
        "series": [{"name": "alcohol", "x_column": "class",
                    "y_column": "alcohol", "group_by": "class",
                    "aggregation": "none", "categories": ["1", "2", "3"],
                    "checksum": {"n": 9, "sum": 118.0, "min": 11.5,
                                 "max": 14.5}}],
    }
    add("wine_float_class_labels_integerized", wine_csv, wine_spec, True)
    add("axis_clips_data", GOOD_CSV, _mut(GOOD_SPEC, lambda s: s["y_axis"].update(max=50)), False)
    add("missing_values_no_policy", "time (min),yield (%)\n0,12.5\n10,\n20,61.5\n",
        _mut(GOOD_SPEC, lambda s: (s.pop("missing_value_policy"),
                                   s["series"][0].pop("values"))), False)
    add("missing_values_declared_drop",
        "time (min),yield (%)\n0,12.5\n5,20.0\n10,\n15,50.0\n20,61.5\n30,80.0\n",
        _mut(GOOD_SPEC, lambda s: (s.update(missing_value_policy="drop"),
                                   s["series"][0].pop("values"),
                                   s["series"][0].update(checksum={
                                       "n": 5, "sum": 224.0, "min": 12.5, "max": 80.0}))), True)
    # drop >20% is now a declared warning, not a hard error
    add("drop_over_20pct_is_warning",
        "time (min),yield (%)\n0,12.5\n10,\n20,\n30,80.0\n",
        _mut(GOOD_SPEC, lambda s: (s.update(missing_value_policy="drop"),
                                   s["series"][0].pop("values"),
                                   s["series"][0].update(checksum={
                                       "n": 2, "sum": 92.5, "min": 12.5, "max": 80.0}))),
        True, warn=">20%")
    # axis span >10x is a warning; clipping stays an error (axis_clips_data)
    add("axis_span_over_10x_is_warning", GOOD_CSV,
        _mut(GOOD_SPEC, lambda s: s["y_axis"].update(min=0, max=10000)),
        True, warn=">10x")
    bar_spec = _mut(GOOD_SPEC, lambda s: (s.update(chart_type="bar"),
                                          s["y_axis"].update(min=60)))
    add("truncated_bar_axis", GOOD_CSV, bar_spec, False)
    add("truncated_bar_justified", GOOD_CSV, _mut(
        bar_spec, lambda s: s.update(
            truncated_axis_justification="axis break shown; values labelled on bars")), True)
    add("unknown_column", GOOD_CSV,
        _mut(GOOD_SPEC, lambda s: s["series"][0].update(y_column="nope")), False)
    add("non_numeric_y", "time (min),yield (%)\n0,high\n10,38.0\n",
        _mut(GOOD_SPEC, lambda s: s["series"][0].pop("values")), False)
    add("log_scale_nonpositive", "time (min),yield (%)\n0,0\n10,38.0\n20,61.5\n",
        _mut(GOOD_SPEC, lambda s: (s["y_axis"].update(scale="log", min=0.1),
                                   s["series"][0].pop("values"))), False)
    add("unverifiable_series_refused", GOOD_CSV,
        _mut(GOOD_SPEC, lambda s: s["series"][0].pop("values")), False)
    add("x_checksum_mismatch", GOOD_CSV, _mut(
        GOOD_SPEC, lambda s: s["series"][0].update(
            x_checksum={"n": 4, "sum": 999, "min": 0, "max": 30})), False)
    # grouped box / aggregated bar
    add("box_grouped_unique_categories", GROUP_CSV, _group_spec("box", "none"), True)
    add("aggregated_bar_mean_sd", GROUP_CSV, _group_spec("bar", "mean"), True)
    bad_agg = _group_spec("bar", "mean")
    bad_agg["series"][0]["group_values"]["setosa"] = 9.9
    add("aggregated_bar_wrong_mean", GROUP_CSV, bad_agg, False)
    bad_sd = _group_spec("bar", "mean")
    bad_sd["series"][0]["group_sd"]["setosa"] = 5.0
    add("aggregated_bar_wrong_sd", GROUP_CSV, bad_sd, False)
    bad_cat = _group_spec("box", "none")
    bad_cat["series"][0]["categories"] = ["setosa", "versicolor"]
    add("categories_missing_level", GROUP_CSV, bad_cat, False)
    # histogram
    hist_csv = "value\n" + "\n".join(str(v) for v in
                                     [1, 2, 2, 3, 3, 3, 4, 4, 5, 9]) + "\n"
    hist_spec = {
        "chart_type": "histogram", "title": "Distribution",
        "x_label": "Value", "x_unit": "dimensionless",
        "y_label": "Count", "y_unit": "dimensionless",
        "x_axis": {"min": 0, "max": 10, "scale": "linear"},
        "y_axis": {"min": 0, "max": 5, "scale": "linear"},
        "missing_value_policy": "error",
        "chart_choice_reason": "single numeric column distribution",
        "series": [{"name": "value", "x_column": "value",
                    "checksum": {"n": 10, "sum": 36, "min": 1, "max": 9},
                    "bins": {"edges": [0, 2.5, 5, 7.5, 10]},
                    "bin_counts": [3, 5, 1, 1]}],
    }
    add("histogram_good", hist_csv, hist_spec, True)
    add("histogram_wrong_counts", hist_csv, _mut(
        hist_spec, lambda s: s["series"][0].update(bin_counts=[3, 5, 1, 2])), False)
    add("histogram_axis_clips_counts", hist_csv, _mut(
        hist_spec, lambda s: s["y_axis"].update(max=4)), False)
    # transform standardize / log10
    ys = [12.5, 38.0, 61.5, 80.0]
    tr_spec = _mut(GOOD_SPEC, lambda s: (
        s["series"][0].pop("values"),
        s["series"][0].update(checksum={"n": 4, "sum": sum(ys),
                                        "min": min(ys), "max": max(ys)}),
        s.update(transform={"type": "standardize", "applies_to": "y",
                            "params": {"mean": mean(ys), "sd": sd(ys)}}),
        s["y_axis"].update(min=-2, max=2)))
    add("transform_standardize_good", GOOD_CSV, tr_spec, True)
    add("transform_standardize_bad_params", GOOD_CSV, _mut(
        tr_spec, lambda s: s["transform"]["params"].update(mean=0.0)), False)
    log_spec = _mut(GOOD_SPEC, lambda s: (
        s["series"][0].pop("values"),
        s["series"][0].update(checksum={"n": 4, "sum": sum(ys),
                                        "min": min(ys), "max": max(ys)}),
        s.update(transform={"type": "log10", "applies_to": "y", "params": {}}),
        s["y_axis"].update(min=1, max=2)))
    add("transform_log10_good", GOOD_CSV, log_spec, True)
    add("transform_log10_axis_clips_drawn", GOOD_CSV, _mut(
        log_spec, lambda s: s["y_axis"].update(max=1.5)), False)
    # datetime x
    dt_csv = "date,value\n2026-01-01,3\n2026-01-02,5\n2026-01-04,4\n"
    dt_spec = {
        "chart_type": "line", "title": "Value over time",
        "x_label": "Date", "x_unit": "dimensionless",
        "y_label": "Value", "y_unit": "dimensionless",
        "x_axis": {"min": "2026-01-01", "max": "2026-01-04", "scale": "datetime"},
        "y_axis": {"min": 0, "max": 6, "scale": "linear"},
        "missing_value_policy": "error",
        "chart_choice_reason": "datetime x, numeric y: line + markers",
        "series": [{"name": "value", "x_column": "date", "y_column": "value",
                    "values": [3, 5, 4],
                    "x_checksum": {"n": 3, "min": "2026-01-01",
                                   "max": "2026-01-04"}}],
    }
    add("datetime_x_good", dt_csv, dt_spec, True)
    add("datetime_x_axis_clips", dt_csv, _mut(
        dt_spec, lambda s: s["x_axis"].update(max="2026-01-03")), False)
    # quality missing_count + correlation heatmap + multi-panel
    qual_spec = {
        "chart_type": "bar", "title": "Missing per column",
        "x_label": "Column", "x_unit": "dimensionless",
        "y_label": "Missing count", "y_unit": "dimensionless",
        "x_axis": {"scale": "categorical"},
        "y_axis": {"min": 0, "max": 3, "scale": "linear"},
        "missing_value_policy": "drop",
        "chart_choice_reason": "data-quality panel",
        "series": [{"name": "missing", "aggregation": "missing_count",
                    "columns": ["a", "b"], "group_values": {"a": 1, "b": 0},
                    "categories": ["a", "b"]}],
    }
    add("quality_missing_count_good", "a,b\n1,2\n,3\n4,5\n", qual_spec, True)
    add("quality_missing_count_wrong", "a,b\n1,2\n,3\n4,5\n", _mut(
        qual_spec, lambda s: s["series"][0]["group_values"].update(a=2)), False)
    heat_csv = "a,b,c\n1,2,9\n2,4,7\n3,6,5\n4,8,3\n"
    heat_spec = {
        "chart_type": "heatmap", "title": "Correlation",
        "x_label": "Column", "x_unit": "dimensionless",
        "y_label": "Column", "y_unit": "dimensionless",
        "x_axis": {"scale": "categorical"}, "y_axis": {"scale": "categorical"},
        "colorbar": {"min": -1, "max": 1, "label": "Pearson r"},
        "missing_value_policy": "error",
        "chart_choice_reason": "numeric columns on different scales",
        "series": [{"name": "corr", "aggregation": "correlation",
                    "columns": ["a", "b", "c"],
                    "matrix": {"a": {"a": 1, "b": 1, "c": -1},
                               "b": {"a": 1, "b": 1, "c": -1},
                               "c": {"a": -1, "b": -1, "c": 1}}}],
    }
    add("correlation_heatmap_good", heat_csv, heat_spec, True)
    add("correlation_heatmap_wrong", heat_csv, _mut(
        heat_spec, lambda s: s["series"][0]["matrix"]["a"].update(b=0.5)), False)
    panels_spec = {"title": "Two panels", "missing_value_policy": "error",
                   "panels": [_mut(GOOD_SPEC, lambda s: s.pop("missing_value_policy")),
                              _group_spec("box", "none")]}
    panels_spec["panels"][1].pop("missing_value_policy")
    add("multi_panel_mixed_data_rejected", GOOD_CSV, panels_spec, False)
    # category_limit pooling into Other
    many_csv = "g,v\n" + "\n".join(f"g{i},{i}" for i in range(1, 16)) + "\n"
    many_spec = {
        "chart_type": "bar", "orientation": "horizontal", "title": "Many groups",
        "x_label": "Value", "x_unit": "dimensionless",
        "y_label": "Group", "y_unit": "dimensionless",
        "x_axis": {"min": 0, "max": 20, "scale": "linear"},
        "y_axis": {"scale": "categorical"},
        "missing_value_policy": "error",
        "chart_choice_reason": ">12 categories: horizontal sorted bar, top-11 + Other",
        "series": [{"name": "v", "x_column": "g", "y_column": "v",
                    "group_by": "g", "aggregation": "mean",
                    "category_limit": {"max": 12, "other_label": "Other"},
                    "group_values": {**{f"g{i}": float(i) for i in range(5, 16)},
                                     "Other": 2.5},
                    "group_n": {**{f"g{i}": 1 for i in range(5, 16)},
                                "Other": 4}}],
    }
    add("category_limit_other_pooling", many_csv, many_spec, True)
    # summary table mismatch
    sum_spec = _mut(GOOD_SPEC, lambda s: s.update(summary_table={
        "numeric_columns": [{"column": "yield (%)", "n": 4, "missing": 0,
                             "mean": 999, "sd": sd(ys), "median": 49.75,
                             "q1": 31.625, "q3": 66.125, "min": 12.5,
                             "max": 80.0}]}))
    add("summary_table_mismatch", GOOD_CSV, sum_spec, False)

    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        # SQLite profile / extract / audit --table / make-spec round trip
        db = os.path.join(tmp, "case.db")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE iris (sepal_length REAL, petal_length REAL, species TEXT)")
        con.executemany("INSERT INTO iris VALUES (?,?,?)",
                        [(5.1, 1.4, "setosa"), (4.9, 1.4, "setosa"),
                         (4.9, 1.4, "setosa"), (7.0, 4.7, "versicolor"),
                         (6.4, 4.5, "versicolor"), (5.9, 4.2, "versicolor"),
                         (6.3, 6.0, "virginica"), (5.8, 5.1, "virginica"),
                         (7.1, 5.9, "virginica"), (None, 5.0, "virginica")])
        con.execute("CREATE TABLE meta (k TEXT)")
        con.execute("INSERT INTO meta VALUES ('x')")
        con.commit()
        con.close()
        prof = profile(db, "iris")
        sqlite_ok = (prof.get("ok") and prof["rows"] == 10
                     and prof["duplicate_rows"] == 1
                     and prof["column_profiles"]["sepal_length"]["missing"] == 1
                     and prof["column_profiles"]["species"]["levels"].get("setosa") == 3
                     and prof["column_profiles"]["petal_length"]["mean"] is not None
                     and prof["suggested_group"] == "species")
        print(f"[{'OK ' if sqlite_ok else 'FAIL'}] sqlite_profile_stats")
        failures += 0 if sqlite_ok else 1
        ext = extract_table(db, "iris", os.path.join(tmp, "data.csv"))
        ext_ok = ext.get("ok") and ext["rows"] == 10 and len(ext["sha256"]) == 64
        print(f"[{'OK ' if ext_ok else 'FAIL'}] sqlite_extract_table")
        failures += 0 if ext_ok else 1
        spec_obj, summary_md, caption_md = make_spec(db, table="iris")
        ms_ok = spec_obj is not None and len(spec_obj["panels"]) >= 4
        if ms_ok:
            spec_path = os.path.join(tmp, "made_spec.json")
            with open(spec_path, "w", encoding="utf-8") as f:
                json.dump(spec_obj, f)
            rep = audit(db, spec_path, table="iris")
            ms_ok = not rep.errors and "n =" in caption_md \
                and "median" in caption_md and "Summary statistics" in summary_md
            if not ms_ok:
                print("  make-spec audit errors:", rep.errors)
        print(f"[{'OK ' if ms_ok else 'FAIL'}] make_spec_sqlite_round_trip")
        failures += 0 if ms_ok else 1
        # Concrete shape: ordinal age levels shuffled, MPa unit preserved
        ages = [28, 1, 365, 7, 90, 3, 180, 14, 56]
        rows = ["cement,water,age (day),strength (MPa)"]
        for ai, age in enumerate(ages):
            for rep_i in range(3):
                rows.append(f"{200.5 + ai},{180.25 + rep_i},{age},"
                            f"{12.0 + ai * 3 + rep_i}")
        concrete_csv = os.path.join(tmp, "concrete.csv")
        open(concrete_csv, "w", encoding="utf-8").write("\n".join(rows) + "\n")
        spec_obj, _summary, caption_md = make_spec(concrete_csv)
        age_order = ["1", "3", "7", "14", "28", "56", "90", "180", "365"]
        concrete_ok = spec_obj is not None
        if concrete_ok:
            bar = next(pn for pn in spec_obj["panels"]
                       if pn["chart_type"] == "bar"
                       and pn["series"][0].get("aggregation") == "mean")
            bar_line = next(l for l in caption_md.splitlines()
                            if "by age" in l)
            positions = [bar_line.index(f"{a}: n =") for a in age_order]
            concrete_ok = (
                bar["series"][0]["categories"] == age_order
                and list(bar["series"][0]["group_values"]) == age_order
                and bar["y_unit"] == "MPa"
                and positions == sorted(positions))
            spec_path = os.path.join(tmp, "concrete_spec.json")
            json.dump(spec_obj, open(spec_path, "w", encoding="utf-8"))
            concrete_ok = concrete_ok and not audit(
                concrete_csv, spec_path).errors
        print(f"[{'OK ' if concrete_ok else 'FAIL'}] "
              f"make_spec_concrete_age_numeric_order_mpa")
        failures += 0 if concrete_ok else 1
        # >12 categories: top-11 + Other horizontal bar, grouping kept
        rows = ["category,predictor,response"]
        for i in range(1, 16):
            for rep_i in (-0.1, 0.0, 0.1):
                rows.append(f"cat{i:02d},{i + rep_i},{i + rep_i}")
        many_csv = os.path.join(tmp, "many.csv")
        open(many_csv, "w", encoding="utf-8").write("\n".join(rows) + "\n")
        spec_obj, _summary, caption_md = make_spec(many_csv)
        many_ok = spec_obj is not None and spec_obj["group_column"] == "category"
        if many_ok:
            bar = next(pn for pn in spec_obj["panels"]
                       if pn["chart_type"] == "bar"
                       and pn["series"][0].get("aggregation") == "mean")
            gv = bar["series"][0]["group_values"]
            many_ok = (bar.get("orientation") == "horizontal"
                       and len(gv) == 12 and list(gv)[-1] == "Other"
                       and bar["series"][0]["pooled_groups"] ==
                       ["cat04", "cat03", "cat02", "cat01"]
                       and "'Other' pools" in caption_md)
            spec_path = os.path.join(tmp, "many_spec.json")
            json.dump(spec_obj, open(spec_path, "w", encoding="utf-8"))
            many_ok = many_ok and not audit(many_csv, spec_path).errors
        print(f"[{'OK ' if many_ok else 'FAIL'}] "
              f"make_spec_many_categories_top11_other")
        failures += 0 if many_ok else 1
        # Wine shape: float class labels integerized everywhere
        rows = ["class,alcohol,malic_acid,ash"]
        for cls, base in ((1.0, 14.0), (2.0, 12.0), (3.0, 13.0)):
            for rep_i in range(3):
                rows.append(f"{cls},{base + rep_i * 0.5},"
                            f"{2.0 + rep_i},{2.5 + rep_i * 0.1}")
        wine_csv_path = os.path.join(tmp, "wine.csv")
        open(wine_csv_path, "w", encoding="utf-8").write("\n".join(rows) + "\n")
        spec_obj, summary_md, caption_md = make_spec(wine_csv_path)
        wine_ok = spec_obj is not None and spec_obj["group_column"] == "class"
        if wine_ok:
            box = next(pn for pn in spec_obj["panels"]
                       if pn["chart_type"] == "box")
            wine_ok = (box["series"][0]["categories"] == ["1", "2", "3"]
                       and "1: n =" in caption_md and "1.0:" not in caption_md
                       and "| 1 |" in summary_md)
            spec_path = os.path.join(tmp, "wine_spec.json")
            json.dump(spec_obj, open(spec_path, "w", encoding="utf-8"))
            wine_ok = wine_ok and not audit(wine_csv_path, spec_path).errors
        print(f"[{'OK ' if wine_ok else 'FAIL'}] "
              f"make_spec_wine_labels_integerized")
        failures += 0 if wine_ok else 1
        # duplicate_rows = excess beyond first occurrence (3 identical -> 2)
        dup_csv = os.path.join(tmp, "dup.csv")
        open(dup_csv, "w", encoding="utf-8").write(
            "a,b\n1,2\n1,2\n1,2\n3,4\n5,6\n")
        dup_prof = profile(dup_csv)
        _spec, _summary, caption_md = make_spec(dup_csv)
        dup_ok = (dup_prof.get("duplicate_rows") == 2
                  and "excess rows beyond the first occurrence"
                  in dup_prof.get("duplicate_rows_definition", "")
                  and "duplicate rows = 2 (excess rows beyond"
                  in caption_md)
        print(f"[{'OK ' if dup_ok else 'FAIL'}] duplicate_rows_excess_count")
        failures += 0 if dup_ok else 1
        empty_db = os.path.join(tmp, "empty.db")
        con = sqlite3.connect(empty_db)
        con.execute("CREATE TABLE t (a REAL)")
        con.commit()
        con.close()
        empty_ok = not profile(empty_db).get("ok")
        print(f"[{'OK ' if empty_ok else 'FAIL'}] sqlite_empty_table_rejected")
        failures += 0 if empty_ok else 1
        # --deliver safe baseline: complete set + contract fields + pending
        # step-2 marker; recoverable error and no-numeric data still write
        # an honest result.json instead of crashing.
        deliver_csv = os.path.join(tmp, "deliver.csv")
        open(deliver_csv, "w", encoding="utf-8").write(
            "sepal_length (cm),sepal_width (cm),petal_length (cm),"
            "petal_width (cm),species\n"
            "5.1,3.5,1.4,0.2,setosa\n4.9,3.0,1.4,0.2,setosa\n"
            "4.7,3.2,1.3,0.2,setosa\n7.0,3.2,4.7,1.4,versicolor\n"
            "6.4,3.2,4.5,1.5,versicolor\n6.9,3.1,4.9,1.5,versicolor\n"
            "6.3,3.3,6.0,2.5,virginica\n5.8,2.7,5.1,1.9,virginica\n"
            "7.1,3.0,5.9,2.1,virginica\n")
        deliver_case = os.path.join(tmp, "case.json")
        json.dump({"case_id": "self-test-deliver",
                   "output_contract": {"fields": [
                       "summary", "figure", "method", "data_quality",
                       "custom_unknown_field"]}},
                  open(deliver_case, "w", encoding="utf-8"))
        deliver_out = os.path.join(tmp, "deliver_out")
        dreport, drc = deliver(deliver_csv, deliver_out,
                               case_path=deliver_case)
        dresult = json.load(open(os.path.join(deliver_out, "result.json"),
                                 encoding="utf-8"))
        try:
            import matplotlib  # noqa: F401
            expect_ok = True
        except ImportError:
            expect_ok = False
        deliver_ok = (
            all(f in dresult for f in ("summary", "figure", "method",
                                       "data_quality",
                                       "custom_unknown_field"))
            and "petal" in str(dresult["summary"])
            and any("REFINEMENT CHECK PENDING" in a
                    for a in dresult["assumptions"])
            and os.path.isfile(os.path.join(deliver_out, "chart_spec.json"))
            and os.path.isfile(os.path.join(deliver_out, "caption.md"))
            and (dreport["status"] == "ok" and drc == 0 if expect_ok
                 else dreport["status"] in ("ok", "partial")))
        print(f"[{'OK ' if deliver_ok else 'FAIL'}] "
              f"deliver_baseline_contract_complete: "
              f"status={dreport['status']} rc={drc}")
        failures += 0 if deliver_ok else 1
        bad_out = os.path.join(tmp, "deliver_bad_out")
        breport, brc = deliver(deliver_csv, bad_out, case_path=deliver_case,
                               target="no_such_column")
        bresult = json.load(open(os.path.join(bad_out, "result.json"),
                                 encoding="utf-8"))
        bad_ok = (brc == 1 and breport["status"] == "partial"
                  and bresult["status"] == "partial"
                  and "summary" in bresult
                  and "RECOVERABLE" in breport["action_required"]
                  and any("no_such_column" in lim
                          for lim in bresult["limits"]))
        print(f"[{'OK ' if bad_ok else 'FAIL'}] "
              f"deliver_recoverable_error_partial_not_crash")
        failures += 0 if bad_ok else 1
        text_csv = os.path.join(tmp, "text_only.csv")
        open(text_csv, "w", encoding="utf-8").write("a,b\nx,y\np,q\n")
        text_out = os.path.join(tmp, "deliver_text_out")
        treport, trc = deliver(text_csv, text_out, case_path=deliver_case)
        tresult = json.load(open(os.path.join(text_out, "result.json"),
                                 encoding="utf-8"))
        text_ok = (trc == 1 and treport["status"] == "no_chart"
                   and tresult["status"] == "no_chart"
                   and "summary" in tresult
                   and os.path.isfile(os.path.join(text_out, "caption.md")))
        print(f"[{'OK ' if text_ok else 'FAIL'}] "
              f"deliver_no_numeric_no_chart_not_crash")
        failures += 0 if text_ok else 1
        # group-missing rows: scatter/box checksums must describe the
        # group-present drawn rows only (audit drops group-missing rows),
        # otherwise make-spec self-fails its own audit into partial.
        gm_csv = os.path.join(tmp, "group_missing.csv")
        open(gm_csv, "w", encoding="utf-8").write(
            "x,y,g\n0,10,A\n1,11,A\n2,12,A\n3,13,A\n"
            "4,20,B\n5,21,B\n6,22,B\n7,23,B\n99,999,\n")
        gm_out = os.path.join(tmp, "deliver_gm_out")
        greport, grc = deliver(gm_csv, gm_out, case_path=deliver_case)
        gm_ok = (greport["audit_ok"] is True
                 and (greport["status"] == "ok" and grc == 0
                      if expect_ok else True))
        print(f"[{'OK ' if gm_ok else 'FAIL'}] "
              f"deliver_group_missing_rows_ok: "
              f"status={greport['status']} rc={grc} "
              f"limits={greport['limits'] if not gm_ok else ''}")
        failures += 0 if gm_ok else 1
        # auto-suggested group unusable with target (disjoint missing):
        # fall back to no-group panels, never crash to partial.
        dj_csv = os.path.join(tmp, "group_disjoint.csv")
        open(dj_csv, "w", encoding="utf-8").write(
            "x,y,g\n1,,A\n2,,B\n3,,A\n4,10,\n5,11,\n6,12,\n7,13,\n")
        dj_out = os.path.join(tmp, "deliver_dj_out")
        dreport2, drc2 = deliver(dj_csv, dj_out, case_path=deliver_case)
        dj_ok = (dreport2["audit_ok"] is True
                 and dreport2["group_column"] is None
                 and (dreport2["status"] == "ok" and drc2 == 0
                      if expect_ok else True))
        print(f"[{'OK ' if dj_ok else 'FAIL'}] "
              f"deliver_auto_group_unusable_fallback: "
              f"status={dreport2['status']} rc={drc2} "
              f"limits={dreport2['limits'] if not dj_ok else ''}")
        failures += 0 if dj_ok else 1
        # explicitly requested but empty group: recoverable partial naming
        # the fix, not a raw ValueError.
        eg_out = os.path.join(tmp, "deliver_eg_out")
        eg_csv = os.path.join(tmp, "group_empty.csv")
        open(eg_csv, "w", encoding="utf-8").write(
            "x,y,g\n1,10,\n2,11,\n3,12,\n4,13,\n")
        ereport, erc = deliver(eg_csv, eg_out, case_path=deliver_case,
                               group="g")
        eresult = json.load(open(os.path.join(eg_out, "result.json"),
                                 encoding="utf-8"))
        eg_ok = (erc == 1 and ereport["status"] == "partial"
                 and any("zero rows where both" in lim
                         for lim in eresult["limits"])
                 and not any("ValueError" in lim
                             for lim in eresult["limits"]))
        print(f"[{'OK ' if eg_ok else 'FAIL'}] "
              f"deliver_explicit_empty_group_named_error")
        failures += 0 if eg_ok else 1
        for name, csv_text, spec_obj, should_pass, warn in cases:
            rep = _case(tmp, name, csv_text, spec_obj)
            passed = not rep.errors
            warn_ok = warn is None or any(warn in w for w in rep.warnings)
            good = passed == should_pass and warn_ok
            if not good:
                failures += 1
            print(f"[{'OK ' if good else 'FAIL'}] {name}: "
                  f"audit={'pass' if passed else 'fail'} "
                  f"expected={'pass' if should_pass else 'fail'}"
                  f"{'' if warn_ok else ' missing-warning:' + str(warn)} "
                  f"errors={rep.errors if not good else len(rep.errors)}")
    total = len(cases) + 14
    print(f"self-test: {total - failures}/{total} cases behaved as expected")
    return 0 if failures == 0 else 1


# ---------------------------------------------------------------- CLI
def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", help="source data CSV/TSV/JSON/SQLite")
    p.add_argument("--spec", help="chart specification JSON")
    p.add_argument("--table", help="SQLite table name (audit/profile/"
                                   "make-spec/extract)")
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--profile", action="store_true",
                   help="print dataset profile JSON for --data and exit")
    p.add_argument("--make-spec", action="store_true",
                   help="generate complete-delivery spec skeleton from --data")
    p.add_argument("--extract", action="store_true",
                   help="extract --table from SQLite --data to CSV --out")
    p.add_argument("--deliver", action="store_true",
                   help="one-command safe baseline into --out-dir "
                        "(step 1 only; step-2 refinement check mandatory)")
    p.add_argument("--out-dir", help="output directory (--deliver)")
    p.add_argument("--case", help="case.json for case_id/output_contract "
                                  "(--deliver)")
    p.add_argument("--refinement-note",
                   help="step-2 check outcome recorded in result.json "
                        "assumptions (--deliver re-run)")
    p.add_argument("--out", help="output path for --make-spec spec / --extract CSV")
    p.add_argument("--summary-out", help="write summary_table.md (--make-spec)")
    p.add_argument("--caption-out", help="write caption.md draft (--make-spec)")
    p.add_argument("--target", help="target column override (--make-spec/--deliver)")
    p.add_argument("--group", help="group column override (--make-spec/--deliver)")
    p.add_argument("--title", help="figure title override (--make-spec/--deliver)")
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.profile:
        if not args.data:
            p.error("--profile requires --data")
        out = profile(args.data, args.table)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out.get("ok") else 1
    if args.deliver:
        if not args.data or not args.out_dir:
            p.error("--deliver requires --data and --out-dir")
        report, rc = deliver(args.data, args.out_dir, case_path=args.case,
                             table=args.table, target=args.target,
                             group=args.group, title=args.title,
                             refinement_note=args.refinement_note)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return rc
    if args.extract:
        if not args.data or not args.out:
            p.error("--extract requires --data and --out")
        out = extract_table(args.data, args.table, args.out)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out.get("ok") else 1
    if args.make_spec:
        if not args.data or not args.out:
            p.error("--make-spec requires --data and --out")
        spec, summary_md, caption_md = make_spec(
            args.data, table=args.table, target=args.target,
            group=args.group, title=args.title)
        if spec is None:
            print(json.dumps({"ok": False, "errors": summary_md},
                             ensure_ascii=False, indent=2))
            return 1
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(spec, f, ensure_ascii=False, indent=1)
        written = [args.out]
        if args.summary_out:
            with open(args.summary_out, "w", encoding="utf-8") as f:
                f.write(summary_md)
            written.append(args.summary_out)
        if args.caption_out:
            with open(args.caption_out, "w", encoding="utf-8") as f:
                f.write(caption_md)
            written.append(args.caption_out)
        print(json.dumps({
            "ok": True, "written": written,
            "target_column": spec["target_column"],
            "group_column": spec["group_column"],
            "panels": [f"({pn['label']}) {pn['chart_type']}: {pn['title']}"
                       for pn in spec["panels"]],
            "missing_value_policy": spec["missing_value_policy"],
        }, ensure_ascii=False, indent=2))
        return 0
    if not args.data or not args.spec:
        p.error("--data and --spec are required (or --self-test/--profile/"
                "--make-spec/--extract)")
    rep = audit(args.data, args.spec, table=args.table,
                command=" ".join(sys.argv))
    print(json.dumps(audit_report_dict(rep), ensure_ascii=False, indent=2))
    return 0 if not rep.errors else 1


if __name__ == "__main__":
    sys.exit(main())
