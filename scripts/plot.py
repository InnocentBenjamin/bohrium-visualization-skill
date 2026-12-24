#!/usr/bin/env python3
"""Render a chart strictly from data + chart_spec.json (binds figure to spec).

Usage: python3 plot.py --data data.csv --spec chart_spec.json --out figure
Writes figure.png (300 dpi) and figure.pdf. Supports line/scatter/bar/box,
optional series group_by (color+marker per group) and error_bars column.
Run chart_audit.py first; this script refuses to plot an unaudited spec
unless --skip-audit is given (and says so on stderr).
"""
import argparse
import csv
import json
import subprocess
import sys

OKABE_ITO = ["#E69F00", "#56B4E9", "#009E73", "#F0E442",
             "#0072B2", "#D55E00", "#CC79A7", "#000000"]
MARKERS = ["o", "s", "^", "D", "v", "P", "X", "*"]


def load_rows(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        sample = f.read(4096)
        f.seek(0)
        delim = max([",", "\t", ";"], key=lambda d: sample.count(d))
        return list(csv.DictReader(f, delimiter=delim))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", required=True)
    p.add_argument("--spec", required=True)
    p.add_argument("--out", default="figure")
    p.add_argument("--skip-audit", action="store_true")
    args = p.parse_args()

    if not args.skip_audit:
        audit = subprocess.run(
            [sys.executable, __file__.replace("plot.py", "chart_audit.py"),
             "--data", args.data, "--spec", args.spec],
            capture_output=True, text=True)
        if audit.returncode != 0:
            print("AUDIT FAILED, refusing to plot:\n" + audit.stdout, file=sys.stderr)
            return 1
    else:
        print("WARNING: plotting without audit", file=sys.stderr)

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    for name in ("Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei",
                 "PingFang SC", "DejaVu Sans"):
        if any(name in f.name for f in font_manager.fontManager.ttflist):
            plt.rcParams["font.family"] = name
            break
    plt.rcParams["axes.unicode_minus"] = False
    plt.rcParams["pdf.fonttype"] = 42

    spec = json.load(open(args.spec, encoding="utf-8"))
    rows = load_rows(args.data)
    fig, ax = plt.subplots(figsize=(6, 4.5))
    ctype = spec["chart_type"]

    for si, s in enumerate(spec["series"]):
        xcol, ycol = s["x_column"], s["y_column"]
        groups = {}
        for r in rows:
            g = r[s["group_by"]].strip() if s.get("group_by") else s.get("name", "series")
            try:
                y = float(r[ycol])
            except (TypeError, ValueError):
                continue
            try:
                x = float(r[xcol])
            except (TypeError, ValueError):
                x = r[xcol].strip()
            err = None
            eb = spec.get("error_bars") or {}
            if eb.get("present") and eb.get("column") in r:
                try:
                    err = float(r[eb["column"]])
                except (TypeError, ValueError):
                    err = None
            groups.setdefault(g, []).append((x, y, err))
        for gi, (g, pts) in enumerate(groups.items()):
            color = OKABE_ITO[(si + gi) % len(OKABE_ITO)]
            marker = MARKERS[(si + gi) % len(MARKERS)]
            xs = [p_[0] for p_ in pts]
            ys = [p_[1] for p_ in pts]
            errs = [p_[2] for p_ in pts]
            yerr = errs if all(e is not None for e in errs) else None
            if ctype == "line":
                ax.errorbar(xs, ys, yerr=yerr, marker=marker, color=color,
                            capsize=3, label=str(g))
            elif ctype == "scatter":
                ax.errorbar(xs, ys, yerr=yerr, fmt=marker, color=color,
                            capsize=3, label=str(g))
            elif ctype == "bar":
                ax.bar([str(x) for x in xs], ys, yerr=yerr, color=color,
                       capsize=3, label=str(g))
            elif ctype == "box":
                ax.boxplot([ys], positions=[gi], patch_artist=True,
                           boxprops={"facecolor": color})
                ax.scatter([gi] * len(ys), ys, color="black", s=12, zorder=3)
            else:
                print(f"chart_type {ctype} not in plot template; "
                      f"extend plot.py per SKILL.md rules", file=sys.stderr)
                return 2

    ax.set_title(spec["title"])
    ax.set_xlabel(f"{spec['x_label']} ({spec['x_unit']})"
                  if spec.get("x_unit") not in (None, "", "dimensionless")
                  else spec["x_label"])
    ax.set_ylabel(f"{spec['y_label']} ({spec['y_unit']})"
                  if spec.get("y_unit") not in (None, "", "dimensionless")
                  else spec["y_label"])
    for axis_name, setter, scale_setter in (
            ("x_axis", ax.set_xlim, ax.set_xscale),
            ("y_axis", ax.set_ylim, ax.set_yscale)):
        axis = spec.get(axis_name) or {}
        if axis.get("min") is not None and axis.get("max") is not None:
            try:
                setter(axis["min"], axis["max"])
            except Exception:
                pass
        if axis.get("scale") == "log":
            scale_setter("log")
    ax.grid(True, linewidth=0.4, alpha=0.4)
    handles, _ = ax.get_legend_handles_labels()
    if handles:
        ax.legend(frameon=False, fontsize=9)
    fig.tight_layout()
    fig.savefig(args.out + ".png", dpi=300)
    fig.savefig(args.out + ".pdf")
    print(f"wrote {args.out}.png and {args.out}.pdf")
    return 0


if __name__ == "__main__":
    sys.exit(main())
