from __future__ import annotations

import datetime as dt
import html
import json
import os
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .engine import CaseResult, ExecutionStats


def _get_git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    return "no-git"


def _ensure_reports_dir(base_dir: str | Path = "./reports") -> Path:
    p = Path(base_dir)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _generate_report_name() -> str:
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    commit = _get_git_commit()
    return f"{ts}_{commit}"


def archive_path(base_dir: str | Path = "./reports") -> Path:
    reports_dir = _ensure_reports_dir(base_dir)
    name = _generate_report_name()
    return reports_dir / name


def _content_type_label(ct: str) -> str:
    if not ct:
        return ""
    if "json" in ct:
        return "JSON"
    if "form-urlencoded" in ct:
        return "Form"
    if "multipart" in ct:
        return "Multipart"
    return ct


def _sanitize_body_for_display(body: Any, content_type: str = "") -> Any:
    if body is None:
        return None
    if "multipart" in content_type.lower() and isinstance(body, dict):
        sanitized = {}
        for k, v in body.items():
            if isinstance(v, str) and (v.startswith("file://") or (Path(v).exists() and Path(v).is_file())):
                p = Path(v[7:] if v.startswith("file://") else v)
                sanitized[k] = f"<file: {p.name}>"
            else:
                sanitized[k] = v
        return sanitized
    return body


def print_console_table(stats: ExecutionStats) -> None:
    from rich.console import Console
    from rich.table import Table
    from rich.text import Text

    console = Console()
    table = Table(
        title=f"API 测试结果 ({stats.duration:.2f}s)",
        show_lines=False,
        header_style="bold cyan",
    )
    table.add_column("状态", style="bold", width=10)
    table.add_column("用例ID", width=20)
    table.add_column("名称", width=30)
    table.add_column("方法", width=8, justify="center")
    table.add_column("状态码", justify="center", width=8)
    table.add_column("耗时(ms)", justify="right", width=10)
    table.add_column("断言", justify="center", width=10)
    table.add_column("对比", width=10)

    status_style = {
        "passed": "green",
        "failed": "bold red",
        "error": "bold magenta",
        "pending": "yellow",
    }
    compare_style = {
        "regressed": "bold red",
        "fixed": "bold green",
        "new": "bold blue",
        "changed": "bold yellow",
        "unchanged": "dim",
        None: "",
    }
    status_label = {
        "passed": "PASS",
        "failed": "FAIL",
        "error": "ERR",
        "pending": "PEND",
    }
    compare_label = {
        "regressed": "回归",
        "fixed": "修复",
        "new": "新增",
        "changed": "变更",
        "unchanged": "未变",
    }

    for r in stats.results:
        style = status_style.get(r.status, "white")
        cmp_style = compare_style.get(r.compared_status, "")
        cmp_label = compare_label.get(r.compared_status, "")
        assert_text = f"[green]{r.passed}[/green]/[red]{r.failed}[/red]" if r.failed else f"[green]{r.passed}[/green]"
        elapsed = Text(f"{r.elapsed_ms:.0f}")
        if r.warning:
            elapsed.stylize("bold yellow")
        row = [
            Text(status_label.get(r.status, r.status.upper()), style=style),
            r.case_id,
            r.case_name,
            r.method,
            str(r.status_code or "-"),
            elapsed,
            assert_text,
            Text(cmp_label, style=cmp_style) if cmp_label else "",
        ]
        table.add_row(*row)

    console.print(table)

    summary = Table(title="汇总", show_header=False, show_lines=False)
    summary.add_column("指标", style="bold")
    summary.add_column("值", justify="right")
    summary.add_row("总用例数", str(stats.total))
    summary.add_row("通过", f"[green]{stats.passed}[/green]")
    summary.add_row("失败", f"[red]{stats.failed}[/red]")
    summary.add_row("错误", f"[magenta]{stats.errored}[/magenta]")
    summary.add_row("通过率", f"{stats.pass_rate * 100:.1f}%")
    summary.add_row("总耗时", f"{stats.duration:.2f}s")
    console.print(summary)

    for r in stats.results:
        if r.status in ("failed", "error"):
            console.print()
            ct_label = _content_type_label(r.request_content_type)
            ct_display = f"  请求体类型: [cyan]{ct_label}[/cyan]" if ct_label else ""
            console.print(f"[bold red] 失败详情: {r.case_name} ({r.case_id}) [/bold red]")
            console.print(f"  URL: {r.method} {r.url}")
            if r.status_code:
                console.print(f"  状态码: {r.status_code}")
            if ct_display:
                console.print(ct_display)
            if r.request_params:
                console.print(f"  Query参数: {json.dumps(r.request_params, ensure_ascii=False)}")
            if r.request_headers:
                console.print(f"  请求Headers: {json.dumps(r.request_headers, ensure_ascii=False, default=str)}")
            if r.error_message:
                console.print(f"  [bold magenta]错误:[/bold magenta] {r.error_message}")
            if r.request_body is not None:
                display_body = _sanitize_body_for_display(r.request_body, r.request_content_type)
                console.print("  请求体:")
                try:
                    console.print_json(json.dumps(display_body, ensure_ascii=False))
                except Exception:
                    console.print(f"    {display_body}")
            if r.response_body is not None:
                console.print("  响应体:")
                try:
                    console.print_json(json.dumps(r.response_body, ensure_ascii=False))
                except Exception:
                    console.print(f"    {r.response_body}")
            if r.response_headers:
                console.print(f"  响应Headers: {json.dumps(r.response_headers, ensure_ascii=False, default=str)}")
            for a in r.assertion_results:
                if not a.passed:
                    console.print(
                        f"    [red]✗[/red] {a.message} | 期望: {a.expected} | 实际: {a.actual}"
                    )
            if r.warning:
                console.print(f"  [bold yellow]⚠ 警告:[/bold yellow] {r.warning}")


def _html_diff(expected: Any, actual: Any) -> tuple[str, str]:
    def fmt(v: Any) -> str:
        if v is None:
            return '<span class="null">null</span>'
        try:
            return html.escape(json.dumps(v, ensure_ascii=False, indent=2))
        except Exception:
            return html.escape(str(v))

    return fmt(expected), fmt(actual)


def _to_json_str(v: Any) -> str:
    if v is None:
        return ""
    try:
        return json.dumps(v, ensure_ascii=False, indent=2)
    except Exception:
        return str(v)


def render_html(stats: ExecutionStats, output_path: str | Path) -> Path:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    template_dir = Path(__file__).parent / "templates"
    env = Environment(
        loader=FileSystemLoader(str(template_dir)),
        autoescape=select_autoescape(["html"]),
    )
    env.filters["tojson_str"] = _to_json_str
    env.filters["html_diff"] = _html_diff
    env.filters["ct_label"] = _content_type_label
    env.filters["sanitize_body"] = lambda v, ct="": _sanitize_body_for_display(v, ct)
    template = env.get_template("report.html")

    failed_cases = [r for r in stats.results if r.status in ("failed", "error")]
    passed_cases = [r for r in stats.results if r.status == "passed"]
    warnings = [r for r in stats.results if r.warning]
    regressed = [r for r in stats.results if r.compared_status == "regressed"]
    fixed = [r for r in stats.results if r.compared_status == "fixed"]

    chart_data = {
        "passed": stats.passed,
        "failed": stats.failed,
        "errored": stats.errored,
        "by_case": [
            {
                "id": r.case_id,
                "name": r.case_name[:40],
                "elapsed_ms": round(r.elapsed_ms, 1),
            }
            for r in stats.results
            if r.elapsed_ms > 0
        ],
    }

    html_content = template.render(
        stats=stats,
        failed_cases=failed_cases,
        passed_cases=passed_cases,
        warnings=warnings,
        regressed=regressed,
        fixed=fixed,
        chart_data=json.dumps(chart_data, ensure_ascii=False),
        generated_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    out.write_text(html_content, encoding="utf-8")
    return out


def render_junit_xml(stats: ExecutionStats, output_path: str | Path) -> Path:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    testsuite = ET.Element(
        "testsuite",
        {
            "name": "apitest",
            "tests": str(stats.total),
            "failures": str(stats.failed),
            "errors": str(stats.errored),
            "skipped": str(stats.skipped),
            "time": f"{stats.duration:.3f}",
            "timestamp": dt.datetime.fromtimestamp(stats.start_time).isoformat() if stats.start_time else dt.datetime.now().isoformat(),
        },
    )

    for r in stats.results:
        tc = ET.SubElement(
            testsuite,
            "testcase",
            {
                "classname": r.case_id,
                "name": r.case_name,
                "time": f"{r.elapsed_ms / 1000:.3f}",
            },
        )
        if r.status == "failed":
            failure = ET.SubElement(tc, "failure", {"type": "AssertionError", "message": f"{r.method} {r.url} -> {r.status_code}"})
            detail_parts: list[str] = []
            detail_parts.append(f"请求: {r.method} {r.url}")
            detail_parts.append(f"状态码: {r.status_code}")
            if r.request_content_type:
                detail_parts.append(f"请求体类型: {r.request_content_type}")
            if r.request_params:
                detail_parts.append(f"Query参数: {_to_json_str(r.request_params)}")
            if r.request_headers:
                detail_parts.append(f"请求Headers: {_to_json_str(r.request_headers)}")
            display_body = _sanitize_body_for_display(r.request_body, r.request_content_type)
            if display_body is not None:
                detail_parts.append(f"请求体:\n{_to_json_str(display_body)}")
            if r.response_body is not None:
                detail_parts.append(f"响应体:\n{_to_json_str(r.response_body)}")
            if r.response_headers:
                detail_parts.append(f"响应Headers: {_to_json_str(r.response_headers)}")
            detail_parts.append("")
            detail_parts.append("失败断言:")
            for a in r.assertion_results:
                if not a.passed:
                    detail_parts.append(f"  ✗ {a.message} (期望: {a.expected}, 实际: {a.actual})")
            failure.text = "\n".join(detail_parts)
        elif r.status == "error":
            err = ET.SubElement(tc, "error", {"type": "ExecutionError", "message": r.error_message})
            ctx_parts: list[str] = []
            ctx_parts.append(f"请求: {r.method} {r.url}")
            if r.request_content_type:
                ctx_parts.append(f"请求体类型: {r.request_content_type}")
            if r.request_params:
                ctx_parts.append(f"Query参数: {_to_json_str(r.request_params)}")
            if r.request_headers:
                ctx_parts.append(f"请求Headers: {_to_json_str(r.request_headers)}")
            display_body = _sanitize_body_for_display(r.request_body, r.request_content_type)
            if display_body is not None:
                ctx_parts.append(f"请求体:\n{_to_json_str(display_body)}")
            ctx_parts.append("")
            ctx_parts.append(f"错误信息: {r.error_message}")
            err.text = "\n".join(ctx_parts)

    tree = ET.ElementTree(testsuite)
    ET.indent(tree, space="  ")
    tree.write(out, encoding="utf-8", xml_declaration=True)
    return out


def render_markdown(stats: ExecutionStats, output_path: str | Path) -> Path:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    lines: list[str] = []
    lines.append("# API 自动化测试报告")
    lines.append("")
    lines.append(f"生成时间: {dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"总耗时: {stats.duration:.2f}s")
    lines.append("")
    lines.append("## 汇总")
    lines.append("")
    lines.append("| 指标 | 数值 |")
    lines.append("| --- | --- |")
    lines.append(f"| 总用例数 | {stats.total} |")
    lines.append(f"| 通过 | ✅ {stats.passed} |")
    lines.append(f"| 失败 | ❌ {stats.failed} |")
    lines.append(f"| 错误 | ⚠️ {stats.errored} |")
    lines.append(f"| 通过率 | {stats.pass_rate * 100:.1f}% |")
    lines.append("")
    lines.append("## 用例结果")
    lines.append("")
    lines.append("| 状态 | 用例 | 方法 | URL | 状态码 | 耗时(ms) |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    status_emoji = {"passed": "✅", "failed": "❌", "error": "⚠️", "pending": "⏳"}
    for r in stats.results:
        emoji = status_emoji.get(r.status, "❓")
        lines.append(
            f"| {emoji} | {r.case_name} ({r.case_id}) | {r.method} | {r.url} | {r.status_code or '-'} | {r.elapsed_ms:.0f} |"
        )

    failed = [r for r in stats.results if r.status in ("failed", "error")]
    if failed:
        lines.append("")
        lines.append("## 失败详情")
        for r in failed:
            ct_label = _content_type_label(r.request_content_type)
            lines.append("")
            lines.append(f"### ❌ {r.case_name}")
            lines.append("")
            lines.append(f"- 用例ID: `{r.case_id}`")
            lines.append(f"- 请求: `{r.method} {r.url}`")
            lines.append(f"- 状态码: `{r.status_code or '-'}`")
            if ct_label:
                lines.append(f"- 请求体类型: `{ct_label}`")
            if r.error_message:
                lines.append(f"- 错误信息: {r.error_message}")
            if r.request_params:
                lines.append("")
                lines.append("**Query参数:**")
                lines.append("```json")
                lines.append(_to_json_str(r.request_params))
                lines.append("```")
            if r.request_headers:
                lines.append("")
                lines.append("**请求Headers:**")
                lines.append("```json")
                lines.append(_to_json_str(r.request_headers))
                lines.append("```")
            if r.request_body is not None:
                display_body = _sanitize_body_for_display(r.request_body, r.request_content_type)
                lines.append("")
                lines.append("**请求体:**")
                lines.append("```json")
                lines.append(_to_json_str(display_body))
                lines.append("```")
            if r.response_body is not None:
                lines.append("")
                lines.append("**响应体:**")
                lines.append("```json")
                lines.append(_to_json_str(r.response_body))
                lines.append("```")
            if r.response_headers:
                lines.append("")
                lines.append("**响应Headers:**")
                lines.append("```json")
                lines.append(_to_json_str(r.response_headers))
                lines.append("```")
            failed_assertions = [a for a in r.assertion_results if not a.passed]
            if failed_assertions:
                lines.append("")
                lines.append("**失败断言:**")
                for a in failed_assertions:
                    lines.append(f"- ❌ {a.message} (期望: `{a.expected}`, 实际: `{a.actual}`)")

    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def generate_reports(
    stats: ExecutionStats,
    output_dir: str | Path | None = None,
    formats: list[str] | None = None,
) -> dict[str, Path]:
    formats = formats or ["html"]
    base_dir = output_dir or archive_path()
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    outputs: dict[str, Path] = {}
    if "html" in formats:
        outputs["html"] = render_html(stats, base / "report.html")
    if "junit" in formats or "xml" in formats:
        outputs["junit"] = render_junit_xml(stats, base / "junit.xml")
    if "md" in formats or "markdown" in formats:
        outputs["markdown"] = render_markdown(stats, base / "report.md")
    return outputs


@dataclass
class TrendRun:
    run_id: str
    timestamp: str
    total: int
    passed: int
    failed: int
    errored: int
    duration: float
    pass_rate: float
    case_statuses: dict[str, str] = field(default_factory=dict)


def load_trend_runs(reports_dir: str | Path, last_n: int = 0) -> list[TrendRun]:
    base = Path(reports_dir)
    if not base.exists():
        return []
    runs: list[TrendRun] = []
    for json_file in sorted(base.glob("*/last_run.json")):
        try:
            with open(json_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            run_dir = json_file.parent.name
            start_time = data.get("start_time", 0)
            ts = dt.datetime.fromtimestamp(start_time).strftime("%Y-%m-%d %H:%M:%S") if start_time else run_dir
            total = int(data.get("total", 0))
            passed = int(data.get("passed", 0))
            failed_val = int(data.get("failed", 0))
            errored = int(data.get("errored", 0))
            duration = float(data.get("duration", 0))
            pass_rate = (passed / total * 100) if total > 0 else 0.0
            case_statuses: dict[str, str] = {}
            for r in data.get("results", []):
                cid = r.get("case_id", "")
                status = r.get("status", "pending")
                if cid:
                    case_statuses[cid] = status
            runs.append(TrendRun(
                run_id=run_dir,
                timestamp=ts,
                total=total,
                passed=passed,
                failed=failed_val,
                errored=errored,
                duration=duration,
                pass_rate=pass_rate,
                case_statuses=case_statuses,
            ))
        except Exception:
            continue
    if last_n > 0 and len(runs) > last_n:
        runs = runs[-last_n:]
    return runs


def _compute_consecutive_failures(runs: list[TrendRun]) -> list[dict[str, Any]]:
    if not runs:
        return []
    all_case_ids: set[str] = set()
    for run in runs:
        all_case_ids.update(run.case_statuses.keys())
    result: list[dict[str, Any]] = []
    for cid in sorted(all_case_ids):
        consecutive = 0
        for run in reversed(runs):
            status = run.case_statuses.get(cid, "unknown")
            if status in ("failed", "error"):
                consecutive += 1
            else:
                break
        if consecutive >= 2:
            result.append({"case_id": cid, "consecutive_failures": consecutive})
    return result


def _compute_recovered(runs: list[TrendRun]) -> list[dict[str, Any]]:
    if len(runs) < 2:
        return []
    all_case_ids: set[str] = set()
    for run in runs:
        all_case_ids.update(run.case_statuses.keys())
    result: list[dict[str, Any]] = []
    prev = runs[-2]
    curr = runs[-1]
    for cid in sorted(all_case_ids):
        prev_status = prev.case_statuses.get(cid, "unknown")
        curr_status = curr.case_statuses.get(cid, "unknown")
        if prev_status in ("failed", "error") and curr_status == "passed":
            result.append({"case_id": cid})
    return result


def render_trend_html(runs: list[TrendRun], output_path: str | Path) -> Path:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    consecutive_failures = _compute_consecutive_failures(runs)
    recovered = _compute_recovered(runs)

    labels = [r.timestamp for r in runs]
    pass_rates = [r.pass_rate for r in runs]
    failed_counts = [r.failed for r in runs]
    errored_counts = [r.errored for r in runs]
    durations = [r.duration for r in runs]

    chart_data = json.dumps({
        "labels": labels,
        "pass_rates": pass_rates,
        "failed_counts": failed_counts,
        "errored_counts": errored_counts,
        "durations": durations,
    }, ensure_ascii=False)

    template_dir = Path(__file__).parent / "templates"
    env = Environment(
        loader=FileSystemLoader(str(template_dir)),
        autoescape=select_autoescape(["html"]),
    )
    template = env.get_template("trend.html")

    html_content = template.render(
        runs=runs,
        consecutive_failures=consecutive_failures,
        recovered=recovered,
        chart_data=chart_data,
        generated_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        total_runs=len(runs),
    )
    out.write_text(html_content, encoding="utf-8")
    return out


def render_trend_markdown(runs: list[TrendRun], output_path: str | Path) -> Path:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    lines: list[str] = []
    lines.append("# API 测试趋势报告")
    lines.append("")
    lines.append(f"生成时间: {dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"汇总运行次数: {len(runs)}")
    lines.append("")

    lines.append("## 运行趋势")
    lines.append("")
    lines.append("| 时间 | 总用例 | 通过 | 失败 | 错误 | 通过率 | 耗时(s) |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for r in runs:
        lines.append(f"| {r.timestamp} | {r.total} | ✅ {r.passed} | ❌ {r.failed} | ⚠️ {r.errored} | {r.pass_rate:.1f}% | {r.duration:.2f} |")

    consecutive_failures = _compute_consecutive_failures(runs)
    if consecutive_failures:
        lines.append("")
        lines.append("## 🔴 连续失败接口")
        lines.append("")
        lines.append("| 用例ID | 连续失败次数 |")
        lines.append("| --- | --- |")
        for item in consecutive_failures:
            lines.append(f"| `{item['case_id']}` | {item['consecutive_failures']} |")

    recovered = _compute_recovered(runs)
    if recovered:
        lines.append("")
        lines.append("## 🟢 已恢复接口")
        lines.append("")
        for item in recovered:
            lines.append(f"- `{item['case_id']}`: 从失败/错误 → 通过")

    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def generate_trend_reports(
    runs: list[TrendRun],
    output_dir: str | Path | None = None,
    formats: list[str] | None = None,
) -> dict[str, Path]:
    formats = formats or ["html"]
    base = Path(output_dir) if output_dir else _ensure_reports_dir("./reports")
    base.mkdir(parents=True, exist_ok=True)
    outputs: dict[str, Path] = {}
    if "html" in formats:
        outputs["html"] = render_trend_html(runs, base / "trend.html")
    if "md" in formats or "markdown" in formats:
        outputs["markdown"] = render_trend_markdown(runs, base / "trend.md")
    return outputs
