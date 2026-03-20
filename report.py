#!/usr/bin/env python3
"""
Generate a comparison report with charts from benchmark results.

Produces:
  - Terminal tables (tabulate)
  - PNG charts (matplotlib) in a charts/ directory
  - An HTML dashboard combining everything

Usage:
    python report.py                    # reads results.json
    python report.py --input my.json
    python report.py --no-charts        # tables only
"""

import argparse
import json
import os
import sys
from datetime import datetime

from tabulate import tabulate

try:
    import matplotlib
    matplotlib.use("Agg")  # headless — no display needed
    import matplotlib.pyplot as plt
    import matplotlib.ticker as ticker
    HAS_MPL = True
except ImportError:
    HAS_MPL = False

# ---------------------------------------------------------------------------
# Colours — DoiT brand-ish palette
# ---------------------------------------------------------------------------
COLOR_DSQL = "#0066FF"
COLOR_AURORA = "#FF6600"
COLOR_CONFLICT = "#CC0000"
COLOR_BG = "#FAFAFA"
COLORS = {"DSQL": COLOR_DSQL, "Aurora-Serverless-v2": COLOR_AURORA}


def load_results(path: str) -> list:
    with open(path) as f:
        return json.load(f)


def print_section(title: str):
    print(f"\n{'='*70}")
    print(f"  {title}")
    print(f"{'='*70}")


# ---------------------------------------------------------------------------
# Terminal tables (kept from original)
# ---------------------------------------------------------------------------

def report_by_test(results: list):
    tests = sorted(set(r["test_name"] for r in results))
    for test_name in tests:
        print_section(f"Test: {test_name}")
        test_results = [r for r in results if r["test_name"] == test_name]
        concurrency_levels = sorted(set(r["concurrency"] for r in test_results))
        headers = [
            "Concurrency", "Target", "TPS", "Avg(ms)", "p50(ms)",
            "p95(ms)", "p99(ms)", "Conflicts%", "Success", "Failed",
        ]
        rows = []
        for c in concurrency_levels:
            for r in sorted(
                [r for r in test_results if r["concurrency"] == c],
                key=lambda r: r["target"],
            ):
                rows.append([
                    c, r["target"], r["tps"], r["avg_latency_ms"],
                    r["p50_latency_ms"], r["p95_latency_ms"], r["p99_latency_ms"],
                    r["conflict_rate_pct"], r["successful_txns"], r["failed_txns"],
                ])
        print(tabulate(rows, headers=headers, tablefmt="grid"))


def report_crossover_analysis(results: list):
    print_section("Crossover Analysis: Where DSQL Overtakes Serverless v2")
    tests = sorted(set(r["test_name"] for r in results))
    targets = set(r["target"] for r in results)
    if len(targets) < 2:
        print("  (Need results from both DSQL and Aurora to show crossover)")
        return
    for test_name in tests:
        print(f"\n  Test: {test_name}")
        test_results = [r for r in results if r["test_name"] == test_name]
        concurrency_levels = sorted(set(r["concurrency"] for r in test_results))
        crossover_found = False
        for c in concurrency_levels:
            dsql = [r for r in test_results if r["concurrency"] == c and "DSQL" in r["target"]]
            aurora = [r for r in test_results if r["concurrency"] == c and "Aurora" in r["target"]]
            if dsql and aurora:
                dsql_tps = dsql[0]["tps"]
                aurora_tps = aurora[0]["tps"]
                winner = "DSQL" if dsql_tps > aurora_tps else "Aurora"
                ratio = dsql_tps / aurora_tps if aurora_tps > 0 else float("inf")
                marker = " <-- CROSSOVER" if winner == "DSQL" and not crossover_found else ""
                if winner == "DSQL":
                    crossover_found = True
                print(
                    f"    concurrency={c:>4}: "
                    f"DSQL={dsql_tps:>10.1f} TPS | "
                    f"Aurora={aurora_tps:>10.1f} TPS | "
                    f"ratio={ratio:>5.2f}x{marker}"
                )
        if not crossover_found:
            print("    No crossover found in tested concurrency range.")


def report_hot_key_analysis(results: list):
    hot_key_results = [r for r in results if r["test_name"] == "hot-key"]
    if not hot_key_results:
        return
    print_section("Hot Key Anti-Pattern Analysis")
    print("  Shared mutable state is an anti-pattern on DSQL.")
    print("  Every transaction updates the same row, causing OCC conflicts.\n")
    dsql_results = sorted(
        [r for r in hot_key_results if "DSQL" in r["target"]],
        key=lambda r: r["concurrency"],
    )
    if dsql_results:
        headers = ["Concurrency", "TPS", "Conflict Rate %", "Success", "Failed"]
        rows = [
            [r["concurrency"], r["tps"], r["conflict_rate_pct"],
             r["successful_txns"], r["failed_txns"]]
            for r in dsql_results
        ]
        print(tabulate(rows, headers=headers, tablefmt="grid"))


# ---------------------------------------------------------------------------
# Chart generation
# ---------------------------------------------------------------------------

def _style_ax(ax, title: str, xlabel: str, ylabel: str):
    ax.set_title(title, fontsize=14, fontweight="bold", pad=12)
    ax.set_xlabel(xlabel, fontsize=11)
    ax.set_ylabel(ylabel, fontsize=11)
    ax.set_facecolor(COLOR_BG)
    ax.grid(True, alpha=0.3, linestyle="--")
    ax.legend(fontsize=10, framealpha=0.9)


def _get_series(results: list, test_name: str, target: str, metric: str):
    """Extract (concurrency_levels, values) for a given test/target/metric."""
    rows = sorted(
        [r for r in results if r["test_name"] == test_name and r["target"] == target],
        key=lambda r: r["concurrency"],
    )
    return [r["concurrency"] for r in rows], [r[metric] for r in rows]


def chart_tps_comparison(results: list, chart_dir: str):
    """One chart per test: TPS vs concurrency, both targets overlaid."""
    tests = sorted(set(r["test_name"] for r in results))
    targets = sorted(set(r["target"] for r in results))

    for test_name in tests:
        fig, ax = plt.subplots(figsize=(10, 6))
        for target in targets:
            xs, ys = _get_series(results, test_name, target, "tps")
            if xs:
                color = COLORS.get(target, "#333333")
                ax.plot(xs, ys, "o-", label=target, color=color, linewidth=2, markersize=8)

        _style_ax(ax, f"Throughput: {test_name}", "Concurrent Clients", "Transactions/sec (TPS)")
        ax.xaxis.set_major_locator(ticker.MaxNLocator(integer=True))

        # Mark crossover point if both targets present
        if len(targets) >= 2:
            _annotate_crossover(ax, results, test_name, targets)

        fig.tight_layout()
        path = os.path.join(chart_dir, f"tps_{test_name}.png")
        fig.savefig(path, dpi=150)
        plt.close(fig)
        print(f"  Chart saved: {path}")


def chart_latency_comparison(results: list, chart_dir: str):
    """p50 and p99 latency vs concurrency for each test."""
    tests = sorted(set(r["test_name"] for r in results))
    targets = sorted(set(r["target"] for r in results))

    for test_name in tests:
        fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14, 6))

        for target in targets:
            color = COLORS.get(target, "#333333")
            xs, p50 = _get_series(results, test_name, target, "p50_latency_ms")
            _, p99 = _get_series(results, test_name, target, "p99_latency_ms")
            if xs:
                ax1.plot(xs, p50, "o-", label=target, color=color, linewidth=2, markersize=7)
                ax2.plot(xs, p99, "s--", label=target, color=color, linewidth=2, markersize=7)

        _style_ax(ax1, f"p50 Latency: {test_name}", "Concurrent Clients", "Latency (ms)")
        _style_ax(ax2, f"p99 Latency: {test_name}", "Concurrent Clients", "Latency (ms)")

        fig.tight_layout()
        path = os.path.join(chart_dir, f"latency_{test_name}.png")
        fig.savefig(path, dpi=150)
        plt.close(fig)
        print(f"  Chart saved: {path}")


def chart_conflict_rate(results: list, chart_dir: str):
    """DSQL conflict rate vs concurrency for hot-key test."""
    hot_key = [r for r in results if r["test_name"] == "hot-key" and "DSQL" in r["target"]]
    if not hot_key:
        return

    hot_key.sort(key=lambda r: r["concurrency"])
    xs = [r["concurrency"] for r in hot_key]
    conflicts = [r["conflict_rate_pct"] for r in hot_key]
    tps = [r["tps"] for r in hot_key]

    fig, ax1 = plt.subplots(figsize=(10, 6))
    ax2 = ax1.twinx()

    ax1.bar(xs, conflicts, width=[max(1, x * 0.15) for x in xs],
            color=COLOR_CONFLICT, alpha=0.6, label="Conflict Rate %")
    ax2.plot(xs, tps, "o-", color=COLOR_DSQL, linewidth=2, markersize=8, label="DSQL TPS")

    ax1.set_xlabel("Concurrent Clients", fontsize=11)
    ax1.set_ylabel("OCC Conflict Rate (%)", fontsize=11, color=COLOR_CONFLICT)
    ax2.set_ylabel("TPS", fontsize=11, color=COLOR_DSQL)
    ax1.set_title("Hot Key Anti-Pattern: DSQL Conflict Rate vs Throughput",
                   fontsize=14, fontweight="bold", pad=12)
    ax1.set_facecolor(COLOR_BG)
    ax1.grid(True, alpha=0.3, linestyle="--")

    lines1, labels1 = ax1.get_legend_handles_labels()
    lines2, labels2 = ax2.get_legend_handles_labels()
    ax1.legend(lines1 + lines2, labels1 + labels2, loc="upper left", fontsize=10)

    fig.tight_layout()
    path = os.path.join(chart_dir, "conflict_hot_key.png")
    fig.savefig(path, dpi=150)
    plt.close(fig)
    print(f"  Chart saved: {path}")


def chart_summary_dashboard(results: list, chart_dir: str):
    """Single summary chart: all 3 tests side by side at max concurrency."""
    tests = sorted(set(r["test_name"] for r in results))
    targets = sorted(set(r["target"] for r in results))
    if len(targets) < 2:
        return

    max_c = max(r["concurrency"] for r in results)
    fig, ax = plt.subplots(figsize=(10, 6))

    x_pos = range(len(tests))
    width = 0.35

    for i, target in enumerate(targets):
        tps_vals = []
        for test in tests:
            rows = [r for r in results
                    if r["test_name"] == test and r["target"] == target and r["concurrency"] == max_c]
            tps_vals.append(rows[0]["tps"] if rows else 0)
        offset = (i - 0.5) * width
        color = COLORS.get(target, "#333333")
        ax.bar([x + offset for x in x_pos], tps_vals, width,
               label=target, color=color, alpha=0.85)

    ax.set_xticks(x_pos)
    ax.set_xticklabels([t.replace("-", "\n") for t in tests], fontsize=10)
    _style_ax(ax, f"TPS Comparison at {max_c} Concurrent Clients",
              "Test Scenario", "Transactions/sec")

    fig.tight_layout()
    path = os.path.join(chart_dir, "summary_dashboard.png")
    fig.savefig(path, dpi=150)
    plt.close(fig)
    print(f"  Chart saved: {path}")


def _annotate_crossover(ax, results, test_name, targets):
    """Add a vertical line and annotation at the crossover point."""
    concurrency_levels = sorted(set(
        r["concurrency"] for r in results if r["test_name"] == test_name
    ))
    prev_winner = None
    for c in concurrency_levels:
        dsql = [r for r in results
                if r["test_name"] == test_name and r["concurrency"] == c and "DSQL" in r["target"]]
        aurora = [r for r in results
                  if r["test_name"] == test_name and r["concurrency"] == c and "Aurora" in r["target"]]
        if dsql and aurora:
            winner = "DSQL" if dsql[0]["tps"] > aurora[0]["tps"] else "Aurora"
            if prev_winner == "Aurora" and winner == "DSQL":
                ax.axvline(x=c, color="#00AA00", linestyle=":", linewidth=2, alpha=0.7)
                ax.annotate("Crossover", xy=(c, dsql[0]["tps"]),
                            xytext=(c + 5, dsql[0]["tps"] * 1.1),
                            fontsize=10, color="#00AA00", fontweight="bold",
                            arrowprops=dict(arrowstyle="->", color="#00AA00"))
                break
            prev_winner = winner


# ---------------------------------------------------------------------------
# HTML dashboard
# ---------------------------------------------------------------------------

def generate_html_dashboard(results: list, chart_dir: str, output_path: str):
    """Generate a self-contained HTML report with embedded charts."""
    import base64

    tests = sorted(set(r["test_name"] for r in results))
    targets = sorted(set(r["target"] for r in results))
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Collect chart images as base64
    chart_files = sorted(f for f in os.listdir(chart_dir) if f.endswith(".png"))
    charts_html = ""
    for cf in chart_files:
        with open(os.path.join(chart_dir, cf), "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        label = cf.replace(".png", "").replace("_", " ").title()
        charts_html += f'<div class="chart"><h3>{label}</h3><img src="data:image/png;base64,{b64}"></div>\n'

    # Build data tables
    tables_html = ""
    for test_name in tests:
        test_results = [r for r in results if r["test_name"] == test_name]
        concurrency_levels = sorted(set(r["concurrency"] for r in test_results))
        rows = ""
        for c in concurrency_levels:
            for r in sorted(
                [r for r in test_results if r["concurrency"] == c],
                key=lambda r: r["target"],
            ):
                rows += f"""<tr>
                    <td>{c}</td><td>{r['target']}</td><td>{r['tps']}</td>
                    <td>{r['avg_latency_ms']}</td><td>{r['p50_latency_ms']}</td>
                    <td>{r['p95_latency_ms']}</td><td>{r['p99_latency_ms']}</td>
                    <td>{r['conflict_rate_pct']}%</td>
                    <td>{r['successful_txns']}</td><td>{r['failed_txns']}</td>
                </tr>"""
        tables_html += f"""
        <h3>{test_name}</h3>
        <table>
            <tr><th>Concurrency</th><th>Target</th><th>TPS</th><th>Avg(ms)</th>
                <th>p50(ms)</th><th>p95(ms)</th><th>p99(ms)</th><th>Conflicts</th>
                <th>Success</th><th>Failed</th></tr>
            {rows}
        </table>"""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>DSQL vs Aurora Serverless v2 — Benchmark Report</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
         max-width: 1200px; margin: 0 auto; padding: 20px; background: #f5f5f5; }}
  h1 {{ color: #1a1a2e; border-bottom: 3px solid #0066FF; padding-bottom: 10px; }}
  h2 {{ color: #333; margin-top: 40px; }}
  h3 {{ color: #555; }}
  .meta {{ color: #888; font-size: 0.9em; margin-bottom: 30px; }}
  .charts {{ display: grid; grid-template-columns: 1fr; gap: 30px; margin: 30px 0; }}
  .chart {{ background: white; border-radius: 8px; padding: 20px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.1); }}
  .chart img {{ width: 100%; height: auto; }}
  table {{ border-collapse: collapse; width: 100%; margin: 15px 0; background: white;
           border-radius: 8px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.1); }}
  th {{ background: #1a1a2e; color: white; padding: 10px 12px; text-align: left; font-size: 0.85em; }}
  td {{ padding: 8px 12px; border-bottom: 1px solid #eee; font-size: 0.85em; }}
  tr:hover td {{ background: #f0f4ff; }}
  .takeaways {{ background: white; border-radius: 8px; padding: 20px; margin-top: 30px;
                box-shadow: 0 2px 8px rgba(0,0,0,0.1); }}
  .takeaways li {{ margin: 8px 0; }}
</style>
</head>
<body>
<h1>Aurora DSQL vs Aurora Serverless v2</h1>
<div class="meta">Benchmark Report — Generated {timestamp}</div>

<h2>Charts</h2>
<div class="charts">{charts_html}</div>

<h2>Raw Data</h2>
{tables_html}

<div class="takeaways">
<h2>Key Takeaways</h2>
<ul>
  <li>DSQL excels with distributed keys at high concurrency (horizontal scaling)</li>
  <li>DSQL struggles with hot keys — OCC conflicts destroy throughput</li>
  <li>Serverless v2 wins at low concurrency / single-client latency</li>
  <li>The crossover point depends on workload shape and key distribution</li>
</ul>
</div>
</body>
</html>"""

    with open(output_path, "w") as f:
        f.write(html)
    print(f"  HTML dashboard saved: {output_path}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Generate benchmark report with charts")
    parser.add_argument("--input", type=str, default="results.json")
    parser.add_argument("--chart-dir", type=str, default="charts")
    parser.add_argument("--no-charts", action="store_true", help="Skip chart generation")
    parser.add_argument("--html", type=str, default="report.html", help="HTML output path")
    args = parser.parse_args()

    try:
        results = load_results(args.input)
    except FileNotFoundError:
        print(f"Error: {args.input} not found. Run benchmark.py first.")
        sys.exit(1)

    print("\n" + "=" * 70)
    print("  AURORA DSQL vs AURORA SERVERLESS v2 — BENCHMARK REPORT")
    print("=" * 70)

    # Terminal tables
    report_by_test(results)
    report_crossover_analysis(results)
    report_hot_key_analysis(results)

    # Charts
    if not args.no_charts:
        if not HAS_MPL:
            print("\n  matplotlib not installed — skipping charts.")
            print("  Install with: pip install matplotlib")
        else:
            os.makedirs(args.chart_dir, exist_ok=True)
            print(f"\nGenerating charts in {args.chart_dir}/...")
            chart_tps_comparison(results, args.chart_dir)
            chart_latency_comparison(results, args.chart_dir)
            chart_conflict_rate(results, args.chart_dir)
            chart_summary_dashboard(results, args.chart_dir)

            # HTML dashboard
            generate_html_dashboard(results, args.chart_dir, args.html)

    print(f"\n{'='*70}")
    print("  Key Takeaways:")
    print("  - DSQL excels with distributed keys at high concurrency")
    print("  - DSQL struggles with hot keys (OCC conflicts)")
    print("  - Serverless v2 wins at low concurrency / single-client latency")
    print("  - The crossover point depends on workload shape and key distribution")
    print(f"{'='*70}\n")


if __name__ == "__main__":
    main()
