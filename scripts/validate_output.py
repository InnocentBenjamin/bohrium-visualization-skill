#!/usr/bin/env python3
"""Validate a finished /app/output delivery before declaring status.

Usage:
    python3 validate_output.py --output-dir /app/output
    python3 validate_output.py --output-dir /app/output --case /input/case.json
    python3 validate_output.py --output-dir /app/output --case /input/case.json --fix-result
    python3 validate_output.py --self-test

Checks (zero-dependency, stdlib only):
- required files: figure.png, figure.pdf, plot.py, chart_audit.py,
  chart_spec.json, caption.md, audit_report.json, summary_table.md,
  result.json
- result.json carries case_id/status/sources/uncertainty/change_records
  plus every output_contract field from --case (never dropped/renamed)
- figure.png is a real PNG at >=290 dpi (pHYs chunk; 300 dpi nominal)
- audit_report.json has ok: true
- caption.md carries a statistics line (n and mean/SD/median/IQR/r)
- status consistency: complete delivery may claim "ok"; anything missing
  forces "partial" with explicit limits (partial_note.md is written);
  "no_chart" is accepted only with a report instead of a figure.

Exit 0 = complete and status may be ok; 1 = partial/inconsistent.
With --fix-result, result.json status/limits are patched to match reality.
--self-test builds a complete delivery in a temp dir plus negative cases
(dropped result field, audit ok:false, caption without a statistics line,
significance claimed without a named test, 72 dpi PNG); every negative
case must come back partial / exit 1 with partial_note.md written.
"""
import argparse
import contextlib
import io
import json
import os
import struct
import sys
import tempfile
import zlib

REQUIRED_FILES = ["figure.png", "figure.pdf", "plot.py", "chart_audit.py",
                  "chart_spec.json", "caption.md", "audit_report.json",
                  "summary_table.md", "result.json"]
RESULT_FIELDS = ["case_id", "status", "sources", "uncertainty",
                 "change_records"]


def png_dpi(path):
    """(width, height, dpi) from IHDR + pHYs, or None if not a PNG."""
    with open(path, "rb") as f:
        data = f.read(65536)
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    width = height = None
    dpi = None
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        if ctype == b"IHDR" and len(chunk) >= 8:
            width, height = struct.unpack(">II", chunk[:8])
        elif ctype == b"pHYs" and len(chunk) >= 9:
            ppux, _ppuy, unit = struct.unpack(">IIB", chunk[:9])
            if unit == 1 and ppux:
                dpi = ppux * 0.0254
        elif ctype == b"IEND":
            break
        pos += 12 + length
    return width, height, dpi


def contract_fields(case_path):
    if not case_path:
        return []
    with open(case_path, encoding="utf-8") as f:
        case = json.load(f)
    contract = case.get("output_contract") or {}
    if isinstance(contract, dict):
        fields = contract.get("fields") or contract.get("required_fields")
        if isinstance(fields, list):
            return [str(x.get("name", x)) if isinstance(x, dict) else str(x)
                    for x in fields]
        return list(contract.keys())
    if isinstance(contract, list):
        return [str(x.get("name", x)) if isinstance(x, dict) else str(x)
                for x in contract]
    return []


def validate(output_dir, case_path=None):
    checks = {}
    limits = []

    def check(name, ok, limit=None):
        checks[name] = bool(ok)
        if not ok and limit:
            limits.append(limit)

    present = {}
    for name in REQUIRED_FILES:
        path = os.path.join(output_dir, name)
        present[name] = os.path.isfile(path) and os.path.getsize(path) > 0
    result = {}
    result_path = os.path.join(output_dir, "result.json")
    if present["result.json"]:
        try:
            result = json.load(open(result_path, encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            check("result_json_parseable", False, f"result.json unparseable: {e}")
    status = result.get("status")
    if status == "no_chart":
        # honest degradation: report + result, no figure required
        check("no_chart_report_present",
              present["caption.md"] or os.path.isfile(
                  os.path.join(output_dir, "report.md")),
              "status no_chart but no report/caption explaining why")
        for field in RESULT_FIELDS:
            check(f"result_field_{field}", field in result,
                  f"result.json missing field {field!r}")
        # strict identity: False is an int subclass and must never pass
        all_ok = all(v is True for v in checks.values())
        return {"ok": all_ok,
                "status_recommendation": "no_chart" if all_ok else "partial",
                "checks": checks, "limits": limits,
                "missing_files": [n for n, p in present.items() if not p]}

    for name in REQUIRED_FILES:
        check(f"file_{name}", present[name], f"missing required file {name}")
    for field in RESULT_FIELDS:
        check(f"result_field_{field}", field in result,
              f"result.json missing field {field!r}")
    for field in contract_fields(case_path):
        check(f"contract_field_{field}", field in result,
              f"result.json dropped output_contract field {field!r}")
    if present["figure.png"]:
        info = png_dpi(os.path.join(output_dir, "figure.png"))
        if info is None:
            check("figure_png_valid", False, "figure.png is not a valid PNG")
        else:
            width, height, dpi = info
            checks["figure_png_size"] = f"{width}x{height}"
            checks["figure_png_dpi"] = dpi
            check("figure_png_dpi_ok", dpi is not None and dpi >= 290,
                  f"figure.png dpi is {dpi}, need 300 dpi nominal")
    if present["audit_report.json"]:
        try:
            audit = json.load(open(os.path.join(output_dir, "audit_report.json"),
                                   encoding="utf-8"))
            check("audit_ok", audit.get("ok") is True,
                  "audit_report.json is not ok: true "
                  f"(errors: {audit.get('errors')})")
        except (OSError, json.JSONDecodeError) as e:
            check("audit_ok", False, f"audit_report.json unparseable: {e}")
    if present["caption.md"]:
        caption = open(os.path.join(output_dir, "caption.md"),
                       encoding="utf-8", errors="replace").read()
        has_n = "n =" in caption or "n=" in caption or "not_reported" in caption
        has_stat = any(tok in caption for tok in
                       ("mean", "SD", "median", "IQR", "r =", "r="))
        check("caption_statistics_line", has_n and has_stat,
              "caption.md lacks the mandatory statistics line "
              "(n plus mean/SD or median/IQR or r)")
        lowered = caption.lower()
        if ("significant" in lowered or "p <" in lowered or "p<" in lowered) \
                and not any(t in lowered for t in
                            ("t-test", "anova", "mann-whitney", "kruskal",
                             "chi-square", "wilcoxon", "permutation")):
            check("caption_significance_named_test", False,
                  "caption claims significance without naming a test + "
                  "statistic; remove the claim or run and name the test")
    # Strict identity check: False is a subclass of int, so an
    # isinstance(v, (int, float, str)) pass-through would swallow every
    # failed check. Only the informational size/dpi entries are exempt.
    informational = {"figure_png_size", "figure_png_dpi"}
    complete = all(v is True for k, v in checks.items()
                   if k not in informational) and \
        all(checks.get(f"file_{n}") is True for n in REQUIRED_FILES)
    recommendation = "ok" if complete else "partial"
    if status == "ok" and recommendation != "ok":
        limits.append("result.json claims status ok but delivery is "
                      "incomplete; status must be partial with these limits")
    return {"ok": complete and status in ("ok", None),
            "status_recommendation": recommendation,
            "declared_status": status, "checks": checks, "limits": limits,
            "missing_files": [n for n, p in present.items() if not p]}


def _png_bytes(dpi):
    """Minimal valid 1x1 PNG carrying a pHYs chunk at the given dpi."""
    def chunk(ctype, payload):
        return (struct.pack(">I", len(payload)) + ctype + payload
                + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF))
    ppu = round(dpi / 0.0254)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"pHYs", struct.pack(">IIB", ppu, ppu, 1))
            + chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00"))
            + chunk(b"IEND", b""))


def _write_delivery(directory):
    """A complete, honest delivery that validate() must accept."""
    os.makedirs(directory, exist_ok=True)
    files = {
        "figure.pdf": b"%PDF-1.4 self-test\n",
        "plot.py": b"# self-test plot\n",
        "chart_audit.py": b"# self-test audit\n",
        "chart_spec.json": b"{}\n",
        "summary_table.md": b"# Summary\n",
        "caption.md": ("Figure 1. (a) Distribution. n = 10, mean = 1.0, "
                       "SD = 0.5, median = 1.0, IQR = [0.5, 1.5].\n"
                       "No significance test was performed.\n").encode(),
        "audit_report.json": json.dumps({"ok": True, "errors": []}).encode(),
        "result.json": json.dumps({
            "case_id": "self-test", "status": "ok", "sources": ["synthetic"],
            "uncertainty": "none", "change_records": []}).encode(),
        "figure.png": _png_bytes(300),
    }
    for name, content in files.items():
        with open(os.path.join(directory, name), "wb") as f:
            f.write(content)


def self_test():
    """Positive baseline + negative cases. Every negative case must be
    judged partial, exit 1 via main(), and get a partial_note.md."""
    def drop_result_field(d):
        path = os.path.join(d, "result.json")
        result = json.load(open(path, encoding="utf-8"))
        del result["uncertainty"]
        json.dump(result, open(path, "w", encoding="utf-8"))

    def audit_not_ok(d):
        json.dump({"ok": False, "errors": ["planted"]},
                  open(os.path.join(d, "audit_report.json"), "w",
                       encoding="utf-8"))

    def caption_no_statistics(d):
        open(os.path.join(d, "caption.md"), "w", encoding="utf-8").write(
            "Figure 1. A nice chart with no numbers at all.\n")

    def caption_unnamed_significance(d):
        open(os.path.join(d, "caption.md"), "w", encoding="utf-8").write(
            "Figure 1. n = 10, mean = 1.0, SD = 0.5. The difference was "
            "significant (p < 0.05).\n")

    def png_72dpi(d):
        open(os.path.join(d, "figure.png"), "wb").write(_png_bytes(72))

    negatives = [
        ("result_field_dropped", drop_result_field),
        ("audit_ok_false", audit_not_ok),
        ("caption_no_statistics_line", caption_no_statistics),
        ("caption_significance_without_named_test",
         caption_unnamed_significance),
        ("figure_png_72dpi", png_72dpi),
    ]
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        base = os.path.join(tmp, "complete")
        _write_delivery(base)
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            rc = main(["--output-dir", base])
        report = json.loads(buf.getvalue())
        good = rc == 0 and report["ok"] is True \
            and report["status_recommendation"] == "ok" \
            and not os.path.exists(os.path.join(base, "partial_note.md"))
        failures += 0 if good else 1
        print(f"[{'OK ' if good else 'FAIL'}] complete_delivery_accepted: "
              f"rc={rc} recommendation={report['status_recommendation']}")
        for name, mutate in negatives:
            case_dir = os.path.join(tmp, name)
            _write_delivery(case_dir)
            mutate(case_dir)
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                rc = main(["--output-dir", case_dir])
            report = json.loads(buf.getvalue())
            note = os.path.join(case_dir, "partial_note.md")
            good = rc == 1 and report["ok"] is False \
                and report["status_recommendation"] == "partial" \
                and os.path.isfile(note) and os.path.getsize(note) > 0 \
                and bool(report["limits"])
            failures += 0 if good else 1
            print(f"[{'OK ' if good else 'FAIL'}] {name}: rc={rc} "
                  f"recommendation={report['status_recommendation']} "
                  f"partial_note={'yes' if os.path.isfile(note) else 'MISSING'} "
                  f"limits={report['limits'] if not good else len(report['limits'])}")
    total = len(negatives) + 1
    print(f"self-test: {total - failures}/{total} cases behaved as expected")
    return 0 if failures == 0 else 1


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output-dir")
    p.add_argument("--self-test", action="store_true",
                   help="run positive/negative delivery checks and exit")
    p.add_argument("--case", help="case.json for output_contract fields")
    p.add_argument("--fix-result", action="store_true",
                   help="patch result.json status/limits to match reality")
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.output_dir:
        p.error("--output-dir is required (or --self-test)")
    report = validate(args.output_dir, args.case)
    if report["status_recommendation"] == "partial":
        note = os.path.join(args.output_dir, "partial_note.md")
        with open(note, "w", encoding="utf-8") as f:
            f.write("# Partial delivery\n\nThis delivery is incomplete; "
                    "status must be `partial`. Limits:\n\n")
            for limit in report["limits"]:
                f.write(f"- {limit}\n")
        report["partial_note"] = note
        if args.fix_result:
            result_path = os.path.join(args.output_dir, "result.json")
            if os.path.isfile(result_path):
                result = json.load(open(result_path, encoding="utf-8"))
                result["status"] = "partial"
                result["limits"] = report["limits"]
                with open(result_path, "w", encoding="utf-8") as f:
                    json.dump(result, f, ensure_ascii=False, indent=2)
                report["result_patched"] = True
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
