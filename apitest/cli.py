from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import click
import httpx
import yaml
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.text import Text

from .engine import (
    AssertionResult,
    CaseAssertion,
    CaseResult,
    Environment,
    ExecutionStats,
    ExtractRule,
    HeaderAssertion,
    JsonPathAssertion,
    TestCase,
    TestEngine,
    compare_with_baseline,
    deep_copy_cases,
    load_baseline,
    load_cases,
    load_env,
    save_run_result,
)
from .reporter import archive_path, generate_reports, generate_trend_reports, load_trend_runs, print_console_table

console = Console()


def _slug(s: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    return s.lower() or "item"


def _default_value_for_type(prop_schema: dict[str, Any]) -> Any:
    if "example" in prop_schema:
        return prop_schema["example"]
    if "default" in prop_schema:
        return prop_schema["default"]
    ptype = prop_schema.get("type", "string")
    pformat = prop_schema.get("format", "")
    enum_values = prop_schema.get("enum")
    if enum_values:
        return enum_values[0]
    if ptype == "string":
        if pformat == "date-time":
            return "2025-01-01T00:00:00Z"
        if pformat == "date":
            return "2025-01-01"
        if pformat == "email":
            return "test@example.com"
        if pformat == "uri":
            return "https://example.com"
        if pformat == "uuid":
            return "550e8400-e29b-41d4-a716-446655440000"
        return "test_string"
    if ptype == "integer":
        return 1
    if ptype == "number":
        return 1.0
    if ptype == "boolean":
        return True
    if ptype == "array":
        items_schema = prop_schema.get("items", {})
        return [_default_value_for_type(items_schema)]
    if ptype == "object":
        obj_props = prop_schema.get("properties", {})
        return {k: _default_value_for_type(v) for k, v in obj_props.items()}
    return None


def _resolve_ref(spec: dict[str, Any], ref: str) -> dict[str, Any]:
    if not ref.startswith("#/"):
        return {}
    parts = ref[2:].split("/")
    current: Any = spec
    for p in parts:
        if isinstance(current, dict) and p in current:
            current = current[p]
        else:
            return {}
    return current if isinstance(current, dict) else {}


def _schema_with_refs(spec: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(schema, dict):
        return schema
    if "$ref" in schema:
        return _resolve_ref(spec, schema["$ref"])
    result = dict(schema)
    if "properties" in result:
        result["properties"] = {
            k: _schema_with_refs(spec, v) for k, v in result["properties"].items()
        }
    if "items" in result:
        result["items"] = _schema_with_refs(spec, result["items"])
    return result


def _generate_success_case(
    spec: dict[str, Any],
    method: str,
    path: str,
    op_spec: dict[str, Any],
    servers: list[str],
) -> TestCase:
    operation_id = op_spec.get("operationId") or _slug(f"{method}_{path}")
    summary = op_spec.get("summary", "") or operation_id
    params_spec = op_spec.get("parameters", [])
    request_body = op_spec.get("requestBody", {})
    responses = op_spec.get("responses", {})
    success_status = "200" if "200" in responses else next(iter(responses.keys()), "200")

    url_path = path
    headers: dict[str, str] = {}
    query_params: dict[str, Any] = {}
    extra_headers: dict[str, str] = {}

    for param in params_spec:
        param = _resolve_ref(spec, param.get("$ref", "")) or param
        name = param.get("name", "")
        location = param.get("in", "query")
        p_schema = _schema_with_refs(spec, param.get("schema", {}))
        if not p_schema:
            ptype = param.get("type")
            if ptype:
                p_schema = {"type": ptype}
                if param.get("format"):
                    p_schema["format"] = param["format"]
                if param.get("example") is not None:
                    p_schema["example"] = param["example"]
                if param.get("default") is not None:
                    p_schema["default"] = param["default"]
                if param.get("enum"):
                    p_schema["enum"] = param["enum"]
        value = _default_value_for_type(p_schema)
        if location == "path":
            url_path = url_path.replace("{" + name + "}", str(value) if value is not None else "")
        elif location == "query":
            query_params[name] = value
        elif location == "header":
            headers[name] = str(value) if value is not None else ""

    body: Any = None
    if request_body:
        content = request_body.get("content", {})
        if "application/json" in content:
            body_schema = _schema_with_refs(spec, content["application/json"].get("schema", {}))
            body = _default_value_for_type(body_schema)
            if body is None:
                body = {}
            extra_headers["Content-Type"] = "application/json"
        elif "application/x-www-form-urlencoded" in content:
            body_schema = _schema_with_refs(
                spec, content["application/x-www-form-urlencoded"].get("schema", {})
            )
            body = _default_value_for_type(body_schema)
            if body is None:
                body = {}
            extra_headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif "multipart/form-data" in content:
            body_schema = _schema_with_refs(
                spec, content["multipart/form-data"].get("schema", {})
            )
            body = _default_value_for_type(body_schema)
            if body is None:
                body = {}
            extra_headers["Content-Type"] = "multipart/form-data"
        elif content:
            first_ct = next(iter(content.keys()))
            body_schema = _schema_with_refs(spec, content[first_ct].get("schema", {}))
            body = _default_value_for_type(body_schema)
            extra_headers["Content-Type"] = first_ct

    headers.update(extra_headers)
    base_url = servers[0] if servers else "{{base_url}}"
    full_url = base_url.rstrip("/") + url_path

    assertions = CaseAssertion(status_code=int(success_status) if success_status.isdigit() else 200)

    return TestCase(
        id=f"{operation_id}_success",
        name=f"{summary} - 正常路径",
        method=method.upper(),
        url=full_url,
        params=query_params,
        headers=headers,
        body=body,
        assertions=assertions,
        tags=op_spec.get("tags", []),
        description=op_spec.get("description", ""),
    )


def _generate_missing_required_params_case(
    spec: dict[str, Any],
    method: str,
    path: str,
    op_spec: dict[str, Any],
    servers: list[str],
    success_case: TestCase,
) -> TestCase | None:
    params_spec = op_spec.get("parameters", [])
    required_query_params = [
        p
        for p in params_spec
        if (p.get("in") == "query") and p.get("required", False)
    ]
    request_body = op_spec.get("requestBody", {})
    body_required = request_body.get("required", False)
    body_schema, _ = _get_body_content_schema(spec, request_body)
    body_required_props = body_schema.get("required", []) if isinstance(body_schema, dict) else []

    if not required_query_params and not (body_required and body_required_props):
        return None

    operation_id = op_spec.get("operationId") or _slug(f"{method}_{path}")
    summary = op_spec.get("summary", "") or operation_id

    case = deep_copy_cases([success_case])[0]
    case.id = f"{operation_id}_missing_required"
    case.name = f"{summary} - 缺必填参数"

    if required_query_params:
        case.params = {}
    if body_required and body_required_props and isinstance(case.body, dict):
        missing_body = dict(case.body)
        for p in body_required_props:
            if p in missing_body:
                del missing_body[p]
        case.body = missing_body

    case.assertions = CaseAssertion(status_code=400)
    return case


def _generate_long_string_case(
    spec: dict[str, Any],
    method: str,
    path: str,
    op_spec: dict[str, Any],
    servers: list[str],
    success_case: TestCase,
) -> TestCase | None:
    params_spec = op_spec.get("parameters", [])
    request_body = op_spec.get("requestBody", {})
    body_schema, _ = _get_body_content_schema(spec, request_body)

    has_string_param = any(
        (p.get("in") in ("query", "path", "header"))
        and _schema_with_refs(spec, p.get("schema", {})).get("type") == "string"
        for p in params_spec
    )
    body_has_strings = False
    if isinstance(body_schema, dict) and body_schema.get("type") == "object":
        props = body_schema.get("properties", {})
        body_has_strings = any(
            isinstance(v, dict) and v.get("type") == "string" for v in props.values()
        )

    if not has_string_param and not body_has_strings:
        return None

    operation_id = op_spec.get("operationId") or _slug(f"{method}_{path}")
    summary = op_spec.get("summary", "") or operation_id

    case = deep_copy_cases([success_case])[0]
    case.id = f"{operation_id}_long_string"
    case.name = f"{summary} - 超长字符串"
    long_str = "a" * 10000

    if isinstance(case.params, dict):
        new_params = dict(case.params)
        for k, v in new_params.items():
            if isinstance(v, str):
                new_params[k] = long_str
        case.params = new_params

    if isinstance(case.body, dict):
        new_body = dict(case.body)
        for k, v in new_body.items():
            if isinstance(v, str):
                new_body[k] = long_str
        case.body = new_body

    case.assertions = CaseAssertion()
    return case


def _generate_invalid_enum_case(
    spec: dict[str, Any],
    method: str,
    path: str,
    op_spec: dict[str, Any],
    servers: list[str],
    success_case: TestCase,
) -> TestCase | None:
    params_spec = op_spec.get("parameters", [])
    request_body = op_spec.get("requestBody", {})
    body_schema, _ = _get_body_content_schema(spec, request_body)

    has_enum_param = False
    for p in params_spec:
        p_schema = _schema_with_refs(spec, p.get("schema", {}))
        if p_schema.get("enum"):
            has_enum_param = True
            break

    body_has_enum = False
    if isinstance(body_schema, dict) and body_schema.get("type") == "object":
        for v in body_schema.get("properties", {}).values():
            if isinstance(v, dict) and v.get("enum"):
                body_has_enum = True
                break

    if not has_enum_param and not body_has_enum:
        return None

    operation_id = op_spec.get("operationId") or _slug(f"{method}_{path}")
    summary = op_spec.get("summary", "") or operation_id

    case = deep_copy_cases([success_case])[0]
    case.id = f"{operation_id}_invalid_enum"
    case.name = f"{summary} - 非法枚举值"
    invalid_value = "__INVALID_ENUM_VALUE__"

    if isinstance(case.params, dict):
        new_params = dict(case.params)
        for p in params_spec:
            name = p.get("name", "")
            p_schema = _schema_with_refs(spec, p.get("schema", {}))
            if p_schema.get("enum") and name in new_params:
                new_params[name] = invalid_value
        case.params = new_params

    if isinstance(case.body, dict) and body_schema:
        new_body = dict(case.body)
        props = body_schema.get("properties", {})
        for k, v in props.items():
            if isinstance(v, dict) and v.get("enum") and k in new_body:
                new_body[k] = invalid_value
        case.body = new_body

    case.assertions = CaseAssertion(status_code=400)
    return case


def _generate_empty_body_case(
    spec: dict[str, Any],
    method: str,
    path: str,
    op_spec: dict[str, Any],
    servers: list[str],
    success_case: TestCase,
) -> TestCase | None:
    method_upper = method.upper()
    if method_upper in ("GET", "HEAD", "DELETE", "OPTIONS"):
        return None
    request_body = op_spec.get("requestBody")
    if not request_body:
        return None

    operation_id = op_spec.get("operationId") or _slug(f"{method}_{path}")
    summary = op_spec.get("summary", "") or operation_id

    case = deep_copy_cases([success_case])[0]
    case.id = f"{operation_id}_empty_body"
    case.name = f"{summary} - 空body"
    case.body = None
    case.assertions = CaseAssertion(status_code=400)
    return case


def _fetch_openapi_spec(spec_source: str) -> dict[str, Any]:
    parsed = urlparse(spec_source)
    if parsed.scheme in ("http", "https"):
        resp = httpx.get(spec_source, timeout=30, verify=False)
        resp.raise_for_status()
        if spec_source.endswith((".yaml", ".yml")):
            return yaml.safe_load(resp.text)
        return resp.json()
    path = Path(spec_source)
    if not path.exists():
        raise click.ClickException(f"spec文件不存在: {spec_source}")
    with open(path, "r", encoding="utf-8") as f:
        if path.suffix in (".yaml", ".yml"):
            return yaml.safe_load(f)
        return json.load(f)


def _build_servers(spec: dict[str, Any]) -> list[str]:
    openapi_version = spec.get("openapi", "")
    if openapi_version.startswith("3."):
        servers_raw = spec.get("servers", [])
        servers: list[str] = []
        for s in servers_raw:
            if isinstance(s, dict):
                url = s.get("url", "")
                if url:
                    servers.append(url)
            elif isinstance(s, str):
                servers.append(s)
        return servers if servers else ["{{base_url}}"]

    swagger_version = spec.get("swagger", "")
    if swagger_version.startswith("2."):
        host = spec.get("host")
        base_path = spec.get("basePath", "/")
        schemes = spec.get("schemes", ["http"])
        if not host:
            return ["{{base_url}}"]
        scheme = schemes[0] if schemes else "http"
        base_path = base_path.rstrip("/")
        return [f"{scheme}://{host}{base_path}"]

    return ["{{base_url}}"]


def _convert_swagger_body_to_request_body(
    spec: dict[str, Any], params: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    body_params = [p for p in params if p.get("in") == "body"]
    form_params = [p for p in params if p.get("in") == "formData"]
    other_params = [p for p in params if p.get("in") not in ("body", "formData")]

    if body_params:
        body_param = body_params[0]
        body_schema = _schema_with_refs(spec, body_param.get("schema", {}))
        request_body: dict[str, Any] = {
            "required": body_param.get("required", False),
            "content": {
                "application/json": {
                    "schema": body_schema,
                }
            },
        }
        return other_params, request_body

    if form_params:
        properties: dict[str, Any] = {}
        required: list[str] = []
        for fp in form_params:
            name = fp.get("name", "")
            f_schema = _schema_with_refs(spec, fp.get("schema", {}))
            if not f_schema or f_schema == {}:
                ptype = fp.get("type", "string")
                if fp.get("format"):
                    f_schema = {"type": ptype, "format": fp["format"]}
                else:
                    f_schema = {"type": ptype}
            if fp.get("example"):
                f_schema["example"] = fp["example"]
            if fp.get("default"):
                f_schema["default"] = fp["default"]
            if fp.get("enum"):
                f_schema["enum"] = fp["enum"]
            properties[name] = f_schema
            if fp.get("required", False):
                required.append(name)
        request_body = {
            "required": len(required) > 0,
            "content": {
                "application/x-www-form-urlencoded": {
                    "schema": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                    }
                }
            },
        }
        return other_params, request_body

    return other_params, {}


def _generate_cases_from_openapi(spec: dict[str, Any]) -> list[TestCase]:
    servers = _build_servers(spec)
    is_swagger2 = spec.get("swagger", "").startswith("2.")

    paths = spec.get("paths", {})
    all_cases: list[TestCase] = []

    for path, path_spec in paths.items():
        if not isinstance(path_spec, dict):
            continue
        path_spec = _schema_with_refs(spec, path_spec)
        path_level_params = path_spec.get("parameters", [])
        for method in ("get", "post", "put", "patch", "delete", "options", "head"):
            op_spec = path_spec.get(method)
            if not isinstance(op_spec, dict):
                continue
            merged_params = list(path_level_params) + op_spec.get("parameters", [])
            op_spec = dict(op_spec)

            if is_swagger2:
                other_params, request_body = _convert_swagger_body_to_request_body(spec, merged_params)
                op_spec["parameters"] = other_params
                if request_body:
                    op_spec["requestBody"] = request_body
            else:
                op_spec["parameters"] = merged_params

            success = _generate_success_case(spec, method, path, op_spec, servers)
            all_cases.append(success)

            generators = [
                _generate_missing_required_params_case,
                _generate_long_string_case,
                _generate_invalid_enum_case,
                _generate_empty_body_case,
            ]
            for gen in generators:
                boundary = gen(spec, method, path, op_spec, servers, success)
                if boundary:
                    all_cases.append(boundary)

    return all_cases


def _get_body_content_schema(
    spec: dict[str, Any], request_body: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    content = request_body.get("content", {})
    if not content:
        return {}, ""
    priority = [
        "application/json",
        "application/x-www-form-urlencoded",
        "multipart/form-data",
    ]
    for ct in priority:
        if ct in content:
            body_schema = _schema_with_refs(spec, content[ct].get("schema", {}))
            return body_schema, ct
    first_ct = next(iter(content.keys()))
    body_schema = _schema_with_refs(spec, content[first_ct].get("schema", {}))
    return body_schema, first_ct


def _cases_to_yaml_dict(cases: list[TestCase]) -> dict[str, Any]:
    data = {"cases": [c.model_dump(mode="json", exclude_none=True) for c in cases]}
    return data


@click.group()
def app() -> None:
    """API接口自动化测试与回归报告生成工具"""


@app.command()
@click.option("--spec", required=True, help="OpenAPI/Swagger 文档URL或本地文件路径")
@click.option("--output", "-o", default="./cases", help="生成用例的输出目录或文件")
@click.option("--split", is_flag=True, help="按标签或接口拆分成多个文件")
def generate(spec: str, output: str, split: bool) -> None:
    """从OpenAPI/Swagger JSON自动生成测试用例"""
    try:
        with console.status("[bold green]正在加载OpenAPI文档..."):
            api_spec = _fetch_openapi_spec(spec)
            cases = _generate_cases_from_openapi(api_spec)
    except Exception as e:
        raise click.ClickException(f"加载或解析OpenAPI文档失败: {e}")

    if not cases:
        console.print("[yellow]未生成任何用例[/yellow]")
        return

    out_path = Path(output)
    if split or out_path.suffix not in (".yaml", ".yml"):
        out_path.mkdir(parents=True, exist_ok=True)
        by_tag: dict[str, list[TestCase]] = {}
        for c in cases:
            tag = c.tags[0] if c.tags else "default"
            by_tag.setdefault(_slug(tag), []).append(c)
        for tag, tag_cases in by_tag.items():
            file_path = out_path / f"{tag}.yaml"
            data = _cases_to_yaml_dict(tag_cases)
            with open(file_path, "w", encoding="utf-8") as f:
                yaml.dump(data, f, allow_unicode=True, sort_keys=False)
            console.print(f"[green]✓[/green] 已生成 {len(tag_cases)} 个用例: {file_path}")
    else:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        data = _cases_to_yaml_dict(cases)
        with open(out_path, "w", encoding="utf-8") as f:
            yaml.dump(data, f, allow_unicode=True, sort_keys=False)
        console.print(f"[green]✓[/green] 已生成 {len(cases)} 个用例: {out_path}")

    console.print()
    console.print(
        Panel(
            Text.from_markup(
                f"[bold]生成完成[/bold]\n"
                f"总用例数: [cyan]{len(cases)}[/cyan]\n"
                f"输出路径: [cyan]{output}[/cyan]\n\n"
                f"[dim]请手动微调断言和边界值后执行 apitest run[/dim]"
            ),
            border_style="green",
        )
    )


def _make_progress_callback(progress: Progress, task_id: int, live: Live) -> Any:
    def cb(result: CaseResult) -> None:
        if result.status == "passed":
            icon = "[green]✓[/green]"
        elif result.status == "failed":
            icon = "[red]✗[/red]"
        elif result.status == "error":
            icon = "[magenta]![/magenta]"
        else:
            icon = "[yellow]?[/yellow]"
        ct_label = ""
        if result.request_content_type:
            from .reporter import _content_type_label
            lbl = _content_type_label(result.request_content_type)
            if lbl:
                ct_label = f" [dim][{lbl}][/dim]"
        msg = f"{icon} {result.method} {result.case_name} [{result.status_code or '-'}] {result.elapsed_ms:.0f}ms{ct_label}"
        if result.warning:
            msg += f" [yellow]⚠ {result.warning}[/yellow]"
        progress.console.print(msg)
        progress.advance(task_id)
        live.refresh()

    return cb


async def _run_async(
    cases_path: str,
    env_path: str | None,
    report: bool,
    ci: bool,
    baseline: str | None,
    fmt: list[str],
    output: str | None,
) -> int:
    cases = load_cases(cases_path)
    if not cases:
        console.print(f"[yellow]未加载到任何测试用例: {cases_path}[/yellow]")
        return 1
    env = load_env(env_path)
    console.print(f"[green]✓[/green] 加载 {len(cases)} 个测试用例")

    baseline_data: dict[str, Any] = {}
    baselines_perf: dict[str, dict[str, float]] = {}
    if baseline:
        raw = load_baseline(baseline)
        baseline_data = raw
        for cid, r in raw.items():
            elapsed = r.get("elapsed_ms")
            if elapsed:
                baselines_perf[cid] = {"p95": float(elapsed)}

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeElapsedColumn(),
        console=console,
    )
    task_id = progress.add_task("执行测试用例", total=len(cases))

    with Live(progress, console=console, refresh_per_second=10) as live:
        cb = _make_progress_callback(progress, task_id, live)
        engine = TestEngine(cases=cases, env=env, progress_cb=cb, baselines=baselines_perf)
        stats = await engine.run()

    if baseline_data:
        compare_with_baseline(stats, baseline_data)

    if not ci:
        console.print()
        print_console_table(stats)
    else:
        console.print()
        console.print(
            Panel(
                Text.from_markup(
                    f"[bold]执行摘要[/bold]\n"
                    f"总用例数: [cyan]{stats.total}[/cyan]\n"
                    f"通过: [green]{stats.passed}[/green]\n"
                    f"失败(断言失败): [red]{stats.failed}[/red]\n"
                    f"错误(执行异常): [magenta]{stats.errored}[/magenta]\n"
                    f"通过率: [yellow]{stats.pass_rate * 100:.1f}%[/yellow]\n"
                    f"总耗时: [cyan]{stats.duration:.2f}s[/cyan]"
                ),
                border_style="cyan",
            )
        )
        failed_cases = [r for r in stats.results if r.status == "failed"]
        errored_cases = [r for r in stats.results if r.status == "error"]
        if failed_cases:
            console.print()
            console.print("[bold red]失败用例 (断言不通过):[/bold red]")
            for r in failed_cases:
                failed_assertions = [a.message for a in r.assertion_results if not a.passed]
                console.print(f"  [red]✗[/red] {r.case_name} ({r.case_id}) - {r.method} {r.url}")
                for msg in failed_assertions[:3]:
                    console.print(f"      {msg}")
        if errored_cases:
            console.print()
            console.print("[bold magenta]错误用例 (执行异常):[/bold magenta]")
            for r in errored_cases:
                console.print(f"  [magenta]![/magenta] {r.case_name} ({r.case_id}) - {r.method} {r.url}")
                if r.error_message:
                    console.print(f"      {r.error_message}")

    formats_to_generate: list[str] = []
    if report:
        formats_to_generate = fmt or ["html"]
    elif fmt:
        formats_to_generate = fmt

    archive_dir: Path | None = None
    if formats_to_generate:
        archive_dir = Path(output) if output else archive_path()
        outputs = generate_reports(stats, output_dir=archive_dir, formats=formats_to_generate)
        console.print()
        for ftype, fpath in outputs.items():
            console.print(f"[green]✓[/green] {ftype.upper()} 报告: {fpath}")
        run_json = archive_dir / "last_run.json"
        save_run_result(stats, run_json)
        console.print(f"[green]✓[/green] 运行结果已保存: {run_json}")

    has_failure = stats.failed > 0 or stats.errored > 0
    return 1 if has_failure else 0


@app.command()
@click.option("--cases", "-c", default="./cases", help="测试用例文件或目录路径")
@click.option("--env", "-e", default=None, help="环境变量YAML文件")
@click.option("--report", "-r", is_flag=True, help="执行完自动生成报告")
@click.option("--ci", is_flag=True, help="CI模式: 精简输出, 有失败返回exit code 1")
@click.option("--baseline", default=None, help="基线运行结果JSON文件(用于对比)")
@click.option(
    "--format",
    "fmt",
    multiple=True,
    type=click.Choice(["html", "junit", "xml", "md", "markdown"]),
    help="报告格式(可多选), 默认html",
)
@click.option("--output", "-o", default=None, help="报告输出目录")
def run(
    cases: str,
    env: str | None,
    report: bool,
    ci: bool,
    baseline: str | None,
    fmt: tuple[str, ...],
    output: str | None,
) -> None:
    """执行测试用例"""
    try:
        exit_code = asyncio.run(
            _run_async(cases, env, report, ci, baseline, list(fmt), output)
        )
        sys.exit(exit_code)
    except KeyboardInterrupt:
        console.print("\n[yellow]用户中断[/yellow]")
        sys.exit(130)


@app.command()
@click.option("--input", "-i", "result_path", required=False, help="测试运行结果JSON文件路径")
@click.option("--trend", "-t", "trend_dir", default=None, help="汇总reports目录生成趋势报告")
@click.option("--last", "last_n", default=0, type=int, help="趋势报告取最近N次运行(0=全部)")
@click.option(
    "--format",
    "fmt",
    multiple=True,
    type=click.Choice(["html", "junit", "xml", "md", "markdown", "console"]),
    default=["html"],
    help="报告格式(可多选)",
)
@click.option("--output", "-o", default=None, help="报告输出目录")
def report(result_path: str | None, trend_dir: str | None, last_n: int, fmt: tuple[str, ...], output: str | None) -> None:
    """从运行结果JSON生成报告，或汇总reports目录生成趋势报告"""
    if trend_dir:
        runs = load_trend_runs(trend_dir, last_n=last_n)
        if not runs:
            raise click.ClickException(f"未找到运行记录: {trend_dir}")
        console.print(f"[green]✓[/green] 加载 {len(runs)} 次运行记录")
        trend_formats = [f for f in fmt if f != "console" and f != "junit" and f != "xml"]
        if not trend_formats:
            trend_formats = ["html"]
        archive_dir = Path(output) if output else Path(trend_dir)
        outputs = generate_trend_reports(runs, output_dir=archive_dir, formats=trend_formats)
        for ftype, fpath in outputs.items():
            console.print(f"[green]✓[/green] 趋势{ftype.upper()}报告: {fpath}")
        return

    if not result_path:
        raise click.ClickException("请指定 --input 或 --trend 参数")

    p = Path(result_path)
    if not p.exists():
        raise click.ClickException(f"运行结果文件不存在: {result_path}")
    with open(p, "r", encoding="utf-8") as f:
        raw = json.load(f)

    results: list[CaseResult] = []
    for r in raw.get("results", []):
        assertion_results: list[AssertionResult] = []
        for a in r.get("assertion_results", []):
            assertion_results.append(
                AssertionResult(
                    passed=bool(a.get("passed", False)),
                    message=str(a.get("message", "")),
                    expected=a.get("expected"),
                    actual=a.get("actual"),
                )
            )
        cr = CaseResult(
            case_id=r.get("case_id", ""),
            case_name=r.get("case_name", ""),
            method=r.get("method", "GET"),
            url=r.get("url", ""),
            status=r.get("status", "pending"),
            status_code=r.get("status_code"),
            elapsed_ms=float(r.get("elapsed_ms", 0)),
            passed=int(r.get("passed", 0)),
            failed=int(r.get("failed", 0)),
            retries=int(r.get("retries", 0)),
            error_message=str(r.get("error_message", "") or ""),
            request_body=r.get("request_body"),
            request_headers=r.get("request_headers", {}) or {},
            request_params=r.get("request_params", {}) or {},
            request_content_type=str(r.get("request_content_type", "") or ""),
            response_body=r.get("response_body"),
            response_headers=r.get("response_headers", {}) or {},
            warning=str(r.get("warning", "") or ""),
            compared_status=r.get("compared_status"),
            extracted=r.get("extracted", {}) or {},
            assertion_results=assertion_results,
        )
        results.append(cr)

    stats = ExecutionStats(
        total=int(raw.get("total", len(results))),
        passed=int(raw.get("passed", 0)),
        failed=int(raw.get("failed", 0)),
        errored=int(raw.get("errored", 0)),
        start_time=float(raw.get("start_time", 0)),
        end_time=float(raw.get("end_time", 0)),
        results=results,
    )

    if "console" in fmt:
        print_console_table(stats)
        other_fmts = [f for f in fmt if f != "console"]
    else:
        other_fmts = list(fmt)

    if other_fmts:
        archive_dir = Path(output) if output else archive_path()
        outputs = generate_reports(stats, output_dir=archive_dir, formats=other_fmts)
        for ftype, fpath in outputs.items():
            console.print(f"[green]✓[/green] {ftype.upper()} 报告: {fpath}")


if __name__ == "__main__":
    app()
