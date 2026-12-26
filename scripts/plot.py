#!/usr/bin/env python3
"""Render a figure strictly from data + chart_spec.json (spec v2).

Usage:
    python3 plot.py --data data.csv --spec chart_spec.json --out figure
    python3 plot.py --data case.db --table iris --spec chart_spec.json --out figure
    python3 plot.py --data data.csv --spec chart_spec.json --out figure --svg

Writes figure.png (300 dpi) and figure.pdf (and figure.svg with --svg).
Each format is exported in its own try/except: a PDF/SVG failure degrades
to PNG-only with a stderr warning instead of losing the whole figure;
only a PNG failure is fatal.

Supports single-panel specs and panels[] multi-panel specs (panel labels
a/b/c/...), chart types line/scatter/bar/box/histogram/heatmap, aggregated
bars (group_by + mean, drawn as mean +/- SD with n labels, horizontal +
category_limit "Other" pooling when declared), box plots with category
tick labels + deterministic jitter + legend, group_by color+marker for
scatter/line, transform standardize/log10/ln, datetime x axes, the
missing_count quality panel and correlation/group-mean heatmaps.

Audit gate: if chart_audit.py sits next to this file it is run first and
plotting is refused on audit failure (override: --skip-audit, which says
so on stderr). Deliver plot.py AND chart_audit.py together in the output
so the figure stays independently re-runnable and re-auditable; if the
audit script is absent this script warns and still plots (the delivered
audit_report.json + validate_output.py remain the gate).

Data input: CSV/TSV/JSON/JSONL/SQLite. Excel is not read; export CSV first.
Only dependency: matplotlib.
"""
import argparse
import csv
import json
import math
import os
import random
import re
import sqlite3
import subprocess
import sys
import textwrap
from datetime import datetime

OKABE_ITO = ["#E69F00", "#56B4E9", "#009E73", "#F0E442",
             "#0072B2", "#D55E00", "#CC79A7", "#000000"]
MARKERS = ["o", "s", "^", "D", "v", "P", "X", "*"]
MISSING = {"", "na", "n/a", "nan", "null", "none", "-", "--"}
DT_FORMATS = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d",
              "%Y/%m/%d %H:%M:%S", "%Y/%m/%d", "%Y-%m-%dT%H:%M")


def is_missing(v):
    return v is None or str(v).strip().lower() in MISSING


def num(v):
    try:
        x = float(str(v).strip())
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def canon_level(raw):
    """Integer-valued decimal labels ('1.0' Wine class) display as '1'."""
    s = str(raw).strip()
    return str(int(float(s))) if re.fullmatch(r"-?\d+\.0+", s) else s


def sort_levels(labels):
    """Numeric levels ascending by value (age 1,3,7,14,28,...), never
    lexicographic; text levels keep their given order. A pooled 'Other'
    label always stays last."""
    labels = [canon_level(x) for x in labels]
    other = [x for x in labels if x == "Other"]
    rest = [x for x in labels if x != "Other"]
    if rest and all(num(x) is not None for x in rest):
        rest = sorted(rest, key=lambda x: num(x))
    return rest + other


def short_label(text, max_len=22):
    text = str(text)
    return text if len(text) <= max_len else text[:max_len - 1] + "…"


def wrap_title(text, width):
    """Wrap a panel title to at most 2 lines within `width` chars,
    truncating over-long column names with an ellipsis instead of
    letting the title clip or overlap the neighbouring panel.
    Returns (wrapped_text, fontsize)."""
    text = " ".join(str(text).split())
    # a single very long token (column name) is truncated, not broken
    words = [short_label(w, width) for w in text.split(" ")]
    lines = textwrap.wrap(" ".join(words), width=width,
                          break_long_words=False, break_on_hyphens=False)
    if len(lines) > 2:
        lines = lines[:2]
        lines[1] = short_label(lines[1] + " " + " ".join(
            textwrap.wrap(" ".join(words), width=width,
                          break_long_words=False,
                          break_on_hyphens=False)[2:]), width)
        if not lines[1].endswith("…"):
            lines[1] = lines[1][:width - 1].rstrip() + "…"
    longest = max((len(l) for l in lines), default=0)
    fontsize = 10 if longest <= width * 0.8 else 9 if longest <= width else 8
    if len(lines) > 1:
        fontsize = min(fontsize, 9)
    return "\n".join(lines), fontsize


def parse_dt(v):
    s = str(v).strip()
    for fmt in DT_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def load_rows(path, table=None, spec=None):
    lower = str(path).lower()
    if lower.endswith((".db", ".sqlite", ".sqlite3")):
        table = table or (spec or {}).get("source_table")
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        if table is None:
            if len(tables) != 1:
                raise SystemExit(f"database has tables {tables}; pass --table "
                                 f"or declare source_table in spec")
            table = tables[0]
        cur = con.execute(f'SELECT * FROM "{table}"')
        header = [d[0] for d in cur.description]
        rows = [dict(zip(header, ["" if v is None else str(v) for v in r]))
                for r in cur.fetchall()]
        con.close()
        return rows
    if lower.endswith((".xlsx", ".xls")):
        raise SystemExit("Excel is not read directly; export the sheet to "
                         "CSV first (see SKILL.md)")
    if lower.endswith((".json", ".jsonl")):
        text = open(path, encoding="utf-8-sig").read()
        records = ([json.loads(l) for l in text.splitlines() if l.strip()]
                   if lower.endswith(".jsonl") else json.loads(text))
        if isinstance(records, dict):
            records = records.get("data") or records.get("records") or []
        return [{k: ("" if v is None else str(v)) for k, v in r.items()}
                for r in records]
    text = None
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = open(path, encoding=enc).read()
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise SystemExit("cannot read data file (tried utf-8 and gb18030)")
    delim = max([",", "\t", ";"], key=lambda d: text[:4096].count(d))
    import io
    return list(csv.DictReader(io.StringIO(text), delimiter=delim))


def mean(vs):
    return sum(vs) / len(vs)


def sd(vs):
    if len(vs) < 2:
        return 0.0
    m = mean(vs)
    return math.sqrt(sum((v - m) ** 2 for v in vs) / (len(vs) - 1))


def transform_values(transform, axis_letter, values):
    if not transform or transform.get("type", "none") == "none":
        return list(values)
    if transform.get("applies_to", "y") not in (axis_letter, "both"):
        return list(values)
    t = transform["type"]
    params = transform.get("params") or {}
    if t == "standardize":
        m = params.get("mean", mean(values))
        s = params.get("sd", sd(values)) or 1.0
        return [(v - m) / s for v in values]
    if t == "log10":
        return [math.log10(v) for v in values]
    if t in ("ln", "log"):
        return [math.log(v) for v in values]
    return list(values)


def axis_label(panel, letter):
    label = panel.get(f"{letter}_label", "")
    unit = panel.get(f"{letter}_unit")
    transform = panel.get("transform") or {}
    suffix = ""
    if transform.get("applies_to", "y") in (letter, "both"):
        if transform.get("type") == "standardize":
            suffix = " (standardized, z)"
            unit = None
        elif transform.get("type") in ("log10", "ln", "log"):
            suffix = f" ({transform['type']})"
    if unit not in (None, "", "dimensionless"):
        return f"{label} ({unit}){suffix}"
    return f"{label}{suffix}"


def collect(rows, panel, s):
    """Return list of (group, x_raw, y_raw, err) usable points."""
    xcol, ycol = s.get("x_column"), s.get("y_column")
    if panel["chart_type"] == "histogram" and ycol is None:
        ycol = xcol
    eb = panel.get("error_bars") or {}
    pts = []
    for r in rows:
        if is_missing(r.get(xcol)) or is_missing(r.get(ycol)):
            continue
        if s.get("group_by") and is_missing(r.get(s["group_by"])):
            continue
        y = num(r[ycol])
        if y is None:
            continue
        g = canon_level(r[s["group_by"]]) if s.get("group_by") \
            else s.get("name", "series")
        err = num(r[eb["column"]]) if eb.get("present") and eb.get("column") in r else None
        pts.append((g, canon_level(r[xcol]), y, err))
    return pts


def draw_panel(ax, rows, panel, title_prefix="", title_width=34):
    ctype = panel["chart_type"]
    transform = panel.get("transform")
    legend_below = False
    for si, s in enumerate(panel["series"]):
        stransform = s.get("transform") or transform
        agg = s.get("aggregation")

        # ---- quality: missing count per column ----
        if agg == "missing_count":
            cols = s.get("columns") or list(rows[0].keys())
            counts = [sum(1 for r in rows if is_missing(r.get(c))) for c in cols]
            bars = ax.bar(range(len(cols)), counts, color=OKABE_ITO[4])
            ax.set_xticks(range(len(cols)))
            ax.set_xticklabels(
                [short_label(c, 16 if len(cols) > 8 else 22) for c in cols],
                rotation=30, ha="right",
                fontsize=7 if len(cols) > 8 else 8)
            for b, c in zip(bars, counts):
                ax.text(b.get_x() + b.get_width() / 2, c, str(c),
                        ha="center", va="bottom", fontsize=8)
            # counts are integers: never show fractional ticks (0.25, 0.5)
            from matplotlib.ticker import MaxNLocator
            ax.yaxis.set_major_locator(MaxNLocator(integer=True))
            if counts and max(counts) == 0:
                # an all-zero quality panel must say so in words, not
                # present as an empty/broken chart
                ax.text(0.5, 0.55, "No missing values\nin any column",
                        transform=ax.transAxes, ha="center", va="center",
                        fontsize=9, color="#333333",
                        bbox=dict(boxstyle="round,pad=0.4",
                                  facecolor="white", alpha=0.85,
                                  edgecolor="#999999", linewidth=0.5))
            continue

        # ---- heatmap ----
        if ctype == "heatmap" or agg == "correlation":
            cols = s["columns"]
            if agg == "correlation":
                row_keys = cols
                matrix = [[s["matrix"][a][b] for b in cols] for a in cols]
            else:
                row_keys = list(s["matrix"].keys())
                matrix = [[s["matrix"][g][c] for c in cols] for g in row_keys]
            vmin = (panel.get("colorbar") or {}).get("min")
            vmax = (panel.get("colorbar") or {}).get("max")
            im = ax.imshow(matrix, cmap="viridis", aspect="auto",
                           vmin=vmin, vmax=vmax)
            ncols, nrows = len(cols), len(row_keys)
            tick_fs = 8 if ncols <= 8 else 7 if ncols <= 12 else 6
            tick_len = 22 if ncols <= 8 else 16
            ax.set_xticks(range(ncols))
            ax.set_xticklabels([short_label(c, tick_len) for c in cols],
                               rotation=30, ha="right", fontsize=tick_fs)
            ax.set_yticks(range(nrows))
            ax.set_yticklabels([short_label(canon_level(r), tick_len)
                                for r in row_keys], fontsize=tick_fs)
            # every cell is labelled; with many columns the compact
            # leading-zero-free form (.53 / -.53) keeps numbers legible
            # inside small cells instead of dropping most values
            cell_fs = 7 if ncols <= 6 else 6.5 if ncols <= 10 else 6
            flat = [(matrix[i][j], i, j) for i in range(nrows)
                    for j in range(ncols)]
            lo = vmin if vmin is not None else min(v for v, _, _ in flat)
            hi = vmax if vmax is not None else max(v for v, _, _ in flat)
            for v, i, j in flat:
                frac = (v - lo) / (hi - lo) if hi > lo else 0.5
                txt = f"{v:.2f}"
                if ncols > 8 and txt.startswith(("0.", "-0.")):
                    txt = txt.replace("0.", ".", 1)
                ax.text(j, i, txt, ha="center", va="center",
                        fontsize=cell_fs,
                        color="black" if frac > 0.6 else "white")
            cb = ax.figure.colorbar(im, ax=ax, shrink=0.9)
            cb.ax.tick_params(labelsize=8)
            cb.set_label((panel.get("colorbar") or {}).get("label", "value"),
                         fontsize=9)
            continue

        pts = collect(rows, panel, s)
        if not pts:
            raise SystemExit(f"series {s.get('name')!r} has no usable points")

        # ---- histogram ----
        if ctype == "histogram":
            vals = transform_values(stransform, "x", [p[2] for p in pts])
            edges = s["bins"]["edges"]
            counts, _ = _hist_counts(vals, edges)
            widths = [edges[i + 1] - edges[i] for i in range(len(edges) - 1)]
            ax.bar(edges[:-1], counts, width=widths, align="edge",
                   color=OKABE_ITO[4], edgecolor="white", linewidth=0.5,
                   label=s.get("name"))
            if vals:
                sv = sorted(vals)
                med = sv[len(sv) // 2] if len(sv) % 2 else \
                    (sv[len(sv) // 2 - 1] + sv[len(sv) // 2]) / 2
                ax.axvline(med, color="black", linestyle="--",
                           linewidth=1.0)
                ax.text(0.98, 0.95, f"median = {med:.3g} (dashed)\n"
                        f"n = {len(vals)}", transform=ax.transAxes,
                        ha="right", va="top", fontsize=8,
                        bbox=dict(boxstyle="round,pad=0.3",
                                  facecolor="white", alpha=0.8,
                                  edgecolor="#999999", linewidth=0.5))
            continue

        # ---- grouped aggregation bar (mean +/- SD, n labels) ----
        if s.get("group_by") and agg in ("mean", "median", "count", "sum"):
            groups = {}
            for g, _x, y, _e in pts:
                groups.setdefault(g, []).append(y)
            groups = {g: transform_values(stransform, "y", vs)
                      for g, vs in groups.items()}
            limit = s.get("category_limit") or {}
            pooled_applied = bool(limit.get("max")
                                  and len(groups) > limit["max"])
            if pooled_applied:
                def aggval(vs):
                    return mean(vs) if agg == "mean" else sorted(vs)[len(vs) // 2]
                ranked = sorted(groups, key=lambda g: (
                    -aggval(groups[g]),
                    (0, num(g), "") if num(g) is not None else (1, 0.0, g)))
                keep, rest = ranked[:limit["max"] - 1], ranked[limit["max"] - 1:]
                pooled = [y for g in rest for y in groups[g]]
                groups = {g: groups[g] for g in keep}
                groups[limit.get("other_label", "Other")] = pooled
            # declared group_values order when available; numeric levels
            # (age) always ascending unless ranked top-N+Other pooling
            order = [canon_level(g) for g in (s.get("group_values") or {})
                     if canon_level(g) in groups] or list(groups)
            if not pooled_applied:
                order = sort_levels(order)
            vals = []
            for g in order:
                vs = groups[g]
                vals.append(mean(vs) if agg == "mean" else
                            sorted(vs)[len(vs) // 2] if agg == "median" else
                            float(len(vs)) if agg == "count" else sum(vs))
            errs = [sd(groups[g]) for g in order] \
                if (panel.get("error_bars") or {}).get("present") else None
            horizontal = panel.get("orientation") == "horizontal"
            if horizontal:
                order_r = list(reversed(order))
                vals_r = list(reversed(vals))
                errs_r = list(reversed(errs)) if errs else None
                bars = ax.barh(range(len(order_r)), vals_r, xerr=errs_r,
                               color=OKABE_ITO[4], capsize=3)
                ax.set_yticks(range(len(order_r)))
                ax.set_yticklabels([short_label(g, 20) for g in order_r],
                                   fontsize=8)
                for b, g, v in zip(bars, order_r, vals_r):
                    ax.text(v, b.get_y() + b.get_height() / 2,
                            f" {v:.3g} (n={len(groups[g])})",
                            va="center", fontsize=8)
            else:
                bars = ax.bar(range(len(order)), vals, yerr=errs,
                              color=OKABE_ITO[4], capsize=3)
                ax.set_xticks(range(len(order)))
                # n lives in the tick label; a two-line value+n label
                # above each error bar collides with its neighbours
                ax.set_xticklabels(
                    [f"{short_label(g, 16 if len(order) > 8 else 22)}\n"
                     f"(n={len(groups[g])})" for g in order],
                    rotation=30, ha="right",
                    fontsize=7.5 if len(order) > 8 else 8)
                for b, g, v in zip(bars, order, vals):
                    top = v + (sd(groups[g]) if errs else 0)
                    ax.text(b.get_x() + b.get_width() / 2, top,
                            f"{v:.3g}", ha="center", va="bottom",
                            fontsize=7.5 if len(order) > 8 else 8)
            continue

        # ---- box by category/group ----
        if ctype == "box":
            groups = {}
            for g, x, y, _e in pts:
                key = g if s.get("group_by") else x
                groups.setdefault(key, []).append(y)
            order = [canon_level(c) for c in (s.get("categories") or [])
                     if canon_level(c) in groups] or list(groups)
            order = sort_levels(order)
            data = [transform_values(stransform, "y", groups[g]) for g in order]
            # raw points are drawn anyway, so boxplot flier markers would
            # only duplicate them as oversized black circles
            bp = ax.boxplot(data, positions=range(len(order)),
                            patch_artist=True, widths=0.55,
                            showfliers=False)
            rng = random.Random(42)  # deterministic jitter
            for gi, (g, vs) in enumerate(zip(order, data)):
                color = OKABE_ITO[gi % len(OKABE_ITO)]
                bp["boxes"][gi].set_facecolor(color)
                bp["boxes"][gi].set_alpha(0.55)
                xs = [gi + rng.uniform(-0.16, 0.16) for _ in vs]
                # per-group color + marker so legend entries are tellable
                # apart (not identical black dots)
                ax.scatter(xs, vs, color=color, edgecolors="black",
                           linewidths=0.4, marker=MARKERS[gi % len(MARKERS)],
                           s=22, zorder=3)
            ax.set_xticks(range(len(order)))
            ax.set_xticklabels(
                [f"{short_label(g, 18)}\n(n={len(groups[g])})"
                 for g in order],
                rotation=30, ha="right", fontsize=8)
            # no legend: tick labels name the groups (with n), and a
            # below-axis legend collides with the x-axis label
            continue

        # ---- line / scatter / raw bar, grouped by color+marker ----
        groups = {}
        for g, x, y, err in pts:
            groups.setdefault(g, []).append((x, y, err))
        groups = {g: groups[g] for g in sort_levels(list(groups))}
        # large-n scatter: smaller, translucent markers against overplotting
        n_total = len(pts)
        if ctype == "scatter":
            marker_size, marker_alpha = (
                (3, 0.35) if n_total > 1000 else
                (4, 0.45) if n_total > 500 else
                (5, 0.6) if n_total > 200 else (6, 0.85))
        else:
            marker_size, marker_alpha = (4, 1.0) if n_total > 200 else (6, 1.0)
        drawn_xy = []
        for gi, (g, gpts) in enumerate(groups.items()):
            color = OKABE_ITO[(si + gi) % len(OKABE_ITO)]
            marker = MARKERS[(si + gi) % len(MARKERS)]
            ys = transform_values(stransform, "y", [p[1] for p in gpts])
            errs = [p[2] for p in gpts]
            yerr = errs if all(e is not None for e in errs) else None
            xs_num = [num(p[0]) for p in gpts]
            xs_dt = [parse_dt(p[0]) for p in gpts]
            if ctype == "bar":
                if all(num(p[0]) is not None for p in gpts):
                    idx = sorted(range(len(gpts)), key=lambda i: num(gpts[i][0]))
                    gpts = [gpts[i] for i in idx]
                    ys = [ys[i] for i in idx]
                    yerr = [yerr[i] for i in idx] if yerr else None
                ax.bar([p[0] for p in gpts], ys, yerr=yerr, color=color,
                       capsize=3, label=str(g))
            elif all(x is not None for x in xs_num):
                xs = transform_values(stransform, "x", xs_num)
                if ctype == "line":
                    order_idx = sorted(range(len(xs)), key=lambda i: xs[i])
                    xs = [xs[i] for i in order_idx]
                    ys = [ys[i] for i in order_idx]
                    yerr = [yerr[i] for i in order_idx] if yerr else None
                    ax.errorbar(xs, ys, yerr=yerr, marker=marker, color=color,
                                markersize=marker_size, capsize=3,
                                label=str(g))
                else:
                    ax.errorbar(xs, ys, yerr=yerr, fmt=marker, color=color,
                                markersize=marker_size, alpha=marker_alpha,
                                capsize=3, label=str(g))
                    drawn_xy.extend(zip(xs, ys))
            elif all(d is not None for d in xs_dt):
                order_idx = sorted(range(len(xs_dt)), key=lambda i: xs_dt[i])
                xs = [xs_dt[i] for i in order_idx]
                ys = [ys[i] for i in order_idx]
                yerr = [yerr[i] for i in order_idx] if yerr else None
                fmt = "-" if ctype == "line" else ""
                ax.errorbar(xs, ys, yerr=yerr, fmt=marker + fmt, color=color,
                            markersize=marker_size,
                            alpha=marker_alpha if ctype == "scatter" else 1.0,
                            capsize=3, label=str(g))
                ax.figure.autofmt_xdate(rotation=30)
            else:
                raise SystemExit(f"x values in series {s.get('name')!r} are "
                                 f"neither numeric nor datetime")

    if ctype == "scatter":
        # Pearson r + n on the figure itself (same drawn points the
        # caption reports), so the panel is readable standalone
        try:
            xy = drawn_xy
        except NameError:
            xy = []
        if len(xy) >= 3:
            mx = mean([p[0] for p in xy])
            my = mean([p[1] for p in xy])
            sxx = sum((p[0] - mx) ** 2 for p in xy)
            syy = sum((p[1] - my) ** 2 for p in xy)
            if sxx > 0 and syy > 0:
                r = sum((p[0] - mx) * (p[1] - my)
                        for p in xy) / math.sqrt(sxx * syy)
                ax.text(0.98, 0.02, f"Pearson r = {r:.2f} (n = {len(xy)})",
                        transform=ax.transAxes, ha="right", va="bottom",
                        fontsize=8,
                        bbox=dict(boxstyle="round,pad=0.3",
                                  facecolor="white", alpha=0.8,
                                  edgecolor="#999999", linewidth=0.5))
    title_text, title_fs = wrap_title(
        f"{title_prefix}{panel.get('title', '')}", title_width)
    ax.set_title(title_text, fontsize=title_fs,
                 loc="left" if title_prefix else "center")
    ax.set_xlabel("\n".join(textwrap.wrap(axis_label(panel, "x"), 44)
                            or [""]), fontsize=9)
    ax.set_ylabel("\n".join(textwrap.wrap(axis_label(panel, "y"), 44)
                            or [""]), fontsize=9)
    for axis_name, setter, scale_setter in (
            ("x_axis", ax.set_xlim, ax.set_xscale),
            ("y_axis", ax.set_ylim, ax.set_yscale)):
        axis = panel.get(axis_name) or {}
        if axis.get("scale") in ("categorical", "datetime"):
            if axis.get("scale") == "datetime" and axis.get("min") and axis.get("max"):
                try:
                    setter(parse_dt(axis["min"]), parse_dt(axis["max"]))
                except Exception:
                    pass
            continue
        if axis.get("min") is not None and axis.get("max") is not None:
            try:
                setter(axis["min"], axis["max"])
            except Exception:
                pass
        if axis.get("scale") == "log":
            scale_setter("log")
    if ctype != "heatmap":
        ax.grid(True, linewidth=0.4, alpha=0.4)
    handles, labels = ax.get_legend_handles_labels()
    # de-duplicate, and never draw a single-series legend (it only repeats
    # the title/axis and covers data)
    seen, uniq = set(), []
    for h, lab in zip(handles, labels):
        if lab not in seen:
            seen.add(lab)
            uniq.append((h, lab))
    if len(uniq) > 1:
        if legend_below:
            ax.legend([h for h, _ in uniq], [lab for _, lab in uniq],
                      loc="upper center", bbox_to_anchor=(0.5, -0.22),
                      ncol=min(len(uniq), 3), frameon=False, fontsize=7.5,
                      handletextpad=0.3, columnspacing=1.0)
        else:
            ax.legend([h for h, _ in uniq], [lab for _, lab in uniq],
                      frameon=True, framealpha=0.85, fontsize=8)


def _hist_counts(vals, edges):
    counts = [0] * (len(edges) - 1)
    for v in vals:
        for j in range(len(edges) - 1):
            if edges[j] <= v < edges[j + 1] or \
                    (j == len(edges) - 2 and v == edges[-1]):
                counts[j] += 1
                break
    return counts, edges


def pick_font(plt, texts):
    """First candidate font covering every glyph in the labels; warn with
    the missing glyphs when none does (tofu-box prevention)."""
    from matplotlib import font_manager
    from matplotlib.ft2font import FT2Font
    chars = sorted({c for t in texts for c in str(t) if ord(c) > 127})
    candidates = ("Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei",
                  "PingFang SC", "WenQuanYi Micro Hei", "DejaVu Sans")
    installed = {}
    for f in font_manager.fontManager.ttflist:
        installed.setdefault(f.name, f.fname)
    for name in candidates:
        path = next((p for n, p in installed.items() if name in n), None)
        if not path:
            continue
        if not chars:
            plt.rcParams["font.family"] = name
            return name, []
        try:
            face = FT2Font(path)
            missing = [c for c in chars if face.get_char_index(ord(c)) == 0]
        except Exception:
            continue
        if not missing:
            plt.rcParams["font.family"] = name
            return name, []
    missing = chars
    print(f"WARNING: no installed font covers glyphs {missing!r}; falling "
          f"back to DejaVu Sans -- record this limit in result.json",
          file=sys.stderr)
    plt.rcParams["font.family"] = "DejaVu Sans"
    return "DejaVu Sans", missing


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", required=True)
    p.add_argument("--spec", required=True)
    p.add_argument("--out", default="figure")
    p.add_argument("--table", help="SQLite table name")
    p.add_argument("--svg", action="store_true", help="also export SVG")
    p.add_argument("--skip-audit", action="store_true")
    args = p.parse_args()

    if not args.skip_audit:
        audit_script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "chart_audit.py")
        if os.path.exists(audit_script):
            cmd = [sys.executable, audit_script, "--data", args.data,
                   "--spec", args.spec]
            if args.table:
                cmd += ["--table", args.table]
            audit = subprocess.run(cmd, capture_output=True, text=True)
            if audit.returncode != 0:
                print("AUDIT FAILED, refusing to plot:\n" + audit.stdout,
                      file=sys.stderr)
                return 1
        else:
            print("WARNING: chart_audit.py not found next to plot.py; "
                  "plotting without the audit gate. Deliver both scripts "
                  "together and keep audit_report.json as the gate.",
                  file=sys.stderr)
    else:
        print("WARNING: plotting without audit (--skip-audit)", file=sys.stderr)

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    spec = json.load(open(args.spec, encoding="utf-8"))
    rows = load_rows(args.data, args.table, spec)
    panels = spec.get("panels") or [spec]
    texts = [spec.get("title", "")]
    for panel in panels:
        texts += [panel.get("title", ""), panel.get("x_label", ""),
                  panel.get("y_label", "")]
        for s in panel.get("series", []):
            texts += [s.get("name", "")] + list(s.get("categories") or [])
    pick_font(plt, texts)
    plt.rcParams["axes.unicode_minus"] = False
    plt.rcParams["pdf.fonttype"] = 42
    plt.rcParams["svg.fonttype"] = "none"

    n = len(panels)
    title_width = 54 if n == 1 else 34
    long_titles = any(len(str(pn.get("title", ""))) > title_width
                      for pn in panels)
    if n == 1:
        fig, axes = plt.subplots(figsize=(6, 4.8 if long_titles else 4.5))
        axes = [axes]
    else:
        ncols = 2
        nrows = math.ceil(n / ncols)
        fig, axes_grid = plt.subplots(
            nrows, ncols,
            figsize=(7.2, (3.4 if long_titles else 3.1) * nrows))
        axes = list(axes_grid.flat)
        for extra in axes[n:]:
            extra.set_visible(False)
        axes = axes[:n]
        if spec.get("title"):
            sup_text, _ = wrap_title(spec["title"], 88)
            fig.suptitle(sup_text, fontsize=11)
    for ax, panel in zip(axes, panels):
        prefix = f"({panel.get('label')}) " if n > 1 and panel.get("label") else ""
        draw_panel(ax, rows, panel, title_prefix=prefix,
                   title_width=title_width)
    fig.tight_layout()

    written, failed = [], []
    formats = [("png", {"dpi": 300}), ("pdf", {})]
    if args.svg:
        formats.append(("svg", {}))
    for fmt, kwargs in formats:
        path = f"{args.out}.{fmt}"
        try:
            fig.savefig(path, **kwargs)
            if os.path.getsize(path) == 0:
                raise OSError("empty file")
            written.append(path)
        except Exception as e:  # independent degradation per format
            failed.append((fmt, str(e)))
            print(f"WARNING: {fmt} export failed ({e}); continuing with "
                  f"remaining formats -- record this limit in result.json",
                  file=sys.stderr)
    if not any(w.endswith(".png") for w in written):
        print("ERROR: PNG export failed; no figure delivered", file=sys.stderr)
        return 1
    print(f"wrote {', '.join(written)}"
          + (f"; failed: {[f for f, _ in failed]}" if failed else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
