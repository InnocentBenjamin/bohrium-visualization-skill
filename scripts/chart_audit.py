#!/usr/bin/env python3
"""Zero-dependency audit for scientific chart data + chart spec consistency.

Usage:
    python3 chart_audit.py --data data.csv --spec chart_spec.json
    python3 chart_audit.py --self-test

Exit code 0 = pass, 1 = audit failed, 2 = usage / IO error.
A JSON report is printed to stdout in audit mode.

Design rule (anti false-pass): empty data, unparseable numbers, missing
labels/units, value mismatches, undeclared missing-value handling and
misleading truncated bar axes are ERRORS, never silent passes.
"""
import argparse
import csv
import io
import json
import math
import os
import re
import sys
import sqlite3
import tempfile

CHART_TYPES = {"bar", "line", "scatter", "box", "histogram", "heatmap"}
MISSING_POLICIES = {"drop", "keep_gap", "impute_mean", "impute_median", "error"}
MISSING_TOKENS = {"", "na", "n/a", "nan", "null", "none", "-", "--"}
UNIT_ALIASES = {
    "degc": "°c", "celsius": "°c", "℃": "°c",
    "percent": "%", "percentage": "%",
    "dimensionless": "", "unitless": "", "无量纲": "",
    "seconds": "s", "second": "s", "sec": "s",
    "minutes": "min", "minute": "min",
    "hours": "h", "hour": "h",
    "meters": "m", "metres": "m", "meter": "m",
    "milligrams": "mg", "grams": "g", "kilograms": "kg",
}


def norm_unit(u):
    if u is None:
        return None
    s = str(u).strip().lower()
    return UNIT_ALIASES.get(s, s)


def header_unit(header):
    """Unit declared in a CSV header like 'temperature (°C)' or 'mass [mg]'."""
    m = re.search(r"[\(（\[]\s*([^\)）\]]+?)\s*[\)）\]]\s*$", header.strip())
    if not m:
        m = re.search(r"/\s*([A-Za-z°%][\w°%]*)\s*$", header.strip())
    return norm_unit(m.group(1)) if m else None


def is_missing(raw):
    return raw is None or str(raw).strip().lower() in MISSING_TOKENS


def parse_number(raw):
    """Return float or None if not a finite number. Thousands separators and
    percent signs are NOT silently accepted: they must be cleaned upstream so
    that values match the source verbatim."""
    s = str(raw).strip()
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


class Report:
    def __init__(self):
        self.errors = []
        self.warnings = []
        self.checks = 0

    def err(self, msg):
        self.errors.append(msg)

    def warn(self, msg):
        self.warnings.append(msg)

    def ok(self):
        self.checks += 1


def load_sqlite(path, rep, table=None):
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        if not tables:
            rep.err("sqlite database contains no user tables")
            return None, None
        if table is None and len(tables) > 1:
            rep.err(f"database has multiple tables {tables}; declare source_table in spec (refusing to guess)")
            return None, None
        table = table or tables[0]
        if table not in tables:
            rep.err(f"table {table!r} not in database tables {tables}")
            return None, None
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
    rep.ok()
    return header, data


def load_csv(path, rep, table=None):
    if str(path).lower().endswith((".db", ".sqlite", ".sqlite3")):
        return load_sqlite(path, rep, table)
    lower = str(path).lower()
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
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    rows = [r for r in rows if any(c.strip() for c in r)]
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


def check_axis(rep, spec, axis_name, values, chart_type):
    axis = spec.get(axis_name)
    if not isinstance(axis, dict):
        rep.err(f"spec.{axis_name} missing or not an object")
        return
    scale = axis.get("scale", "linear")
    if scale not in ("linear", "log"):
        rep.err(f"spec.{axis_name}.scale must be 'linear' or 'log', got {scale!r}")
        return
    lo, hi = axis.get("min"), axis.get("max")
    if lo is None or hi is None:
        rep.err(f"spec.{axis_name} must declare both min and max (no implicit range)")
        return
    if (not isinstance(lo, (int, float)) or not isinstance(hi, (int, float))
            or isinstance(lo, bool) or isinstance(hi, bool)
            or not math.isfinite(lo) or not math.isfinite(hi)):
        rep.err(f"spec.{axis_name}.min/max must be finite numbers")
        return
    if scale == "log" and lo <= 0:
        rep.err(f"spec.{axis_name} log scale requires min > 0, got {lo}")
        return
    if hi <= lo:
        rep.err(f"spec.{axis_name}: max ({hi}) must be greater than min ({lo})")
        return
    if values:
        vmin, vmax = min(values), max(values)
        justified_truncation = (
            chart_type == "bar" and axis_name == "y_axis" and lo != 0
            and str(spec.get("truncated_axis_justification", "")).strip()
        )
        if hi < vmax or (lo > vmin and not justified_truncation):
            rep.err(
                f"spec.{axis_name} range [{lo}, {hi}] does not cover data "
                f"range [{vmin}, {vmax}] (points would be clipped)"
            )
        else:
            rep.ok()
        if scale == "log" and vmin <= 0:
            rep.err(f"spec.{axis_name} uses log scale but data contains values <= 0")
        data_span = vmax - vmin
        if data_span > 0 and (hi - lo) > 10 * data_span and not (
                chart_type == "bar" and axis_name == "y_axis" and lo == 0):
            rep.err(f"spec.{axis_name} span [{lo}, {hi}] is >10x data span "
                    f"[{vmin}, {vmax}] (data compressed to invisibility)")
    # Data-integrity red line: bar charts must start at zero unless justified.
    if chart_type == "bar" and axis_name == "y_axis" and values and min(values) < 0:
        if not (lo <= 0 <= hi):
            rep.err("bar chart with negative values: y_axis must include 0")
        else:
            rep.ok()
    elif chart_type == "bar" and axis_name == "y_axis" and lo != 0:
        just = str(spec.get("truncated_axis_justification", "")).strip()
        if len(just) < 20:
            rep.err("truncated_axis_justification must be a substantive "
                    "explanation (>=20 chars), not a token string")
        if values and lo > 0.8 * max(values):
            rep.err(f"bar chart y_axis.min={lo} truncates away most of the bars "
                    f"(data max {max(values)}); refusing")
        if not just:
            rep.err(
                "bar chart y_axis.min is not 0 and no "
                "truncated_axis_justification is given (misleading truncation)"
            )
        else:
            rep.warn(f"bar chart y_axis truncated at {lo}; justification: {just}")
    else:
        rep.ok()


def audit(data_path, spec_path):
    rep = Report()
    try:
        with open(spec_path, encoding="utf-8") as f:
            spec = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        rep.err(f"cannot read spec file: {e}")
        return rep
    header, data = load_csv(data_path, rep,
                            spec.get("source_table") if isinstance(spec, dict) else None)
    if not isinstance(spec, dict) or not spec:
        rep.err("spec is empty or not a JSON object")
        return rep
    if header is None:
        return rep

    chart_type = spec.get("chart_type")
    if chart_type not in CHART_TYPES:
        rep.err(f"spec.chart_type must be one of {sorted(CHART_TYPES)}, got {chart_type!r}")
    else:
        rep.ok()

    for field in ("title", "x_label", "y_label"):
        if not str(spec.get(field, "")).strip():
            rep.err(f"spec.{field} missing or empty (every chart needs title and axis labels)")
        else:
            rep.ok()
    for field in ("x_unit", "y_unit"):
        if field not in spec or spec[field] is None or str(spec[field]).strip() == "":
            rep.err(
                f"spec.{field} missing; declare the unit explicitly "
                f"(use 'dimensionless' when there is none)"
            )
        else:
            rep.ok()

    policy = spec.get("missing_value_policy")
    if policy is None:
        rep.err("spec.missing_value_policy is required (declare it, even if 'error')")
    elif policy not in MISSING_POLICIES:
        rep.err(f"spec.missing_value_policy must be one of {sorted(MISSING_POLICIES)}")

    if not str(spec.get("chart_choice_reason", "")).strip():
        rep.err("spec.chart_choice_reason is required (which decision rule chose this chart)")
    series_list = spec.get("series")
    if not isinstance(series_list, list) or not series_list:
        rep.err("spec.series missing or empty (at least one series required)")
        return rep

    seen_series = set()
    for si, s in enumerate(series_list):
        if isinstance(s, dict):
            key = json.dumps(s, sort_keys=True, ensure_ascii=False)
            if key in seen_series:
                rep.err(f"series[{si}] duplicates an earlier series verbatim")
            seen_series.add(key)
    all_x, all_y = [], []
    for si, s in enumerate(series_list):
        if not isinstance(s, dict):
            rep.err(f"series[{si}] is not an object")
            continue
        name = str(s.get("name", "")).strip()
        if not name:
            rep.err(f"series[{si}].name missing or empty")
        xcol, ycol = s.get("x_column"), s.get("y_column")
        for col_field, col in (("x_column", xcol), ("y_column", ycol)):
            if col not in header:
                rep.err(f"series[{si}].{col_field}={col!r} not found in data header {header}")
        if xcol not in header or ycol not in header:
            continue

        # Unit consistency: header-declared unit vs spec unit.
        for col, unit_field in ((xcol, "x_unit"), (ycol, "y_unit")):
            hu = header_unit(col)
            su = norm_unit(spec.get(unit_field))
            if hu is not None and su is not None and hu != su:
                rep.err(
                    f"unit mismatch for column {col!r}: header declares "
                    f"{hu!r} but spec.{unit_field} is {su!r}"
                )
            elif hu is not None:
                rep.ok()

        xs, ys, missing_rows = [], [], []
        for i, row in enumerate(data, start=2):
            xv_raw, yv_raw = row[xcol], row[ycol]
            if is_missing(xv_raw) or is_missing(yv_raw):
                missing_rows.append(i)
                continue
            yv = parse_number(yv_raw)
            if yv is None:
                rep.err(f"row {i}: y value {yv_raw!r} in column {ycol!r} is not a finite number")
                continue
            xv = parse_number(xv_raw)
            if chart_type in ("line", "scatter", "histogram") and xv is None:
                rep.err(f"row {i}: x value {xv_raw!r} in column {xcol!r} is not a finite number")
                continue
            xs.append(xv if xv is not None else xv_raw.strip())
            ys.append(yv)

        if missing_rows:
            if policy is None:
                rep.err(
                    f"series[{si}] has missing values at rows {missing_rows} but "
                    f"spec.missing_value_policy is not declared"
                )
            elif policy == "error":
                rep.err(f"series[{si}] has missing values at rows {missing_rows} and policy is 'error'")
            elif len(missing_rows) > 0.2 * len(data):
                rep.err(f"series[{si}]: policy '{policy}' would discard "
                        f"{len(missing_rows)}/{len(data)} rows (>20%); refusing silent mass deletion")
            else:
                rep.warn(f"series[{si}]: {len(missing_rows)} missing row(s) handled by policy '{policy}'")
                rep.ok()
        if not ys:
            rep.err(f"series[{si}] has zero usable data points")
            continue
        if len(ys) < 2 and chart_type in ("line", "scatter"):
            rep.err(f"series[{si}] has only {len(ys)} point(s); {chart_type} needs at least 2")
        else:
            rep.ok()

        # Grouping / aggregation: recompute from source, never trust declared.
        group_by = s.get("group_by")
        agg = s.get("aggregation")
        if group_by is not None:
            if group_by not in header:
                rep.err(f"series[{si}].group_by={group_by!r} not found in data header")
            elif agg not in ("mean", "median", "count", "sum", "none"):
                rep.err(f"series[{si}].aggregation must be mean/median/count/sum/none with group_by")
            else:
                groups = {}
                for row in data:
                    if is_missing(row[group_by]) or is_missing(row[ycol]):
                        continue
                    yv = parse_number(row[ycol])
                    if yv is None:
                        continue
                    groups.setdefault(row[group_by].strip(), []).append(yv)
                if not groups:
                    rep.err(f"series[{si}]: group_by produced no groups")
                else:
                    def _agg(vs):
                        if agg == "mean": return sum(vs) / len(vs)
                        if agg == "median":
                            sv = sorted(vs); n = len(sv)
                            return sv[n // 2] if n % 2 else (sv[n // 2 - 1] + sv[n // 2]) / 2
                        if agg == "count": return float(len(vs))
                        if agg == "sum": return sum(vs)
                        return None
                    declared_groups = s.get("group_values")
                    if agg != "none":
                        if not isinstance(declared_groups, dict) or not declared_groups:
                            rep.err(f"series[{si}].group_values required with aggregation={agg} "
                                    f"(declared aggregates are recomputed and compared)")
                        else:
                            bad = []
                            for g, vs in groups.items():
                                dv = parse_number(declared_groups.get(g))
                                if dv is None or abs(dv - _agg(vs)) > 1e-9 * max(1, abs(_agg(vs))):
                                    bad.append(g)
                            extra = set(declared_groups) - set(groups)
                            if bad or extra:
                                rep.err(f"series[{si}] group_values mismatch recomputed "
                                        f"aggregates for groups {bad}; unknown groups {sorted(extra)}")
                            else:
                                rep.ok()
                    rep.ok()
        # Anti false-pass: a series must declare values, a checksum, or
        # group_values (aggregation) so the audit can verify it. Omitting
        # all three is an error, not a pass.
        if (s.get("values") is None and s.get("checksum") is None
                and s.get("group_values") is None):
            rep.err(f"series[{si}] declares neither values, checksum, nor group_values; "
                    f"unverifiable series are refused")
        checksum = s.get("checksum")
        if checksum is not None:
            if not isinstance(checksum, dict):
                rep.err(f"series[{si}].checksum must be an object {{n,sum,min,max}}")
            else:
                expect = {"n": len(ys), "sum": sum(ys),
                          "min": min(ys) if ys else None, "max": max(ys) if ys else None}
                bad = [k for k in expect
                       if parse_number(checksum.get(k)) is None
                       or abs(parse_number(checksum.get(k)) - expect[k]) > 1e-6 * max(1, abs(expect[k]))]
                if bad:
                    rep.err(f"series[{si}].checksum mismatch on {bad}: declared {checksum} vs data {expect}")
                else:
                    rep.ok()
        # Declared values must match the source data verbatim (numeric equality
        # after parsing, plus same count and order).
        declared = s.get("values")
        if declared is not None:
            if not isinstance(declared, list) or len(declared) != len(ys):
                rep.err(
                    f"series[{si}].values length "
                    f"{len(declared) if isinstance(declared, list) else 'n/a'} != data points {len(ys)}"
                )
            else:
                bad = [j for j, (d, y) in enumerate(zip(declared, ys))
                        if parse_number(d) is None or parse_number(d) != y]
                if bad:
                    rep.err(f"series[{si}].values mismatch data at positions {bad} "
                            f"(declared values must match source exactly)")
                else:
                    rep.ok()
        declared_cats = s.get("categories")
        if declared_cats is not None:
            def _catkey(c):
                n = parse_number(c)
                return ("num", n) if n is not None else ("str", str(c).strip())
            cats = [str(x) for x in xs]
            if [_catkey(c) for c in declared_cats] != [_catkey(c) for c in cats]:
                rep.err(f"series[{si}].categories {declared_cats} != data categories {cats}")
            else:
                rep.ok()

        all_x.extend([x for x in xs if isinstance(x, float)])
        all_y.extend(ys)

    check_axis(rep, spec, "x_axis", all_x, chart_type)
    check_axis(rep, spec, "y_axis", all_y, chart_type)

    eb = spec.get("error_bars")
    if isinstance(eb, dict) and eb.get("present"):
        if eb.get("type") not in ("sd", "se", "ci95", "range"):
            rep.err("spec.error_bars.type must be one of sd/se/ci95/range when present")
        ecol = eb.get("column")
        if ecol not in header:
            rep.err(f"spec.error_bars.column={ecol!r} not found in data header")
        else:
            bad = [i for i, row in enumerate(data, start=2)
                   if is_missing(row[ecol]) or parse_number(row[ecol]) is None
                   or parse_number(row[ecol]) < 0]
            if bad:
                rep.err(f"error bar column {ecol!r} has missing/negative/non-numeric values at rows {bad}")
            else:
                rep.ok()
                yaxis = spec.get("y_axis") or {}
                if all_y and isinstance(yaxis.get("max"), (int, float)):
                    max_err = max(parse_number(row[ecol]) for row in data
                                  if not is_missing(row[ecol]))
                    if max(all_y) + max_err > yaxis["max"]:
                        rep.err("error bars extend beyond y_axis.max (would be clipped)")
    return rep


GOOD_CSV = "time (min),yield (%)\n0,12.5\n10,38.0\n20,61.5\n30,80.0\n"
GOOD_SPEC = {
    "chart_type": "line",
    "title": "Yield over time",
    "x_label": "Time", "x_unit": "min",
    "y_label": "Yield", "y_unit": "%",
    "x_axis": {"min": 0, "max": 30, "scale": "linear"},
    "y_axis": {"min": 0, "max": 100, "scale": "linear"},
    "missing_value_policy": "error",
    "chart_choice_reason": "ordered numeric x, numeric y, >=3 points: line + markers",
    "series": [{"name": "run A", "x_column": "time (min)", "y_column": "yield (%)",
                "values": [12.5, 38.0, 61.5, 80.0]}],
}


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


def self_test():
    cases = []  # (name, csv, spec, should_pass)
    cases.append(("good", GOOD_CSV, GOOD_SPEC, True))
    cases.append(("empty_data", "time (min),yield (%)\n", GOOD_SPEC, False))
    cases.append(("blank_file", "", GOOD_SPEC, False))
    cases.append(("value_mismatch", GOOD_CSV,
                  _mut(GOOD_SPEC, lambda s: s["series"][0].update(values=[12.5, 38.0, 61.5, 81.0])), False))
    cases.append(("missing_label", GOOD_CSV,
                  _mut(GOOD_SPEC, lambda s: s.update(y_label="")), False))
    cases.append(("missing_unit", GOOD_CSV,
                  _mut(GOOD_SPEC, lambda s: s.pop("y_unit")), False))
    cases.append(("unit_mismatch", GOOD_CSV,
                  _mut(GOOD_SPEC, lambda s: s.update(y_unit="mg")), False))
    cases.append(("axis_clips_data", GOOD_CSV,
                  _mut(GOOD_SPEC, lambda s: s["y_axis"].update(max=50)), False))
    cases.append(("missing_values_no_policy",
                  "time (min),yield (%)\n0,12.5\n10,\n20,61.5\n",
                  _mut(GOOD_SPEC, lambda s: (s.pop("missing_value_policy"),
                                             s["series"][0].pop("values"))), False))
    cases.append(("missing_values_declared_drop",
                  "time (min),yield (%)\n0,12.5\n5,20.0\n10,\n15,50.0\n20,61.5\n30,80.0\n",
                  _mut(GOOD_SPEC, lambda s: (s.update(missing_value_policy="drop"),
                                             s["series"][0].pop("values"),
                                             s["series"][0].update(checksum={
                                                 "n": 5, "sum": 224.0, "min": 12.5, "max": 80.0}))), True))
    bar_spec = _mut(GOOD_SPEC, lambda s: (s.update(chart_type="bar"),
                                          s["y_axis"].update(min=60)))
    cases.append(("truncated_bar_axis", GOOD_CSV, bar_spec, False))
    bar_ok = _mut(bar_spec, lambda s: s.update(
        truncated_axis_justification="axis break shown; values labelled on bars"))
    cases.append(("truncated_bar_justified", GOOD_CSV, bar_ok, True))
    cases.append(("unknown_column", GOOD_CSV,
                  _mut(GOOD_SPEC, lambda s: s["series"][0].update(y_column="nope")), False))
    cases.append(("non_numeric_y",
                  "time (min),yield (%)\n0,high\n10,38.0\n",
                  _mut(GOOD_SPEC, lambda s: s["series"][0].pop("values")), False))
    cases.append(("log_scale_nonpositive",
                  "time (min),yield (%)\n0,0\n10,38.0\n20,61.5\n",
                  _mut(GOOD_SPEC, lambda s: (s["y_axis"].update(scale="log", min=0.1),
                                             s["series"][0].pop("values"))), False))

    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        # SQLite + profile cases (Concrete/Iris/Wine delivery form)
        db = os.path.join(tmp, "case.db")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE iris (sepal_length REAL, species TEXT)")
        con.executemany("INSERT INTO iris VALUES (?,?)",
                        [(5.1, "setosa"), (4.9, "setosa"), (4.9, "setosa"),
                         (7.0, "versicolor"), (None, "virginica")])
        con.commit(); con.close()
        prof = profile(db)
        sqlite_ok = (prof.get("ok") and prof["rows"] == 5
                     and prof["duplicate_rows"] == 1
                     and prof["column_profiles"]["sepal_length"]["missing"] == 1
                     and prof["column_profiles"]["species"]["levels"].get("setosa") == 3)
        print(f"[{'OK ' if sqlite_ok else 'FAIL'}] sqlite_profile: {prof if not sqlite_ok else 'rows/dup/missing/levels correct'}")
        if not sqlite_ok:
            failures += 1
        empty_db = os.path.join(tmp, "empty.db")
        con = sqlite3.connect(empty_db)
        con.execute("CREATE TABLE t (a REAL)"); con.commit(); con.close()
        empty_ok = not profile(empty_db).get("ok")
        print(f"[{'OK ' if empty_ok else 'FAIL'}] sqlite_empty_table_rejected")
        if not empty_ok:
            failures += 1
        for name, csv_text, spec_obj, should_pass in cases:
            rep = _case(tmp, name, csv_text, spec_obj)
            passed = not rep.errors
            status = "OK " if passed == should_pass else "FAIL"
            if passed != should_pass:
                failures += 1
            print(f"[{status}] {name}: audit={'pass' if passed else 'fail'} "
                  f"expected={'pass' if should_pass else 'fail'} "
                  f"errors={rep.errors if passed != should_pass else len(rep.errors)}")
    total = len(cases) + 2
    print(f"self-test: {total - failures}/{total} cases behaved as expected")
    return 0 if failures == 0 else 1


def profile(data_path, table=None):
    """Dataset profile for Concrete/Iris/Wine-style tables: shape, missing,
    duplicates, numeric ranges, categorical level counts. No silent fixes."""
    rep = Report()
    header, data = load_csv(data_path, rep, table)
    if header is None:
        return {"ok": False, "errors": rep.errors}
    seen, dup = set(), 0
    for row in data:
        key = tuple(row[h] for h in header)
        if key in seen:
            dup += 1
        seen.add(key)
    cols = {}
    for h in header:
        vals = [row[h] for row in data]
        missing = sum(1 for v in vals if is_missing(v))
        nums = [parse_number(v) for v in vals if not is_missing(v)]
        numeric = bool(nums) and all(n is not None for n in nums)
        info = {"missing": missing, "numeric": numeric,
                "unit_in_header": header_unit(h)}
        if numeric:
            info.update(min=min(nums), max=max(nums),
                        zeros=sum(1 for n in nums if n == 0),
                        negatives=sum(1 for n in nums if n < 0))
        else:
            levels = {}
            for v in vals:
                if not is_missing(v):
                    levels[v.strip()] = levels.get(v.strip(), 0) + 1
            info["levels"] = dict(sorted(levels.items(), key=lambda kv: -kv[1])[:20])
            info["level_count"] = len(levels)
        cols[h] = info
    return {"ok": True, "rows": len(data), "columns": header,
            "duplicate_rows": dup, "column_profiles": cols}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", help="source data CSV")
    p.add_argument("--spec", help="chart specification JSON")
    p.add_argument("--self-test", action="store_true", help="run built-in positive/negative cases")
    p.add_argument("--profile", action="store_true",
                   help="print dataset profile JSON for --data (CSV or SQLite) and exit")
    p.add_argument("--table", help="SQLite table name (default: first user table)")
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.profile:
        if not args.data:
            p.error("--profile requires --data")
        out = profile(args.data, args.table)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out.get("ok") else 1
    if not args.data or not args.spec:
        p.error("--data and --spec are required (or use --self-test)")
    rep = audit(args.data, args.spec)
    print(json.dumps({
        "ok": not rep.errors,
        "checks_passed": rep.checks,
        "errors": rep.errors,
        "warnings": rep.warnings,
    }, ensure_ascii=False, indent=2))
    return 0 if not rep.errors else 1


if __name__ == "__main__":
    sys.exit(main())
