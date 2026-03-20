#!/usr/bin/env python3
"""
TPC-B comparison report: DSQL vs Aurora Serverless v2.

Parses pgbench output files from tpcb_results/ directory and generates
terminal tables, PNG charts, and an HTML dashboard.

Usage:
    python tpcb_report.py
    python tpcb_report.py --results-dir tpcb_results --html tpcb_report.html
"""

import argparse
import base64
import json
import os
import re
import sys
from datetime import datetime

from tabulate import tabulate

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.ticker as ticker
    HAS_MPL = True
except ImportError:
    HAS_MPL = False

# DoiT palette
C_DSQL = "#0066FF"
C_AURORA = "#FF6600"
C_BG = "#FAFAFA"
COLORS = {"DSQL": C_DSQL, "Aurora": C_AURORA}


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# Parse pgbench output files
# ---------------------------------------------------------------------------

def parse_pgbench_file(filepath):
    """Parse a single pgbench output file into a result dict."""
    filename = os.path.basename(filepath)
    # Expected format: TARGET_VARIANT_cN.txt
    m = re.match(r'^(DSQL|Aurora)_([a-z-]+)_c(\d+)\.txt$', filename)
    if not m:
        return None

    target = m.group(1)
    variant = m.group(2)
    concurrency = int(m.group(3))

    with open(filepath, errors="replace") as f:
        content = f.read()

    result = {
        "target": target,
        "variant": variant,
        "concurrency": concurrency,
        "tps": 0.0,
        "latency_avg_ms": 0.0,
        "failed_txns": 0,
        "total_txns": 0,
        "failure_rate_pct": 0.0,
    }

    # TPS (without initial connection time)
    tps_match = re.search(r'tps\s*=\s*([\d.]+)\s*\(without initial connection time\)', content)
    if tps_match:
        result["tps"] = float(tps_match.group(1))

    # Latency average
    lat_match = re.search(r'latency average\s*=\s*([\d.]+)\s*ms', content)
    if lat_match:
        result["latency_avg_ms"] = float(lat_match.group(1))

    # Failed transactions
    failed_match = re.search(r'number of failed transactions:\s*(\d+)\s*\(([\d.]+)%\)', content)
    if failed_match:
        result["failed_txns"] = int(failed_match.group(1))
        result["failure_rate_pct"] = float(failed_match.group(2))

    # Total transactions processed
    total_match = re.search(r'number of transactions actually processed:\s*(\d+)', content)
    if total_match:
        result["total_txns"] = int(total_match.group(1))

    # Initial connection time
    conn_match = re.search(r'initial connection time\s*=\s*([\d.]+)\s*ms', content)
    if conn_match:
        result["conn_time_ms"] = float(conn_match.group(1))

    return result


def load_results(results_dir):
    """Load all pgbench result files from directory."""
    results = []
    if not os.path.isdir(results_dir):
        return results
    for f in sorted(os.listdir(results_dir)):
        if f.endswith(".txt"):
            r = parse_pgbench_file(os.path.join(results_dir, f))
            if r:
                results.append(r)
    return results


# ---------------------------------------------------------------------------
# Terminal tables
# ---------------------------------------------------------------------------

def print_tables(results):
    variants = sorted(set(r["variant"] for r in results))
    for v in variants:
        log(f"\n{'='*70}")
        log(f"  Variant: {v}")
        log(f"{'='*70}")
        vr = [r for r in results if r["variant"] == v]
        cs = sorted(set(r["concurrency"] for r in vr))
        headers = ["c", "Target", "TPS", "Avg Latency(ms)", "Failed", "Failure%", "Total Txns"]
        rows = []
        for c in cs:
            for r in sorted(
                [r for r in vr if r["concurrency"] == c],
                key=lambda r: r["target"],
            ):
                rows.append([
                    c, r["target"], f"{r['tps']:.1f}",
                    f"{r['latency_avg_ms']:.1f}",
                    r["failed_txns"], f"{r['failure_rate_pct']:.1f}%",
                    r["total_txns"],
                ])
        log(tabulate(rows, headers=headers, tablefmt="grid"))


def _find_crossover(results, variant):
    """Return (crossover_c, prev_c, dsql_tps, aurora_tps) or None."""
    vr = [r for r in results if r["variant"] == variant]
    cs = sorted(set(r["concurrency"] for r in vr))
    prev_winner = None
    prev_c = None
    for c in cs:
        dsql = [r for r in vr if r["concurrency"] == c and r["target"] == "DSQL"]
        aurora = [r for r in vr if r["concurrency"] == c and r["target"] == "Aurora"]
        if dsql and aurora:
            d, a = dsql[0]["tps"], aurora[0]["tps"]
            winner = "DSQL" if d > a else "Aurora"
            if prev_winner == "Aurora" and winner == "DSQL":
                return {"crossover_c": c, "prev_c": prev_c,
                        "dsql_tps": d, "aurora_tps": a}
            prev_winner = winner
            prev_c = c
    return None


def _scaling_efficiency(results, variant, target):
    """Return list of (concurrency, tps, tps_per_client, scale_factor) dicts."""
    rows = sorted(
        [r for r in results if r["variant"] == variant and r["target"] == target],
        key=lambda r: r["concurrency"],
    )
    if not rows:
        return []
    base_tps = rows[0]["tps"]
    out = []
    for r in rows:
        c = r["concurrency"]
        tps = r["tps"]
        out.append({
            "concurrency": c,
            "tps": tps,
            "tps_per_client": tps / c if c > 0 else 0,
            "scale_factor": tps / base_tps if base_tps > 0 else 0,
        })
    return out


def print_crossover(results):
    log(f"\n{'='*70}")
    log("  Crossover Analysis: Where DSQL Outperforms Aurora")
    log(f"{'='*70}")
    targets = set(r["target"] for r in results)
    if len(targets) < 2:
        log("  Need both DSQL and Aurora results.")
        return

    variants = sorted(set(r["variant"] for r in results))
    for v in variants:
        log(f"\n  Variant: {v}")
        vr = [r for r in results if r["variant"] == v]
        cs = sorted(set(r["concurrency"] for r in vr))
        crossover = _find_crossover(results, v)
        for c in cs:
            dsql = [r for r in vr if r["concurrency"] == c and r["target"] == "DSQL"]
            aurora = [r for r in vr if r["concurrency"] == c and r["target"] == "Aurora"]
            if dsql and aurora:
                d = dsql[0]["tps"]
                a = aurora[0]["tps"]
                ratio = d / a if a > 0 else float("inf")
                winner = "DSQL" if d > a else "Aurora"
                marker = ""
                if crossover and c == crossover["crossover_c"]:
                    marker = " ◀ CROSSOVER"
                log(f"    c={c:>5}: DSQL={d:>10.1f} | Aurora={a:>10.1f} | "
                    f"ratio={ratio:.2f}x | winner={winner}{marker}")
        if crossover:
            log(f"\n    ➜ DSQL overtakes Aurora between c={crossover['prev_c']} and c={crossover['crossover_c']}")
        else:
            log("    ➜ No crossover found in tested concurrency range.")


def print_scaling(results):
    log(f"\n{'='*70}")
    log("  Scaling Efficiency")
    log(f"{'='*70}")
    variants = sorted(set(r["variant"] for r in results))
    targets = sorted(set(r["target"] for r in results))
    for v in variants:
        log(f"\n  Variant: {v}")
        headers = ["c", "Target", "TPS", "TPS/client", "Scale Factor"]
        rows = []
        for t in targets:
            for s in _scaling_efficiency(results, v, t):
                rows.append([
                    s["concurrency"], t, f"{s['tps']:.1f}",
                    f"{s['tps_per_client']:.2f}", f"{s['scale_factor']:.2f}x",
                ])
        log(tabulate(rows, headers=headers, tablefmt="grid"))


# ---------------------------------------------------------------------------
# Charts — organised around three stories:
#   1. Anti-pattern: standard TPC-B shows DSQL fails on hot keys
#   2. Crossover:    fixed TPC-B shows where DSQL overtakes Aurora
#   3. Scaling:      how each target scales relative to baseline
# ---------------------------------------------------------------------------

def _style(ax, title, xlabel, ylabel, title_size=15):
    ax.set_title(title, fontsize=title_size, fontweight="bold", pad=12)
    ax.set_xlabel(xlabel, fontsize=11, labelpad=8)
    ax.set_ylabel(ylabel, fontsize=11, labelpad=8)
    ax.set_facecolor("#FEFEFE")
    ax.grid(True, alpha=0.25, linestyle="--", color="#ccc")
    ax.legend(fontsize=10, framealpha=0.95, edgecolor="#ddd")
    ax.tick_params(labelsize=10)
    for spine in ax.spines.values():
        spine.set_color("#ddd")


def _series(results, variant, target, metric):
    rows = sorted(
        [r for r in results if r["variant"] == variant and r["target"] == target],
        key=lambda r: r["concurrency"],
    )
    return [r["concurrency"] for r in rows], [r[metric] for r in rows]


def _log_x(ax):
    ax.set_xscale("log")
    ax.xaxis.set_major_formatter(ticker.ScalarFormatter())
    ax.xaxis.set_minor_formatter(ticker.NullFormatter())


def _annotate_points(ax, xs, ys, color, fmt="{:.0f}", offset=(0, 10)):
    """Add value labels above data points."""
    for x, y in zip(xs, ys):
        if y > 0:
            ax.annotate(fmt.format(y), (x, y), textcoords="offset points",
                        xytext=offset, ha="center", fontsize=8, color=color,
                        fontweight="600")


def chart_antipattern(results, chart_dir):
    """
    STORY 1: Standard TPC-B is an anti-pattern for DSQL.
    Side-by-side bar chart: TPS + Failure Rate at highest tested concurrency.
    """
    std_results = [r for r in results if r["variant"] == "standard"]
    if not std_results:
        return

    # Find highest concurrency tested for standard
    max_c = max(r["concurrency"] for r in std_results)
    dsql = [r for r in std_results if r["target"] == "DSQL" and r["concurrency"] == max_c]
    aurora = [r for r in std_results if r["target"] == "Aurora" and r["concurrency"] == max_c]

    if not dsql or not aurora:
        return

    d, a = dsql[0], aurora[0]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 5))
    fig.suptitle(f"Standard TPC-B at c={max_c}: Hot Key Anti-Pattern",
                 fontsize=16, fontweight="bold", y=1.02)

    # Left: TPS comparison
    x = [0, 1]
    tps_vals = [d["tps"], a["tps"]]
    colors = [C_DSQL, C_AURORA]
    bars1 = ax1.bar(x, tps_vals, color=colors, width=0.6, edgecolor="white", linewidth=2)
    ax1.set_xticks(x)
    ax1.set_xticklabels(["DSQL", "Aurora"], fontsize=12, fontweight="600")
    ax1.set_ylabel("Transactions per Second", fontsize=11)
    ax1.set_title("TPS (higher is better)", fontsize=13, fontweight="600", pad=10)
    ax1.set_facecolor("#FEFEFE")
    ax1.grid(axis="y", alpha=0.25, linestyle="--")
    # Add value labels
    for bar, val in zip(bars1, tps_vals):
        ax1.annotate(f"{val:.0f}", (bar.get_x() + bar.get_width()/2, bar.get_height()),
                     ha="center", va="bottom", fontsize=14, fontweight="bold")

    # Right: Failure rate comparison
    fail_vals = [d["failure_rate_pct"], a["failure_rate_pct"]]
    bars2 = ax2.bar(x, fail_vals, color=colors, width=0.6, edgecolor="white", linewidth=2)
    ax2.set_xticks(x)
    ax2.set_xticklabels(["DSQL", "Aurora"], fontsize=12, fontweight="600")
    ax2.set_ylabel("Failure Rate (%)", fontsize=11)
    ax2.set_title("OCC Conflicts (lower is better)", fontsize=13, fontweight="600", pad=10)
    ax2.set_facecolor("#FEFEFE")
    ax2.grid(axis="y", alpha=0.25, linestyle="--")
    ax2.set_ylim(0, 105)
    # Add value labels
    for bar, val in zip(bars2, fail_vals):
        label = f"{val:.1f}%" if val < 100 else f"{val:.0f}%"
        ax2.annotate(label, (bar.get_x() + bar.get_width()/2, bar.get_height()),
                     ha="center", va="bottom", fontsize=14, fontweight="bold")

    # Add callout
    fig.text(0.5, -0.06,
             "⚠️  Standard TPC-B updates a single branch row — guaranteed hot key at scale=1.\n"
             "DSQL's OCC detects conflicts and aborts transactions. Aurora's locking handles it.",
             ha="center", fontsize=11, style="italic", color="#666",
             bbox=dict(boxstyle="round,pad=0.5", facecolor="#fff8e1", edgecolor="#ffcc80"))

    fig.tight_layout()
    fig.savefig(os.path.join(chart_dir, "1_antipattern.png"), dpi=150,
                bbox_inches="tight", pad_inches=0.3)
    plt.close(fig)
    log("  Chart: 1_antipattern.png")


def chart_crossover(results, chart_dir):
    """
    STORY 2: Fixed TPC-B — DSQL scales and overtakes Aurora.
    Line chart with crossover point clearly annotated.
    """
    # Only chart 'fixed' variant (the main scaling story)
    fixed_results = [r for r in results if r["variant"] == "fixed"]
    if not fixed_results:
        return

    targets = sorted(set(r["target"] for r in fixed_results))
    if len(targets) < 2:
        return

    fig, ax = plt.subplots(figsize=(12, 7))

    # Plot both targets
    for t in targets:
        xs, ys = _series(results, "fixed", t, "tps")
        if xs:
            ax.plot(xs, ys, "o-", label=t, color=COLORS.get(t, "#333"),
                    linewidth=3, markersize=10, markeredgecolor="white",
                    markeredgewidth=2)
            _annotate_points(ax, xs, ys, COLORS.get(t, "#333"), fmt="{:.0f}",
                             offset=(0, 12))

    # Find and mark crossover
    crossover = _find_crossover(results, "fixed")
    if crossover:
        cx = crossover["crossover_c"]
        cy = crossover["dsql_tps"]

        # Vertical line at crossover
        ax.axvline(x=cx, color="#e74c3c", linestyle="--", alpha=0.7, linewidth=2)

        # Annotation with arrow
        ax.annotate(
            f"CROSSOVER\nDSQL overtakes Aurora\nat c={cx}",
            xy=(cx, cy), xytext=(cx * 0.25, cy * 0.85),
            fontsize=12, fontweight="bold", color="#e74c3c",
            ha="center",
            arrowprops=dict(arrowstyle="-|>", color="#e74c3c", lw=2,
                            connectionstyle="arc3,rad=-0.2"),
            bbox=dict(boxstyle="round,pad=0.6", facecolor="white",
                      edgecolor="#e74c3c", linewidth=2, alpha=0.95),
        )

        # Shade winner regions
        vr = [r for r in results if r["variant"] == "fixed"]
        cs = sorted(set(r["concurrency"] for r in vr))
        for i in range(len(cs) - 1):
            c = cs[i]
            dsql_r = [r for r in vr if r["concurrency"] == c and r["target"] == "DSQL"]
            aurora_r = [r for r in vr if r["concurrency"] == c and r["target"] == "Aurora"]
            if dsql_r and aurora_r:
                winner_color = C_DSQL if dsql_r[0]["tps"] > aurora_r[0]["tps"] else C_AURORA
                ax.axvspan(cs[i], cs[i + 1], alpha=0.08, color=winner_color)

    _style(ax, "Fixed TPC-B: Where DSQL Scales Past Aurora",
           "Concurrent Clients", "Transactions per Second (TPS)", title_size=16)

    # Use log scale if range is large
    max_c = max(r["concurrency"] for r in fixed_results)
    if max_c > 20:
        _log_x(ax)

    # Add explanatory text
    fig.text(0.5, -0.04,
             "Fixed TPC-B removes hot-key updates (branch/teller). "
             "DSQL scales horizontally; Aurora hits single-node ceiling.",
             ha="center", fontsize=11, style="italic", color="#666")

    fig.tight_layout()
    fig.savefig(os.path.join(chart_dir, "2_crossover.png"), dpi=150,
                bbox_inches="tight", pad_inches=0.2)
    plt.close(fig)
    log("  Chart: 2_crossover.png")


def chart_scaling(results, chart_dir):
    """
    STORY 3: Scaling comparison — how each target scales on fixed TPC-B.
    Left: absolute TPS. Right: scale factor vs c=1 baseline.
    """
    fixed_results = [r for r in results if r["variant"] == "fixed"]
    if not fixed_results:
        return

    targets = sorted(set(r["target"] for r in fixed_results))
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(16, 7))
    fig.suptitle("Scaling Comparison: Fixed TPC-B",
                 fontsize=16, fontweight="bold", y=1.02)

    # Left: absolute TPS
    for t in targets:
        eff = _scaling_efficiency(results, "fixed", t)
        if eff:
            xs = [e["concurrency"] for e in eff]
            ys = [e["tps"] for e in eff]
            ax1.plot(xs, ys, "o-", label=t, color=COLORS.get(t, "#333"),
                     linewidth=3, markersize=9, markeredgecolor="white",
                     markeredgewidth=1.5)

    # Ideal linear reference
    cs = sorted(set(r["concurrency"] for r in fixed_results))
    base_vals = [r["tps"] for r in fixed_results if r["concurrency"] == cs[0]]
    base_tps = min(base_vals) if base_vals else 0
    if base_tps > 0 and len(cs) > 1:
        ideal = [base_tps * c / cs[0] for c in cs]
        ax1.plot(cs, ideal, "--", color="#999", alpha=0.4, linewidth=1.5,
                 label="Ideal linear scaling")

    _style(ax1, "Absolute TPS", "Concurrent Clients", "TPS")
    if max(cs) > 20:
        _log_x(ax1)
        ax1.set_yscale("log")
        ax1.yaxis.set_major_formatter(ticker.ScalarFormatter())

    # Right: scale factor
    for t in targets:
        eff = _scaling_efficiency(results, "fixed", t)
        if eff:
            xs = [e["concurrency"] for e in eff]
            ys = [e["scale_factor"] for e in eff]
            ax2.plot(xs, ys, "s-", label=t, color=COLORS.get(t, "#333"),
                     linewidth=3, markersize=9, markeredgecolor="white",
                     markeredgewidth=1.5)
            # Label the last point with the scale factor
            if ys:
                ax2.annotate(f"{ys[-1]:.0f}x", (xs[-1], ys[-1]),
                             textcoords="offset points", xytext=(12, 0),
                             fontsize=11, fontweight="bold",
                             color=COLORS.get(t, "#333"))

    if len(cs) > 1:
        ideal_sf = [c / cs[0] for c in cs]
        ax2.plot(cs, ideal_sf, "--", color="#999", alpha=0.4, linewidth=1.5,
                 label="Ideal linear scaling")

    _style(ax2, "Scale Factor (vs c=1 baseline)", "Concurrent Clients",
           "Scale Factor")
    if max(cs) > 20:
        _log_x(ax2)
        ax2.set_yscale("log")
        ax2.yaxis.set_major_formatter(ticker.ScalarFormatter())

    fig.text(0.5, -0.04,
             "DSQL approaches linear scaling on distributed workloads. "
             "Aurora plateaus as it hits single-node resource limits.",
             ha="center", fontsize=11, style="italic", color="#666")

    fig.tight_layout()
    fig.savefig(os.path.join(chart_dir, "3_scaling.png"), dpi=150,
                bbox_inches="tight", pad_inches=0.2)
    plt.close(fig)
    log("  Chart: 3_scaling.png")


# ---------------------------------------------------------------------------
# HTML dashboard
# ---------------------------------------------------------------------------

def generate_html(results, chart_dir, output_path):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    variants = sorted(set(r["variant"] for r in results))
    targets = sorted(set(r["target"] for r in results))

    # Embed charts by story order
    chart_order = ["1_antipattern.png", "2_crossover.png", "3_scaling.png"]
    chart_titles = {
        "1_antipattern.png": "1. The Anti-Pattern: Standard TPC-B Breaks DSQL",
        "2_crossover.png": "2. Remove Hot Keys → DSQL Scales Past Aurora",
        "3_scaling.png": "3. Scaling Comparison: Near-Linear vs Plateau",
    }
    charts_html = ""
    for cf in chart_order:
        path = os.path.join(chart_dir, cf)
        if not os.path.exists(path):
            continue
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        title = chart_titles.get(cf, cf.replace(".png", ""))
        charts_html += (
            f'<div class="chart"><h3>{title}</h3>'
            f'<img src="data:image/png;base64,{b64}"></div>\n'
        )

    # Crossover analysis HTML
    crossover_html = ""
    if len(targets) >= 2:
        crossover_html = '<h2>Crossover Analysis</h2>\n'
        crossover_html += '<p>Where DSQL outperforms Aurora Serverless v2 as concurrency increases.</p>\n'
        for v in variants:
            crossover = _find_crossover(results, v)
            vr = [r for r in results if r["variant"] == v]
            cs = sorted(set(r["concurrency"] for r in vr))
            rows = ""
            for c in cs:
                dsql = [r for r in vr if r["concurrency"] == c and r["target"] == "DSQL"]
                aurora = [r for r in vr if r["concurrency"] == c and r["target"] == "Aurora"]
                if dsql and aurora:
                    d, a = dsql[0]["tps"], aurora[0]["tps"]
                    ratio = d / a if a > 0 else 0
                    winner = "DSQL" if d > a else "Aurora"
                    is_crossover = crossover and c == crossover["crossover_c"]
                    row_class = ' class="crossover-row"' if is_crossover else ""
                    badge = ' <span class="badge-crossover">◀ CROSSOVER</span>' if is_crossover else ""
                    rows += f"""<tr{row_class}>
                        <td>{c}</td><td>{d:.1f}</td><td>{a:.1f}</td>
                        <td>{ratio:.2f}x</td><td>{winner}{badge}</td>
                    </tr>"""
            summary = ""
            if crossover:
                summary = (f'<p class="crossover-note">➜ DSQL overtakes Aurora between '
                           f'c={crossover["prev_c"]} and c={crossover["crossover_c"]}</p>')
            else:
                summary = '<p class="crossover-note">➜ No crossover in tested range</p>'
            crossover_html += f"""
            <h3>{v}</h3>
            <table>
                <tr><th>c</th><th>DSQL TPS</th><th>Aurora TPS</th>
                    <th>Ratio (DSQL/Aurora)</th><th>Winner</th></tr>
                {rows}
            </table>
            {summary}"""

    # Scaling analysis HTML
    scaling_html = '<h2>Scaling Comparison</h2>\n'
    scaling_html += '<p>How each target scales TPS as concurrency increases, relative to c=1 baseline.</p>\n'
    for v in variants:
        rows = ""
        for t in targets:
            eff = _scaling_efficiency(results, v, t)
            for s in eff:
                rows += f"""<tr>
                    <td>{s['concurrency']}</td><td>{t}</td>
                    <td>{s['tps']:.1f}</td><td>{s['tps_per_client']:.2f}</td>
                    <td>{s['scale_factor']:.2f}x</td>
                </tr>"""
        scaling_html += f"""
        <h3>{v}</h3>
        <table>
            <tr><th>c</th><th>Target</th><th>TPS</th>
                <th>TPS/Client</th><th>Scale Factor</th></tr>
            {rows}
        </table>"""

    # Data tables
    tables_html = ""
    for v in variants:
        vr = [r for r in results if r["variant"] == v]
        cs = sorted(set(r["concurrency"] for r in vr))
        rows = ""
        for c in cs:
            for r in sorted(
                [r for r in vr if r["concurrency"] == c],
                key=lambda r: r["target"],
            ):
                rows += f"""<tr>
                    <td>{c}</td><td>{r['target']}</td><td>{r['tps']:.1f}</td>
                    <td>{r['latency_avg_ms']:.1f}</td>
                    <td>{r['failure_rate_pct']:.1f}%</td>
                    <td>{r['failed_txns']}</td><td>{r['total_txns']}</td>
                </tr>"""
        tables_html += f"""
        <h3>{v}</h3>
        <table>
            <tr><th>c</th><th>Target</th><th>TPS</th><th>Avg Latency(ms)</th>
                <th>Failure%</th><th>Failed</th><th>Total</th></tr>
            {rows}
        </table>"""

    marc_html = ""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>TPC-B: DSQL vs Aurora Serverless v2</title>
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
  .crossover-row td {{ background: #e8f5e9; font-weight: bold; }}
  .badge-crossover {{ background: #e74c3c; color: white; padding: 2px 8px;
                      border-radius: 4px; font-size: 0.8em; margin-left: 8px; }}
  .crossover-note {{ font-weight: bold; color: #2e7d32; margin: 10px 0; font-size: 1.05em; }}
  .reference {{ background: #fff8e1; border-radius: 8px; padding: 20px; margin: 30px 0;
                box-shadow: 0 2px 8px rgba(0,0,0,0.1); border-left: 4px solid #FF9800; }}
  .takeaways {{ background: white; border-radius: 8px; padding: 20px; margin-top: 30px;
                box-shadow: 0 2px 8px rgba(0,0,0,0.1); }}
  .takeaways li {{ margin: 8px 0; }}
</style>
</head>
<body>
<h1>TPC-B: Aurora DSQL vs Aurora Serverless v2</h1>
<div class="meta">
    Generated: {timestamp} | Using pgbench<br>
    Replicating <a href="https://marc-bowes.com/dsql-tpcb.html">Marc Bowes: DSQL sucks at TPC-B</a>
</div>

{marc_html}

{crossover_html}

{scaling_html}

<h2>Charts</h2>
<div class="charts">{charts_html}</div>

<h2>Raw Data</h2>
{tables_html}

<div class="takeaways">
<h2>Key Takeaways</h2>
<ul>
  <li>Standard TPC-B is an anti-pattern for DSQL: hot branch/teller rows cause OCC conflicts</li>
  <li>At c=1, DSQL latency is ~17ms per txn (network + 5 storage reads + commit)</li>
  <li>At c=100 standard: ~99% failure rate due to single-branch contention</li>
  <li>Fixed variant (no aggregates) removes the hot key problem — DSQL scales horizontally</li>
  <li>DSQL auto-scales: at c=1000, TPS increases while latency rises (system reconfiguring)</li>
  <li>Aurora Serverless v2 handles standard TPC-B better at low concurrency (single-node advantage)</li>
  <li>The crossover point shows where DSQL's horizontal scaling overtakes Aurora's single-node performance</li>
  <li>Scale factor analysis reveals DSQL approaches linear scaling on the fixed variant</li>
</ul>
</div>
</body>
</html>"""

    with open(output_path, "w") as f:
        f.write(html)
    log(f"  HTML report: {output_path}")


# ---------------------------------------------------------------------------
# Also save parsed results as JSON for programmatic use
# ---------------------------------------------------------------------------

def save_json(results, path):
    with open(path, "w") as f:
        json.dump(results, f, indent=2)
    log(f"  JSON: {path}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="TPC-B comparison report")
    parser.add_argument("--results-dir", default="tpcb_results")
    parser.add_argument("--chart-dir", default="tpcb_charts")
    parser.add_argument("--html", default="tpcb_report.html")
    parser.add_argument("--no-charts", action="store_true")
    args = parser.parse_args()

    results = load_results(args.results_dir)
    if not results:
        log(f"Error: no result files found in {args.results_dir}/")
        log("Run tpcb_benchmark.sh first.")
        sys.exit(1)

    log(f"\n{'='*70}")
    log("  TPC-B: DSQL vs AURORA SERVERLESS v2 — REPORT")
    log(f"  Parsed {len(results)} result files from {args.results_dir}/")
    log(f"{'='*70}")

    print_tables(results)
    print_crossover(results)
    print_scaling(results)

    # Save as JSON too
    save_json(results, args.results_dir + "/parsed_results.json")

    if not args.no_charts:
        if not HAS_MPL:
            log("\n  matplotlib not installed — skipping charts.")
        else:
            os.makedirs(args.chart_dir, exist_ok=True)
            log(f"\nGenerating charts in {args.chart_dir}/...")
            chart_antipattern(results, args.chart_dir)
            chart_crossover(results, args.chart_dir)
            chart_scaling(results, args.chart_dir)
            generate_html(results, args.chart_dir, args.html)

    log("\nDone.")


if __name__ == "__main__":
    main()
