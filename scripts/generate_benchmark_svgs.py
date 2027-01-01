#!/usr/bin/env python3
"""Deterministically generate dark & light hook-overhead SVG charts from saved benchmark JSON.

Reads ``benchmarks/results/hooks_benchmark.json`` (never invents or rounds away source data)
and writes ``site/assets/benchmark-dark.svg`` and ``site/assets/benchmark-light.svg``.

Pass ``--check`` in CI to assert committed SVGs match the JSON byte-for-byte.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

ROOT = Path(__file__).resolve().parent.parent
BENCH_JSON = ROOT / "benchmarks" / "results" / "hooks_benchmark.json"
OUT_DARK = ROOT / "site" / "assets" / "benchmark-dark.svg"
OUT_LIGHT = ROOT / "site" / "assets" / "benchmark-light.svg"


def _fmt_bytes(n: int) -> str:
    return f"{n:,} B"


def _render_svg(data: dict, *, theme: str) -> str:
    env = data["environment"]
    s_clean = data["summary"]["clean_file_200_attempts"]
    s_flagged = data["summary"]["flagged_file_200_attempts"]
    lat = data["summary"]["median_latency_ms"]

    version = str(env["wisemem_version"])
    recorded_at = str(data["recorded_at"])[:10]

    clean_risk = int(s_clean["risk_only_text_bytes"])
    clean_all = int(s_clean["capped_all_mode_text_bytes"])
    clean_why = int(s_clean["standalone_why_text_bytes"])
    clean_red_all = float(s_clean["byte_reduction_vs_capped_all_pct"])

    flag_risk = int(s_flagged["risk_only_text_bytes"])
    flag_all = int(s_flagged["capped_all_mode_text_bytes"])
    flag_why = int(s_flagged["standalone_why_text_bytes"])
    flag_red_all = float(s_flagged["byte_reduction_vs_capped_all_pct"])
    flag_red_why = float(s_flagged["byte_reduction_vs_standalone_why_pct"])

    inproc_ms = float(lat["store_200_flagged_pre_edit_in_process"])
    subproc_ms = float(lat["store_200_flagged_pre_edit_subprocess"])

    if theme == "dark":
        bg = "#0b1120"
        card = "#111827"
        border = "#1f2937"
        fg = "#f8fafc"
        muted = "#94a3b8"
        bar_bg = "#1e293b"
        accent_green = "#10b981"
        accent_amber = "#f59e0b"
        accent_slate = "#64748b"
        pill_bg = "#064e3b"
        pill_fg = "#6ee7b7"
    else:
        bg = "#fcfbf8"
        card = "#f6f3ec"
        border = "#d5ccbc"
        fg = "#161513"
        muted = "#5d574c"
        bar_bg = "#e8e1d4"
        accent_green = "#156b4e"
        accent_amber = "#8f4e0a"
        accent_slate = "#6c665b"
        pill_bg = "#e3f2ec"
        pill_fg = "#156b4e"

    max_bytes = max(clean_all, clean_why, flag_all, flag_why, 1)
    bar_x = 270
    bar_max_w = 430

    def bw(val: int) -> float:
        if val <= 0:
            return 4.0
        return max(6.0, round((val / max_bytes) * bar_max_w, 1))

    rows = [
        ("Clean file · risk-only (default)", clean_risk, accent_green, f"-{clean_red_all:.2f}%"),
        ("Clean file · pre-edit --mode all", clean_all, accent_slate, "capped 4k"),
        ("Clean file · standalone wisemem why", clean_why, accent_slate, "uncapped"),
        ("Flagged file · risk-only (default)", flag_risk, accent_green, f"-{flag_red_all:.2f}% vs all · -{flag_red_why:.2f}% vs why"),
        ("Flagged file · pre-edit --mode all", flag_all, accent_amber, "capped 4k"),
        ("Flagged file · standalone wisemem why", flag_why, accent_amber, "uncapped"),
    ]

    width = 860
    height = 398

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="title desc">',
        f'  <title id="title">Wise Memory v{xml_escape(version)} Hook Stdout Byte Overhead (200-Attempt Store)</title>',
        f'  <desc id="desc">Risk-only pre-edit hooks emit {clean_risk} B on clean files (-{clean_red_all:.2f}%) and {flag_risk} B on flagged files (-{flag_red_all:.2f}% vs capped all-mode {flag_all} B; -{flag_red_why:.2f}% vs standalone why {flag_why} B).</desc>',
        f'  <rect width="{width}" height="{height}" rx="12" fill="{bg}" stroke="{border}" stroke-width="1"/>',
        f'  <text x="28" y="38" fill="{fg}" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif" font-size="18" font-weight="700">Risk-Only Hook Stdout Overhead (200-Attempt Store)</text>',
        f'  <text x="28" y="58" fill="{muted}" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif" font-size="12">Exact UTF-8 stdout bytes emitted by pre-edit vs. capped --mode all and standalone wisemem why (v{xml_escape(version)}, {xml_escape(recorded_at)})</text>',
        f'  <rect x="652" y="20" width="180" height="28" rx="14" fill="{pill_bg}"/>',
        f'  <text x="742" y="38" text-anchor="middle" fill="{pill_fg}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace" font-size="12" font-weight="700">-{flag_red_why:.2f}% vs why · 0 B clean</text>',
        f'  <rect x="20" y="74" width="{width - 40}" height="248" rx="8" fill="{card}" stroke="{border}" stroke-width="1"/>',
    ]

    y0 = 104
    step = 38
    for idx, (label, val, color, tag) in enumerate(rows):
        y = y0 + idx * step
        if idx == 3:
            lines.append(f'  <line x1="34" y1="{y - 20}" x2="{width - 34}" y2="{y - 20}" stroke="{border}" stroke-dasharray="4 4"/>')
        w = bw(val)
        font_weight = "600" if idx in (0, 3) else "400"
        tag_fill = pill_fg if theme == "dark" else accent_green
        lines.append(
            f'  <text x="36" y="{y + 5}" fill="{fg}" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif" font-size="12.5" font-weight="{font_weight}">{xml_escape(label)}</text>'
        )
        lines.append(
            f'  <rect x="{bar_x}" y="{y - 10}" width="{bar_max_w}" height="20" rx="4" fill="{bar_bg}"/>'
        )
        lines.append(
            f'  <rect x="{bar_x}" y="{y - 10}" width="{w}" height="20" rx="4" fill="{color}"/>'
        )
        val_txt = _fmt_bytes(val)
        lines.append(
            f'  <text x="{bar_x + bar_max_w + 12}" y="{y + 4}" fill="{fg}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace" font-size="12" font-weight="700">{xml_escape(val_txt)}</text>'
        )
        if idx in (0, 3):
            lines.append(
                f'  <text x="{bar_x + w + 8}" y="{y + 4}" fill="{tag_fill}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace" font-size="11" font-weight="700">{xml_escape(tag)}</text>'
            )
        else:
            lines.append(
                f'  <text x="{width - 34}" y="{y + 4}" text-anchor="end" fill="{muted}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace" font-size="10.5">{xml_escape(tag)}</text>'
            )

    footer_line_1 = "Source: benchmarks/results/hooks_benchmark.json (n=50 in-process / n=15 subprocess)."
    footer_line_2 = (
        f"Flagged risk-only median latency: {inproc_ms:.2f} ms in-process / {subproc_ms:.2f} ms subprocess "
        "(byte reduction, not a latency speedup)."
    )
    gemini_empty = "{}\\n"
    footer_line_3 = (
        f"Silent stdout: 0 B in text / Claude / Codex hooks; 3 B ({gemini_empty}, 0 context chars) in Gemini JSON hooks."
    )
    lines.append(
        f'  <text x="28" y="346" fill="{muted}" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif" font-size="11">{xml_escape(footer_line_1)}</text>'
    )
    lines.append(
        f'  <text x="28" y="364" fill="{muted}" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif" font-size="11">{xml_escape(footer_line_2)}</text>'
    )
    lines.append(
        f'  <text x="28" y="382" fill="{muted}" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif" font-size="10.5">{xml_escape(footer_line_3)}</text>'
    )
    lines.append("</svg>\n")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate dark & light hook benchmark SVGs from saved JSON.")
    parser.add_argument("--check", action="store_true", help="Verify committed SVGs match generated output.")
    args = parser.parse_args(argv)

    data = json.loads(BENCH_JSON.read_text(encoding="utf-8"))
    dark_svg = _render_svg(data, theme="dark")
    light_svg = _render_svg(data, theme="light")

    if args.check:
        mismatches = []
        for path, expected in ((OUT_DARK, dark_svg), (OUT_LIGHT, light_svg)):
            if not path.exists() or path.read_text(encoding="utf-8") != expected:
                mismatches.append(str(path.relative_to(ROOT)))
        if mismatches:
            print(f"Benchmark SVGs out of date: {', '.join(mismatches)}", file=sys.stderr)
            return 1
        print("Benchmark SVGs match benchmarks/results/hooks_benchmark.json.")
        return 0

    OUT_DARK.parent.mkdir(parents=True, exist_ok=True)
    OUT_DARK.write_text(dark_svg, encoding="utf-8")
    OUT_LIGHT.write_text(light_svg, encoding="utf-8")
    print(f"Wrote {OUT_DARK.relative_to(ROOT)} and {OUT_LIGHT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
