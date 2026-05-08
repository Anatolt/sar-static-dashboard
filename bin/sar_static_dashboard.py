#!/usr/bin/env python3
"""
Generate a static HTML dashboard from sysstat/sar data.

The collector runs sadf on each target host and renders plain inline SVG charts.
It intentionally has no runtime service, database, JavaScript dependency, or
third-party Python package requirement.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


DEFAULT_METRICS = ("cpu", "load", "memory", "swap", "disk", "network")
SADF_COMMANDS = {
    "cpu": "-u",
    "load": "-q",
    "memory": "-r",
    "swap": "-S",
    "disk": "-d",
    "network": "-n DEV",
}
PALETTE = ["#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#17becf"]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate a static sysstat dashboard")
    parser.add_argument("--config", default="/etc/sar-static-dashboard/config.json")
    parser.add_argument("--output", default="/var/www/sysstat-dashboard")
    parser.add_argument("--timeout", type=int, default=25)
    return parser.parse_args()


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        config = json.load(fh)
    if not isinstance(config.get("hosts"), list) or not config["hosts"]:
        raise ValueError("config must contain a non-empty hosts list")
    return config


def run_command(command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


def sadf_json(host: dict[str, Any], sar_args: str, timeout: int) -> tuple[dict[str, Any] | None, str | None]:
    remote_cmd = (
        "set -e; "
        "f=$(ls -1 /var/log/sysstat/sa[0-9][0-9] /var/log/sa/sa[0-9][0-9] 2>/dev/null | sort | tail -1); "
        "test -n \"$f\"; "
        f"sadf -j \"$f\" -- {sar_args}"
    )
    if host.get("ssh"):
        command = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={min(timeout, 10)}",
            host["ssh"],
            remote_cmd,
        ]
    else:
        command = ["sh", "-c", remote_cmd]

    try:
        result = run_command(command, timeout)
    except subprocess.TimeoutExpired:
        return None, f"timeout after {timeout}s"

    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        return None, detail or f"exit code {result.returncode}"

    try:
        return json.loads(result.stdout), None
    except json.JSONDecodeError as exc:
        return None, f"invalid sadf json: {exc}"


def host_payload(doc: dict[str, Any]) -> dict[str, Any] | None:
    hosts = doc.get("sysstat", {}).get("hosts", [])
    if not hosts:
        return None
    return hosts[0]


def label_for(stat: dict[str, Any]) -> str:
    ts = stat.get("timestamp", {})
    time = str(ts.get("time", ""))
    return time[:5] if len(time) >= 5 else time


def number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if math.isfinite(out):
        return out
    return None


def push(series: dict[str, list[float | None]], name: str, value: Any) -> None:
    series.setdefault(name, []).append(number(value))


def extract_cpu(stats: list[dict[str, Any]]) -> tuple[list[str], dict[str, list[float | None]]]:
    labels: list[str] = []
    series: dict[str, list[float | None]] = {}
    for stat in stats:
        all_cpu = next((x for x in stat.get("cpu-load", []) if x.get("cpu") == "all"), None)
        if not all_cpu:
            continue
        labels.append(label_for(stat))
        idle = number(all_cpu.get("idle"))
        push(series, "busy %", None if idle is None else 100.0 - idle)
        push(series, "system %", all_cpu.get("system"))
        push(series, "iowait %", all_cpu.get("iowait"))
        if "steal" in all_cpu:
            push(series, "steal %", all_cpu.get("steal"))
    return labels, series


def extract_load(stats: list[dict[str, Any]]) -> tuple[list[str], dict[str, list[float | None]]]:
    labels: list[str] = []
    series: dict[str, list[float | None]] = {}
    for stat in stats:
        queue = stat.get("queue")
        if not queue:
            continue
        labels.append(label_for(stat))
        push(series, "load 1m", queue.get("ldavg-1"))
        push(series, "load 5m", queue.get("ldavg-5"))
        push(series, "load 15m", queue.get("ldavg-15"))
        push(series, "runq", queue.get("runq-sz"))
    return labels, series


def extract_memory(stats: list[dict[str, Any]]) -> tuple[list[str], dict[str, list[float | None]]]:
    labels: list[str] = []
    series: dict[str, list[float | None]] = {}
    for stat in stats:
        mem = stat.get("memory")
        if not mem or "memused-percent" not in mem:
            continue
        labels.append(label_for(stat))
        push(series, "used %", mem.get("memused-percent"))
        push(series, "commit %", mem.get("commit-percent"))
    return labels, series


def extract_swap(stats: list[dict[str, Any]]) -> tuple[list[str], dict[str, list[float | None]]]:
    labels: list[str] = []
    series: dict[str, list[float | None]] = {}
    for stat in stats:
        mem = stat.get("memory")
        if not mem or "swpused-percent" not in mem:
            continue
        labels.append(label_for(stat))
        push(series, "swap used %", mem.get("swpused-percent"))
    return labels, series


def ignore_disk(name: str) -> bool:
    return name.startswith(("loop", "ram", "zram", "fd"))


def extract_disk(stats: list[dict[str, Any]]) -> tuple[list[str], dict[str, list[float | None]]]:
    labels: list[str] = []
    series: dict[str, list[float | None]] = {}
    for stat in stats:
        disks = [d for d in stat.get("disk", []) if not ignore_disk(str(d.get("disk-device", "")))]
        if not disks:
            continue
        labels.append(label_for(stat))
        push(series, "read kB/s", sum(number(d.get("rkB")) or 0 for d in disks))
        push(series, "write kB/s", sum(number(d.get("wkB")) or 0 for d in disks))
        push(series, "max await ms", max((number(d.get("await")) or 0 for d in disks), default=0))
        push(series, "max util %", max((number(d.get("util-percent")) or 0 for d in disks), default=0))
    return labels, series


def ignore_iface(name: str) -> bool:
    ignored_prefixes = ("lo", "docker", "br-", "veth", "virbr", "ifb")
    return name.startswith(ignored_prefixes)


def extract_network(stats: list[dict[str, Any]]) -> tuple[list[str], dict[str, list[float | None]]]:
    labels: list[str] = []
    series: dict[str, list[float | None]] = {}
    for stat in stats:
        devs = stat.get("network", {}).get("net-dev", [])
        devs = [d for d in devs if not ignore_iface(str(d.get("iface", "")))]
        if not devs:
            continue
        labels.append(label_for(stat))
        push(series, "rx kB/s", sum(number(d.get("rxkB")) or 0 for d in devs))
        push(series, "tx kB/s", sum(number(d.get("txkB")) or 0 for d in devs))
    return labels, series


EXTRACTORS = {
    "cpu": extract_cpu,
    "load": extract_load,
    "memory": extract_memory,
    "swap": extract_swap,
    "disk": extract_disk,
    "network": extract_network,
}


def collect_host(host: dict[str, Any], metrics: list[str], timeout: int) -> dict[str, Any]:
    collected: dict[str, Any] = {
        "name": host["name"],
        "ssh": host.get("ssh"),
        "ok": True,
        "errors": [],
        "charts": {},
        "meta": {},
    }
    for metric in metrics:
        doc, error = sadf_json(host, SADF_COMMANDS[metric], timeout)
        if error:
            collected["errors"].append(f"{metric}: {error}")
            continue
        payload = host_payload(doc or {})
        if not payload:
            collected["errors"].append(f"{metric}: no host payload")
            continue
        if not collected["meta"]:
            collected["meta"] = {
                "nodename": payload.get("nodename"),
                "release": payload.get("release"),
                "cpus": payload.get("number-of-cpus"),
                "file_date": payload.get("file-date"),
                "timezone": payload.get("timezone"),
            }
        stats = payload.get("statistics", [])
        labels, series = EXTRACTORS[metric](stats)
        if labels and any(any(v is not None for v in values) for values in series.values()):
            collected["charts"][metric] = {"labels": labels, "series": series}
        else:
            collected["errors"].append(f"{metric}: no usable data")
    if not collected["charts"]:
        collected["ok"] = False
    return collected


def nice_max(values: list[float]) -> float:
    if not values:
        return 1.0
    raw = max(values)
    if raw <= 0:
        return 1.0
    exponent = math.floor(math.log10(raw))
    fraction = raw / (10**exponent)
    if fraction <= 1:
        nice = 1
    elif fraction <= 2:
        nice = 2
    elif fraction <= 5:
        nice = 5
    else:
        nice = 10
    return nice * (10**exponent)


def polyline(points: list[tuple[float, float]]) -> str:
    return " ".join(f"{x:.1f},{y:.1f}" for x, y in points)


def render_svg(labels: list[str], series: dict[str, list[float | None]], title: str) -> str:
    width, height = 760, 230
    left, right, top, bottom = 48, 18, 22, 42
    plot_w = width - left - right
    plot_h = height - top - bottom
    values = [v for vals in series.values() for v in vals if v is not None]
    ymax = nice_max(values)
    count = max((len(v) for v in series.values()), default=len(labels))
    count = max(count, len(labels), 2)

    def x_at(index: int) -> float:
        return left + (plot_w * index / (count - 1))

    def y_at(value: float) -> float:
        return top + plot_h - (plot_h * value / ymax)

    out: list[str] = [
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(title)}">',
        f'<text class="chart-title" x="{left}" y="16">{html.escape(title)}</text>',
    ]
    for step in range(5):
        value = ymax * step / 4
        y = y_at(value)
        out.append(f'<line class="grid" x1="{left}" y1="{y:.1f}" x2="{width-right}" y2="{y:.1f}"/>')
        out.append(f'<text class="axis" x="{left-8}" y="{y+4:.1f}" text-anchor="end">{value:.0f}</text>')
    out.append(f'<line class="axis-line" x1="{left}" y1="{top}" x2="{left}" y2="{top+plot_h}"/>')
    out.append(f'<line class="axis-line" x1="{left}" y1="{top+plot_h}" x2="{width-right}" y2="{top+plot_h}"/>')

    label_indexes = sorted(set([0, count // 4, count // 2, (count * 3) // 4, count - 1]))
    for idx in label_indexes:
        if idx < len(labels):
            out.append(f'<text class="axis" x="{x_at(idx):.1f}" y="{height-18}" text-anchor="middle">{html.escape(labels[idx])}</text>')

    for i, (name, vals) in enumerate(series.items()):
        color = PALETTE[i % len(PALETTE)]
        points = [(x_at(idx), y_at(v)) for idx, v in enumerate(vals) if v is not None]
        if len(points) >= 2:
            out.append(f'<polyline class="line" points="{polyline(points)}" stroke="{color}"/>')
        elif len(points) == 1:
            out.append(f'<circle cx="{points[0][0]:.1f}" cy="{points[0][1]:.1f}" r="2.5" fill="{color}"/>')

    legend_x = left
    legend_y = height - 4
    for i, name in enumerate(series):
        color = PALETTE[i % len(PALETTE)]
        x = legend_x + i * 118
        out.append(f'<circle cx="{x}" cy="{legend_y-4}" r="4" fill="{color}"/>')
        out.append(f'<text class="legend" x="{x+8}" y="{legend_y}">{html.escape(name)}</text>')
    out.append("</svg>")
    return "\n".join(out)


def metric_title(metric: str) -> str:
    return {
        "cpu": "CPU",
        "load": "Load",
        "memory": "Memory",
        "swap": "Swap",
        "disk": "Disk",
        "network": "Network",
    }.get(metric, metric)


def render_host(host: dict[str, Any], metrics: list[str]) -> str:
    meta = host.get("meta") or {}
    status_class = "ok" if host["ok"] and not host["errors"] else "warn" if host["charts"] else "bad"
    bits = [
        '<section class="host">',
        '<div class="host-head">',
        f'<h2>{html.escape(host["name"])}</h2>',
        f'<span class="status {status_class}">{status_class.upper()}</span>',
        "</div>",
        '<div class="meta">',
        html.escape(
            " | ".join(
                str(x)
                for x in [
                    meta.get("nodename"),
                    f'{meta.get("cpus")} CPU' if meta.get("cpus") is not None else None,
                    meta.get("file_date"),
                    meta.get("timezone"),
                ]
                if x
            )
        ),
        "</div>",
    ]
    if host["errors"]:
        bits.append('<details class="errors"><summary>Collection notes</summary><pre>')
        bits.append(html.escape("\n".join(host["errors"])))
        bits.append("</pre></details>")
    bits.append('<div class="charts">')
    for metric in metrics:
        chart = host["charts"].get(metric)
        if not chart:
            continue
        bits.append('<div class="chart-wrap">')
        bits.append(render_svg(chart["labels"], chart["series"], metric_title(metric)))
        bits.append("</div>")
    bits.append("</div></section>")
    return "\n".join(bits)


def render_page(hosts: list[dict[str, Any]], metrics: list[str], title: str) -> str:
    generated = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    ok_count = sum(1 for h in hosts if h["charts"])
    css = """
:root { color-scheme: light; --bg:#f6f7f9; --panel:#ffffff; --ink:#1d252d; --muted:#65717e; --line:#d9e0e7; --good:#16784a; --warn:#a15c00; --bad:#b42318; }
* { box-sizing: border-box; }
body { margin: 0; font: 14px/1.45 system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: var(--bg); color: var(--ink); }
header { padding: 22px 28px 14px; border-bottom: 1px solid var(--line); background: #fff; }
h1 { margin: 0 0 6px; font-size: 24px; font-weight: 700; letter-spacing: 0; }
h2 { margin: 0; font-size: 18px; letter-spacing: 0; }
.summary { color: var(--muted); }
main { max-width: 1580px; margin: 0 auto; padding: 20px; }
.host { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 16px; margin-bottom: 18px; }
.host-head { display: flex; gap: 12px; align-items: center; justify-content: space-between; }
.status { border-radius: 999px; padding: 3px 9px; color: white; font-size: 12px; font-weight: 700; }
.status.ok { background: var(--good); } .status.warn { background: var(--warn); } .status.bad { background: var(--bad); }
.meta { margin-top: 5px; color: var(--muted); min-height: 20px; }
.errors { margin: 10px 0; color: var(--warn); }
.errors pre { white-space: pre-wrap; background: #fff8ed; border: 1px solid #f1d4a7; border-radius: 6px; padding: 10px; overflow: auto; }
.charts { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 14px; margin-top: 12px; }
.chart-wrap { border: 1px solid var(--line); border-radius: 6px; background: #fff; overflow: hidden; }
.chart { width: 100%; display: block; min-height: 210px; }
.grid { stroke: #e7ecf1; stroke-width: 1; }
.axis-line { stroke: #9ba8b4; stroke-width: 1; }
.axis, .legend { fill: #65717e; font-size: 11px; }
.chart-title { fill: #1d252d; font-size: 13px; font-weight: 700; }
.line { fill: none; stroke-width: 2; vector-effect: non-scaling-stroke; }
footer { color: var(--muted); padding: 0 28px 24px; }
@media (max-width: 760px) { main { padding: 12px; } header { padding: 18px 14px 12px; } .charts { grid-template-columns: 1fr; } }
"""
    return "\n".join(
        [
            "<!doctype html>",
            '<html lang="en">',
            "<head>",
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f"<title>{html.escape(title)}</title>",
            f"<style>{css}</style>",
            "</head>",
            "<body>",
            "<header>",
            f"<h1>{html.escape(title)}</h1>",
            f'<div class="summary">Generated {generated}. Hosts with data: {ok_count}/{len(hosts)}. Source: sysstat/sar via sadf.</div>',
            "</header>",
            "<main>",
            "\n".join(render_host(host, metrics) for host in hosts),
            "</main>",
            "<footer>No database and no resident collector; this page is regenerated on a timer.</footer>",
            "</body>",
            "</html>",
        ]
    )


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(path.parent), delete=False) as fh:
        fh.write(content)
        tmp = Path(fh.name)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def main() -> int:
    args = parse_args()
    config = load_config(Path(args.config))
    metrics = config.get("metrics") or list(DEFAULT_METRICS)
    unknown = [m for m in metrics if m not in DEFAULT_METRICS]
    if unknown:
        raise ValueError(f"unknown metrics: {', '.join(unknown)}")

    hosts = []
    for host in config["hosts"]:
        if "name" not in host:
            raise ValueError("each host needs a name")
        hosts.append(collect_host(host, metrics, args.timeout))

    title = config.get("title", "sar static dashboard")
    page = render_page(hosts, metrics, title)
    output = Path(args.output)
    atomic_write(output / "index.html", page)
    atomic_write(
        output / "status.json",
        json.dumps(
            {
                "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "hosts": [{"name": h["name"], "ok": bool(h["charts"]), "errors": h["errors"]} for h in hosts],
            },
            ensure_ascii=True,
            indent=2,
        )
        + "\n",
    )
    return 0 if any(h["charts"] for h in hosts) else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"sar-static-dashboard: {exc}", file=sys.stderr)
        raise SystemExit(1)
