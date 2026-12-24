---
name: research-data-visualization
description: Turn unknown-schema research tabular data (CSV/TSV/JSON/Excel) into publication-grade, auditable charts. Use when asked to plot, chart, visualize, or make figures from research data, choose a chart type, or check a chart against its source data. Produces chart spec JSON, plotting code, PNG/PDF/SVG output, caption, and a machine-checked audit report. Never invents data, units, sample sizes, or significance.
---

# Research Data Visualization Skill

> **Execution contract first**: input `/input/case.json` + `/input/task.md`;
> work in `/app/work`; deliver to `/app/output` with `result.json` =
> all original output_contract fields + `case_id` + status/sources/
> uncertainty/change records; figure files `figure.png` (300 dpi) +
> `figure.pdf`, code `plot.py`, spec `chart_spec.json`, caption
> `caption.md`, audit `audit_report.json`. Full contract at the end of
> this file; if anything conflicts, the Harbor contract wins.

Goal: given unfamiliar research data plus a stated purpose, deliver a chart
whose every number can be recomputed from the source data, with the chart
type chosen by explicit rules (not taste) and verified by script before
delivery.

## Hard rules (never break)

1. **No invented numbers.** Every plotted value must come from the source
   data verbatim. Never fabricate data points, units, sample sizes (n),
   error bars, p-values, or significance stars. If n or error type is not in
   the source/notes, write `not_reported` in the caption draft.
2. **No misleading axes.** Bar charts start at 0. Any truncated axis needs
   an explicit axis break + `truncated_axis_justification` in the spec.
   Log scales, normalization, smoothing, and binning must be declared in
   the axis label or caption.
3. **No silent data changes.** Missing values, outliers, unit conversions,
   and row filtering are declared in the spec (`missing_value_policy`) and
   the change log. Default policy is `error` (stop and report), never
   silent dropping.
4. **Audit before delivery.** Run `scripts/chart_audit.py` on the final
   data + spec. If it reports errors, fix the chart/spec — never edit the
   audit to pass, never deliver with known errors unexplained.
5. **Degrade, don't crash.** Empty/unusable data ⇒ deliver a short report
   stating what was received and why no chart was produced, with
   `status: "no_chart"` in `result.json`. Never return nothing.

## Input contract

Accept any of (detect by extension/content, in this order):
CSV / TSV / TXT (delimited), JSON / JSONL (array of records), Excel
(.xlsx/.xls, first sheet unless named). Long and wide tables both supported.
Read at most 200,000 rows; if truncated, record it in the change log.

Required to proceed: at least one numeric column and one x/category column,
plus a purpose statement. If the purpose is missing, infer the most
conservative descriptive chart (distribution or trend) and state the
assumption in the caption draft — do not ask blocking questions when a
safe default exists.

Profile the data first and record: row/column counts, column types
(numeric / categorical / datetime), missing counts per column, numeric
ranges, duplicate rows, and units declared in headers like `mass (mg)`.

## Output contract

Deliver all of:
- `chart_spec.json` — machine-readable spec (schema below).
- Plotting code (Python + matplotlib) that regenerates the figure from the
  source data file alone.
- Figure files: PNG (300 dpi) and, when the toolchain allows, PDF/SVG.
- `caption.md` — self-contained caption: what is plotted, axis meanings
  with units, error-bar type and n (or `not_reported`), missing/outlier
  handling, any transform (log/normalization/binning).
- `audit_report.json` — output of `scripts/chart_audit.py` (must be
  `ok: true`, or errors explicitly explained in the caption/report).
- `result.json` — all original output_contract fields verbatim, plus
  `case_id`, `status` (`ok | no_chart | partial`), `chart_type`,
  `files[]`, `audit_ok`, `assumptions[]`, `warnings[]`, `sources[]`
  (evidence/source locations), `uncertainty`, and `change_records[]`.
  Never drop or rename an output_contract field; if a field cannot be
  filled, keep it and state why in `uncertainty`.

## Chart selection decision table

Apply top to bottom; first matching row wins. Thresholds are defaults —
deviate only with a written reason in the spec (`chart_choice_reason`).

| Condition | Chart | Notes |
|---|---|---|
| 0 usable numeric columns or 0 rows | none | `status: no_chart` report |
| x datetime/ordered numeric, y numeric, ≥3 points | line + markers | markers always when points ≤ 50 |
| x numeric, y numeric, no ordering meaning | scatter | add fit line only if requested; report R²/n if shown |
| x categorical (≤12 levels), y numeric, replicates per level | box + jittered raw points | never mean-bar alone when n ≤ 30 per group |
| x categorical (≤12 levels), y numeric, one value per level | bar (y from 0) | value labels on bars |
| x categorical >12 levels | horizontal bar, sorted | or top-12 + "other" only if declared |
| single numeric column, distribution asked | histogram | bin rule: Freedman–Diaconis; declare bin width |
| two categorical / matrix values | heatmap | perceptually uniform colormap (viridis/cividis), colorbar with unit |
| proportions of a whole, ≤5 parts | stacked bar (100%) | pie charts are banned |
| two y-scales requested | two panels sharing x | dual-axis charts are banned |

Banned by default: pie/donut, dual y-axis, rainbow/jet colormap, 3D charts,
connecting categorical points with lines, mean-only bars hiding small-n
distributions, truncated bar axes without justification.

## Chart spec schema (chart_spec.json)

```json
{
  "chart_type": "bar|line|scatter|box|histogram|heatmap",
  "title": "non-empty",
  "x_label": "non-empty", "x_unit": "unit or 'dimensionless'",
  "y_label": "non-empty", "y_unit": "unit or 'dimensionless'",
  "x_axis": {"min": 0, "max": 10, "scale": "linear|log"},
  "y_axis": {"min": 0, "max": 100, "scale": "linear|log"},
  "missing_value_policy": "error|drop|keep_gap|impute_mean|impute_median",
  "error_bars": {"present": true, "type": "sd|se|ci95|range", "column": "..."},
  "truncated_axis_justification": "only when a bar axis is truncated",
  "chart_choice_reason": "which decision-table row fired",
  "series": [{"name": "...", "x_column": "...", "y_column": "...",
              "values": [/* declared y values, must match source exactly */],
              "categories": [/* for categorical x, must match source */]}]
}
```

Axis ranges must cover the full data range (no clipped points). Units in
the spec must match units declared in data headers (e.g. `yield (%)` ⇒
`y_unit: "%"`); a mismatch is an audit error, not a warning.

## Workflow

1. **Profile** the data (see Input contract). If unusable → `no_chart` path.
2. **Choose** chart type via the decision table; record the row that fired.
3. **Write the spec** before plotting. Declare units, axis ranges covering
   the data, missing-value policy, error bars (only from real columns).
4. **Plot** with matplotlib: colorblind-safe palette (Okabe–Ito / Wong),
   redundant encoding (line style + marker) for multi-series, axis labels
   as `Quantity (unit)`, font ≥ 8 pt at final size, no chart junk
   (no background shading, no rainbow, legend must not cover data).
   Chinese labels: set a CJK-capable font fallback and
   `axes.unicode_minus = False`; verify no tofu boxes in the render.
5. **Audit**: `python3 scripts/chart_audit.py --data <data> --spec chart_spec.json`.
   Fix every error at the source (spec or data handling), re-run until
   `ok: true`. Keep the final report as `audit_report.json`.
6. **Visual QA**: open/render the PNG and check: labels readable, ticks not
   overlapping, legend clear of data, error bars visible, no clipped
   points, grayscale distinguishability for multi-series.
7. **Package**: figure files + spec + code + caption + audit report +
   `result.json`. State assumptions and anything `not_reported`.

## Exception handling

| Situation | Action |
|---|---|
| Empty file / header only | `no_chart` report; audit must fail it, not pass |
| Missing values present | policy `error` ⇒ stop and report rows; `drop`/`keep_gap` only when purpose allows, always logged |
| Non-numeric in numeric column | report row numbers; never coerce silently (no stripping `%`/commas without logging) |
| Outliers | plot them; axis must cover them or use declared log/broken axis with justification; never delete silently |
| Unit conflict header vs spec | audit error; fix spec to header unit or convert data with logged factor |
| >200,000 rows | read first 200,000, log truncation, prefer aggregation declared in caption |
| Unknown schema / mixed types | fall back to profiling report + safest descriptive chart; state assumptions |

## Minimal example

Input `examples/example_data.csv` (temperature vs conversion with SD column)
→ spec `examples/example_spec.json` (line chart, error bars sd, y 0–100 %)
→ audit passes (`ok: true`, 16 checks) → plot:

```python
import csv, json
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

spec = json.load(open("examples/example_spec.json", encoding="utf-8"))
rows = list(csv.DictReader(open("examples/example_data.csv", encoding="utf-8")))
x = [float(r["temperature (°C)"]) for r in rows]
y = [float(r["conversion (%)"]) for r in rows]
sd = [float(r["conversion_sd (%)"]) for r in rows]

plt.rcParams["axes.unicode_minus"] = False
fig, ax = plt.subplots(figsize=(6, 4.5))
ax.errorbar(x, y, yerr=sd, marker="o", capsize=3, label="catalyst A")
ax.set_xlabel("Temperature (°C)")
ax.set_ylabel("Conversion (%)")
ax.set_title(spec["title"])
ax.set_xlim(spec["x_axis"]["min"], spec["x_axis"]["max"])
ax.set_ylim(spec["y_axis"]["min"], spec["y_axis"]["max"])
ax.legend(frameon=False)
fig.tight_layout()
fig.savefig("figure.png", dpi=300)
fig.savefig("figure.pdf")
```

Verify first: `python3 scripts/chart_audit.py --data examples/example_data.csv --spec examples/example_spec.json`
and `python3 scripts/chart_audit.py --self-test` (17 positive/negative cases).

## Pre-delivery checklist

- [ ] Chart type matches a decision-table row; reason recorded
- [ ] Every plotted value recomputes from source data (audit `ok: true`)
- [ ] Title, axis labels, units present and consistent with headers
- [ ] Axis ranges cover all points; bar axis starts at 0 or justified
- [ ] Missing/outlier handling declared and logged
- [ ] Error bars from real data; type + n in caption or `not_reported`
- [ ] No invented units/n/significance anywhere
- [ ] Colorblind-safe + grayscale distinguishable; legend clear of data
- [ ] PNG 300 dpi (+ PDF/SVG when possible); visual QA done
- [ ] caption.md, audit_report.json, result.json all present

## Harbor execution contract (this challenge, verified from task page)

Challenge: 科研数据可视化 (difficulty 1), 3 fixed cases run A/B against a
baseline agent without the Skill. The evaluator installs this Skill under
`/skills/weekly-skill` and runs the official DeepSeek Harness per case.

- Input: `/input/case.json` + `/input/task.md`. Read both first; the
  `output_contract` in case.json defines required result fields.
- Work directory: `/app/work`. Final results: `/app/output`, including
  `result.json` containing **all original output_contract fields plus
  `case_id`**. Never drop or rename contract fields; add extra fields only
  in addition.
- `result.json` must honestly carry: status, sources/evidence locations,
  uncertainty, and change records (what was cleaned/transformed and why).
  Partial results must identify their limits explicitly.
- Editable outputs (code, spec, tables) must also be rendered as PDF/PNG
  previews in `/app/output`.
- Budget: 64 model requests, 900 s, 16384 tokens/response, 3 cases x 3
  repetitions. Be deterministic and economical: profile once, decide by
  rule, plot once, audit once, fix only audit errors. No exploratory loops.
- Skill resources: at most 50 UTF-8 text files, 500 KB each, 2 MB total,
  no symlinks, no credentials.

### The three fixed datasets

Concrete (UCI, 1030 rows), Iris (150 rows, bezdek variant), Wine
(178 rows), delivered as full snapshots plus a real SQLite database.
Design for these table shapes, but verify everything from the case's own
data dictionary / field semantics / constraints — do not hard-code assumed
column meanings:

1. Read the data dictionary first; record field semantics, units, and
   constraints (e.g. non-negative ages/strengths, class labels) before
   plotting. Flag constraint violations in the quality log, never silently
   "fix" source values.
2. Preserve: original values snapshot (hash + row count), the rules applied,
   results, chart + plotting code, and quality checks. Every transformation
   goes in the change log with before/after counts.
3. Dataset-specific traps to check explicitly:
   - Concrete: skewed ingredient distributions, zero-inflation in admixture
     columns, age as discrete levels (treat as categorical/ordinal, not
     continuous line), target in MPa.
   - Iris (bezdek variant): known duplicate/erroneous rows in this variant;
     report duplicates found, do not deduplicate silently; class balance
     check (expect ~50/50/50, verify, don't assume).
   - Wine: 13 features on wildly different scales; any shared axis or
     heatmap requires declared standardization; class labels are cultivars,
     not ordered quantities.
4. SQLite input: list tables, read schema, and audit the extracted table
   with `scripts/chart_audit.py` (it accepts .db/.sqlite directly).

### Five breakthrough directions (scoring focus)

1. **Chart choice**: recommend by data type + purpose, and state why the
   obvious alternatives are rejected (e.g. unordered categories ⇒ no pie;
   time series ⇒ no grouped bars).
2. **Encoding**: prefer position/length over angle/area; too many
   categories ⇒ facet or horizontal sorted bars; scale differences ⇒
   standardize (declared) or facet, never dual axis; log transform only
   for strictly positive skewed data, declared on the axis.
3. **Annotation & caption**: axis titles, units, legend, error-bar
   definition (SD/SE/CI), significance, sample size n, statistical method;
   caption must be readable standalone.
4. **Readability**: font sizes, whitespace, light grid, colorblind-safe and
   grayscale-distinguishable palette, panel labels (a/b/c), readable at
   single-column width (~85 mm).
5. **Publication export**: vector (PDF/SVG) or ≥300 dpi PNG, embedded
   fonts, Chinese/symbol glyphs verified (no tofu), column-width matched,
   minimum line width / font size respected.

Typical failures to actively prevent: chart/data mismatch, truncated
baseline, log axis read as linear, color/grayscale indistinguishability,
category overload in one panel, missing units/legend, undefined error bars,
low-resolution or garbled-font export, non-reproducible process.

### Scoring map (100 + 5 GitHub)

- Actual effect 40 (completion 15, correctness 15, defects 5, verifiability
  5): real figure + plotting code + caption; numbers/axes/units/legend/
  significance/colorbar consistent with source; independently re-runnable.
- Usage gain 25 (quality 15, efficiency 5, verifiable gain 5): decision
  table + audit script make the with-Skill run measurably better/faster.
- Innovation gain 15 (new capability 5, method 5, evidence 5): chart
  recommendation with rejection reasons, consistency audit, export spec,
  color-vision check, auto caption.
- Reliability 10 (flexibility 3, stability 4, exceptions 3): wide/long
  tables, Chinese column names, datetimes, scale differences, missing/
  outliers/duplicates, small n, category overload, export/font failures.
- Ecosystem 10 (docs 3, reusability 4, sharing 3): this file, README,
  examples, GitHub link in GITHUB_URL.txt.
