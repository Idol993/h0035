from __future__ import annotations

import datetime as dt
import html
import json
import os
import subprocess
import xml.etree.ElementTree as ET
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
            console.print(f"[bold red] 失败详情: {r.case_name} ({r.case_id}) [/bold red]")
            console.print(f"  URL: {r.method} {r.url}")
            if r.status_code:
                console.print(f"  状态码: {r.status_code}")
            if r.error_message:
                console.print(f"  [bold magenta]错误:[/bold magenta] {r.error_message}")
            if r.request_body is not None:
                console.print("  请求体:")
                try:
                    console.print_json(json.dumps(r.request_body, ensure_ascii=False))
                except Exception:
                    console.print(f"    {r.request_body}")
            if r.response_body is not None:
                console.print("  响应体:")
                try:
                    console.print_json(json.dumps(r.response_body, ensure_ascii=False))
                except Exception:
                    console.print(f"    {r.response_body}")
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
            "timestamp": dt.datetime.fromtimestamp(stats.start_time).isoformat(),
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
            failure = ET.SubElement(tc, "failure", {"type": "AssertionError"})
            msgs = [a.message for a in r.assertion_results if not a.passed]
            failure.text = "\n".join(msgs) + "\n\n响应体:\n" + _to_json_str(r.response_body)
        elif r.status == "error":
            err = ET.SubElement(tc, "error", {"type": "ExecutionError"})
            err.text = r.error_message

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
            lines.append("")
            lines.append(f"### ❌ {r.case_name}")
            lines.append("")
            lines.append(f"- 用例ID: `{r.case_id}`")
            lines.append(f"- 请求: `{r.method} {r.url}`")
            lines.append(f"- 状态码: `{r.status_code or '-'}`")
            if r.error_message:
                lines.append(f"- 错误信息: {r.error_message}")
            if r.request_body is not None:
                lines.append("")
                lines.append("**请求体:**")
                lines.append("```json")
                lines.append(_to_json_str(r.request_body))
                lines.append("```")
            if r.response_body is not None:
                lines.append("")
                lines.append("**响应体:**")
                lines.append("```json")
                lines.append(_to_json_str(r.response_body))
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
