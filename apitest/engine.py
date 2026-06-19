from __future__ import annotations

import asyncio
import copy
import json
import re
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx
import jsonschema
import yaml
from pydantic import BaseModel, Field


class HeaderAssertion(BaseModel):
    name: str
    value: str | None = None
    exists: bool = True


class JsonPathAssertion(BaseModel):
    path: str
    value: Any = None
    exists: bool = True
    type: str | None = None


class CaseAssertion(BaseModel):
    status_code: int | None = None
    headers: list[HeaderAssertion] = Field(default_factory=list)
    json_paths: list[JsonPathAssertion] = Field(default_factory=list)
    json_schema: dict[str, Any] | None = None


class ExtractRule(BaseModel):
    name: str
    json_path: str


class TestCase(BaseModel):
    id: str
    name: str
    method: str = "GET"
    url: str
    params: dict[str, Any] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = None
    assertions: CaseAssertion = Field(default_factory=CaseAssertion)
    extracts: list[ExtractRule] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    retries: int = 2
    retry_interval: float = 1.0
    timeout: float = 30.0
    tags: list[str] = Field(default_factory=list)
    description: str = ""


class Environment(BaseModel):
    variables: dict[str, str] = Field(default_factory=dict)


@dataclass
class AssertionResult:
    passed: bool
    message: str
    expected: Any = None
    actual: Any = None


@dataclass
class CaseResult:
    case_id: str
    case_name: str
    method: str
    url: str
    status: str = "pending"
    status_code: int | None = None
    elapsed_ms: float = 0.0
    passed: int = 0
    failed: int = 0
    assertion_results: list[AssertionResult] = field(default_factory=list)
    error_message: str = ""
    request_body: Any = None
    request_headers: dict[str, str] = field(default_factory=dict)
    request_params: dict[str, Any] = field(default_factory=dict)
    request_content_type: str = ""
    response_body: Any = None
    response_headers: dict[str, str] = field(default_factory=dict)
    extracted: dict[str, Any] = field(default_factory=dict)
    retries: int = 0
    warning: str = ""
    compared_status: str | None = None


VARIABLE_PATTERN = re.compile(r"\{\{\s*(\w+(?:\.\w+)*)\s*\}\}")
JSON_PATH_CACHE: dict[str, Any] = {}


def _parse_json_path(path: str) -> list[str]:
    if path in JSON_PATH_CACHE:
        return JSON_PATH_CACHE[path]
    parts: list[str] = []
    if path.startswith("$."):
        path = path[2:]
    elif path.startswith("$"):
        path = path[1:]
    current = ""
    i = 0
    while i < len(path):
        ch = path[i]
        if ch == ".":
            if current:
                parts.append(current)
                current = ""
            i += 1
        elif ch == "[":
            if current:
                parts.append(current)
                current = ""
            end = path.find("]", i)
            if end == -1:
                current = path[i:]
                break
            idx = path[i + 1 : end]
            if idx.startswith("'") and idx.endswith("'"):
                parts.append(idx[1:-1])
            elif idx.startswith('"') and idx.endswith('"'):
                parts.append(idx[1:-1])
            else:
                parts.append(f"__index__{idx}")
            i = end + 1
            if i < len(path) and path[i] == ".":
                i += 1
        else:
            current += ch
            i += 1
    if current:
        parts.append(current)
    JSON_PATH_CACHE[path] = parts
    return parts


def get_by_json_path(data: Any, path: str) -> tuple[bool, Any]:
    parts = _parse_json_path(path)
    current = data
    for part in parts:
        if part.startswith("__index__"):
            idx_str = part[9:]
            try:
                idx = int(idx_str)
                if not isinstance(current, list) or idx >= len(current):
                    return False, None
                current = current[idx]
            except ValueError:
                return False, None
        else:
            if not isinstance(current, dict) or part not in current:
                return False, None
            current = current[part]
    return True, current


def _replace_value(value: Any, context: dict[str, Any]) -> Any:
    if isinstance(value, str):
        matches = list(VARIABLE_PATTERN.finditer(value))
        if not matches:
            return value
        if len(matches) == 1 and matches[0].group(0) == value:
            var_name = matches[0].group(1)
            return context.get(var_name, value)
        result = value
        for m in matches:
            var_name = m.group(1)
            replacement = str(context.get(var_name, m.group(0)))
            result = result.replace(m.group(0), replacement)
        return result
    elif isinstance(value, dict):
        return {k: _replace_value(v, context) for k, v in value.items()}
    elif isinstance(value, list):
        return [_replace_value(item, context) for item in value]
    return value


def render_with_context(obj: Any, context: dict[str, Any]) -> Any:
    return _replace_value(obj, context)


def load_cases(cases_path: str | Path) -> list[TestCase]:
    path = Path(cases_path)
    cases: list[TestCase] = []
    if path.is_file():
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        raw_cases = data.get("cases", [data]) if isinstance(data, dict) else data
        for raw in raw_cases:
            cases.append(TestCase.model_validate(raw))
    elif path.is_dir():
        for fp in sorted(path.glob("*.yaml")):
            cases.extend(load_cases(fp))
        for fp in sorted(path.glob("*.yml")):
            cases.extend(load_cases(fp))
    return cases


def load_env(env_path: str | Path | None) -> Environment:
    if not env_path:
        return Environment()
    path = Path(env_path)
    if not path.exists():
        return Environment()
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return Environment(variables=data.get("variables", data) if isinstance(data, dict) else {})


def _assert_status_code(expected: int | None, actual: int | None) -> AssertionResult:
    if expected is None:
        return AssertionResult(True, "no status code assertion")
    if actual == expected:
        return AssertionResult(True, f"status {actual} == {expected}")
    return AssertionResult(
        False,
        f"status code mismatch",
        expected=expected,
        actual=actual,
    )


def _assert_json_path(
    spec: JsonPathAssertion, response_body: Any
) -> AssertionResult:
    exists, value = get_by_json_path(response_body, spec.path)
    if not exists:
        if spec.exists:
            return AssertionResult(
                False, f"json path {spec.path} not found", expected="exists", actual="missing"
            )
        return AssertionResult(True, f"json path {spec.path} correctly absent")
    if not spec.exists:
        return AssertionResult(
            False, f"json path {spec.path} should not exist", expected="absent", actual=value
        )
    if spec.type:
        type_map = {
            "string": str,
            "number": (int, float),
            "integer": int,
            "boolean": bool,
            "array": list,
            "object": dict,
            "null": type(None),
        }
        expected_type = type_map.get(spec.type)
        if expected_type and not isinstance(value, expected_type):
            return AssertionResult(
                False,
                f"json path {spec.path} type mismatch",
                expected=spec.type,
                actual=type(value).__name__,
            )
    if spec.value is not None:
        if value != spec.value:
            return AssertionResult(
                False,
                f"json path {spec.path} value mismatch",
                expected=spec.value,
                actual=value,
            )
    return AssertionResult(True, f"json path {spec.path} ok, value={value}")


def _assert_json_schema(
    schema: dict[str, Any] | None, response_body: Any
) -> AssertionResult:
    if schema is None:
        return AssertionResult(True, "no json schema assertion")
    try:
        jsonschema.validate(instance=response_body, schema=schema)
        return AssertionResult(True, "json schema validation passed")
    except jsonschema.ValidationError as e:
        return AssertionResult(
            False, f"json schema validation failed: {e.message}", expected="valid schema", actual=str(e)
        )


def run_assertions(
    assertions: CaseAssertion,
    status_code: int | None,
    response_headers: dict[str, str],
    response_body: Any,
) -> list[AssertionResult]:
    results: list[AssertionResult] = []
    results.append(_assert_status_code(assertions.status_code, status_code))
    for h in assertions.headers:
        actual = response_headers.get(h.name)
        if h.exists and actual is None:
            results.append(
                AssertionResult(
                    False, f"header {h.name} missing", expected="exists", actual="missing"
                )
            )
        elif not h.exists and actual is not None:
            results.append(
                AssertionResult(
                    False, f"header {h.name} should not exist", expected="absent", actual=actual
                )
            )
        elif h.value is not None and actual != h.value:
            results.append(
                AssertionResult(
                    False, f"header {h.name} value mismatch", expected=h.value, actual=actual
                )
            )
        else:
            results.append(AssertionResult(True, f"header {h.name} ok"))
    is_json_response = isinstance(response_body, (dict, list))
    json_paths = assertions.json_paths
    json_schema = assertions.json_schema
    if is_json_response:
        for jp in json_paths:
            results.append(_assert_json_path(jp, response_body))
        results.append(_assert_json_schema(json_schema, response_body))
    else:
        if json_paths:
            for jp in json_paths:
                results.append(
                    AssertionResult(
                        False,
                        f"json path {jp.path} cannot be checked: response is not JSON",
                        expected="JSON response",
                        actual=type(response_body).__name__,
                    )
                )
        if json_schema is not None:
            results.append(
                AssertionResult(
                    False,
                    "json schema validation failed: response is not JSON",
                    expected="JSON response",
                    actual=type(response_body).__name__
                    if not isinstance(response_body, str)
                    else (response_body[:200] + "..." if len(response_body) > 200 else response_body),
                )
            )
    return results


def perform_extracts(
    extracts: list[ExtractRule], response_body: Any
) -> dict[str, Any]:
    extracted: dict[str, Any] = {}
    for rule in extracts:
        exists, value = get_by_json_path(response_body, rule.json_path)
        if exists:
            extracted[rule.name] = value
    return extracted


def _is_file_field(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if value.startswith("file://"):
        return True
    if Path(value).exists() and Path(value).is_file():
        return True
    return False


def _prepare_multipart(
    body: Any,
) -> tuple[dict[str, tuple[str, Any, str]], dict[str, Any]]:
    files: dict[str, tuple[str, Any, str]] = {}
    form_data: dict[str, Any] = {}
    if not isinstance(body, dict):
        return files, form_data
    for key, value in body.items():
        if isinstance(value, str) and value.startswith("file://"):
            file_path = value[7:]
            p = Path(file_path)
            if p.exists() and p.is_file():
                from mimetypes import guess_type

                mime_type, _ = guess_type(str(p))
                files[key] = (p.name, p.read_bytes(), mime_type or "application/octet-stream")
            else:
                form_data[key] = value
        elif isinstance(value, str) and Path(value).exists() and Path(value).is_file():
            p = Path(value)
            from mimetypes import guess_type

            mime_type, _ = guess_type(str(p))
            files[key] = (p.name, p.read_bytes(), mime_type or "application/octet-stream")
        elif isinstance(value, (list, dict)):
            form_data[key] = json.dumps(value, ensure_ascii=False)
        else:
            form_data[key] = value
    return files, form_data


@dataclass
class ExecutionStats:
    total: int = 0
    passed: int = 0
    failed: int = 0
    errored: int = 0
    skipped: int = 0
    start_time: float = 0.0
    end_time: float = 0.0
    results: list[CaseResult] = field(default_factory=list)
    baselines: dict[str, dict[str, float]] = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return self.end_time - self.start_time

    @property
    def pass_rate(self) -> float:
        if self.total == 0:
            return 0.0
        return self.passed / self.total

    def get_percentiles(self) -> dict[str, dict[str, float]]:
        by_case: dict[str, list[float]] = {}
        for r in self.results:
            if r.elapsed_ms > 0:
                by_case.setdefault(r.case_id, []).append(r.elapsed_ms)
        percentiles: dict[str, dict[str, float]] = {}
        for cid, times in by_case.items():
            sorted_times = sorted(times)
            n = len(sorted_times)
            p50_idx = int(0.5 * (n - 1))
            p95_idx = int(0.95 * (n - 1))
            percentiles[cid] = {
                "p50": sorted_times[p50_idx],
                "p95": sorted_times[p95_idx],
                "avg": statistics.mean(sorted_times),
            }
        return percentiles


class TestEngine:
    def __init__(
        self,
        cases: list[TestCase],
        env: Environment | None = None,
        progress_cb: Callable[[CaseResult], None] | None = None,
        baselines: dict[str, dict[str, float]] | None = None,
    ):
        self.cases = cases
        self.env = env or Environment()
        self.context: dict[str, Any] = dict(self.env.variables)
        self.results: list[CaseResult] = []
        self.progress_cb = progress_cb
        self.stats = ExecutionStats(baselines=baselines or {})
        self._case_map: dict[str, TestCase] = {c.id: c for c in cases}
        self._result_map: dict[str, CaseResult] = {}

    async def _execute_single(
        self, case: TestCase, client: httpx.AsyncClient
    ) -> CaseResult:
        result = CaseResult(
            case_id=case.id,
            case_name=case.name,
            method=case.method,
            url=case.url,
        )
        ctx_rendered = render_with_context(
            {
                "url": case.url,
                "params": case.params,
                "headers": case.headers,
                "body": case.body,
            },
            self.context,
        )
        url: str = ctx_rendered["url"]
        params: dict[str, Any] = ctx_rendered["params"]
        headers: dict[str, str] = dict(ctx_rendered["headers"])
        body: Any = ctx_rendered["body"]
        result.request_body = body
        result.request_params = params

        content_type = ""
        ct_lower = ""
        for k, v in headers.items():
            if k.lower() == "content-type":
                content_type = v
                ct_lower = v.lower()
                break
        result.request_content_type = content_type

        last_exception: Exception | None = None
        for attempt in range(case.retries + 1):
            try:
                start = time.perf_counter()
                kwargs: dict[str, Any] = {
                    "params": params,
                    "headers": headers,
                    "timeout": case.timeout,
                }
                if body is not None and case.method.upper() not in ("GET", "HEAD", "DELETE"):
                    if "multipart/form-data" in ct_lower:
                        files, form_data = _prepare_multipart(body)
                        if files:
                            kwargs["files"] = files
                        if form_data:
                            kwargs["data"] = form_data
                        if "content-type" in {k.lower() for k in headers}:
                            new_headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
                            kwargs["headers"] = new_headers
                    elif "application/x-www-form-urlencoded" in ct_lower:
                        if isinstance(body, dict):
                            kwargs["data"] = body
                        elif isinstance(body, list):
                            kwargs["data"] = {str(i): v for i, v in enumerate(body)}
                        else:
                            kwargs["content"] = str(body)
                    elif "application/json" in ct_lower or not ct_lower:
                        if isinstance(body, (dict, list)):
                            kwargs["json"] = body
                        else:
                            kwargs["content"] = str(body)
                    else:
                        if isinstance(body, (dict, list)):
                            kwargs["json"] = body
                        else:
                            kwargs["content"] = str(body)
                final_headers = kwargs.get("headers", headers) or headers
                result.request_headers = dict(final_headers)
                response = await client.request(case.method.upper(), url, **kwargs)
                elapsed = (time.perf_counter() - start) * 1000
                result.status_code = response.status_code
                result.elapsed_ms = elapsed
                result.response_headers = dict(response.headers)
                try:
                    result.response_body = response.json()
                except Exception:
                    result.response_body = response.text
                if response.status_code >= 500 and attempt < case.retries:
                    await asyncio.sleep(case.retry_interval)
                    result.retries += 1
                    continue
                break
            except (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError) as exc:
                last_exception = exc
                if attempt < case.retries:
                    await asyncio.sleep(case.retry_interval)
                    result.retries += 1
                else:
                    result.elapsed_ms = 0.0
                    result.error_message = f"network error: {exc}"
                    result.status = "error"
                    return result
            except Exception as exc:
                last_exception = exc
                result.error_message = f"unexpected error: {exc}"
                result.status = "error"
                return result

        if result.status == "error":
            return result

        assertion_results = run_assertions(
            case.assertions, result.status_code, result.response_headers, result.response_body
        )
        result.assertion_results = assertion_results
        result.passed = sum(1 for a in assertion_results if a.passed)
        result.failed = sum(1 for a in assertion_results if not a.passed)

        if result.failed > 0:
            result.status = "failed"
        else:
            result.status = "passed"

        if result.status == "passed":
            extracted = perform_extracts(case.extracts, result.response_body)
            result.extracted = extracted
            self.context.update(extracted)

        if case.id in self.stats.baselines:
            baseline = self.stats.baselines[case.id]
            p95 = baseline.get("p95", 0)
            if p95 > 0 and result.elapsed_ms > p95 * 1.5:
                result.warning = (
                    f"响应时间 {result.elapsed_ms:.0f}ms 超过基线 P95 {p95:.0f}ms 的 150%"
                )

        return result

    def _build_dependency_graph(self) -> dict[str, set[str]]:
        graph: dict[str, set[str]] = {}
        for case in self.cases:
            graph[case.id] = set()
            for dep in case.depends_on:
                if dep in self._case_map:
                    graph[case.id].add(dep)
        return graph

    def _topological_levels(self) -> list[set[str]]:
        graph = self._build_dependency_graph()
        remaining = dict(graph)
        levels: list[set[str]] = []
        while remaining:
            current_level: set[str] = set()
            for cid, deps in remaining.items():
                if not deps:
                    current_level.add(cid)
            if not current_level:
                current_level = set(remaining.keys())
                levels.append(current_level)
                break
            levels.append(current_level)
            for cid in current_level:
                del remaining[cid]
            for deps in remaining.values():
                deps -= current_level
        return levels

    async def run(self) -> ExecutionStats:
        self.stats.start_time = time.perf_counter()
        self.stats.total = len(self.cases)
        levels = self._topological_levels()
        timeout = httpx.Timeout(60.0, connect=30.0)
        limits = httpx.Limits(max_connections=20, max_keepalive_connections=10)
        async with httpx.AsyncClient(timeout=timeout, limits=limits, verify=False) as client:
            for level in levels:
                level_cases = [self._case_map[cid] for cid in level if cid in self._case_map]
                tasks = [self._execute_single(case, client) for case in level_cases]
                level_results = await asyncio.gather(*tasks)
                for r in level_results:
                    self._result_map[r.case_id] = r
                    self.results.append(r)
                    if r.status == "passed":
                        self.stats.passed += 1
                    elif r.status == "failed":
                        self.stats.failed += 1
                    elif r.status == "error":
                        self.stats.errored += 1
                    if self.progress_cb:
                        try:
                            self.progress_cb(r)
                        except Exception:
                            pass
        self.stats.end_time = time.perf_counter()
        self.stats.results = self.results
        return self.stats


def load_baseline(path: str | Path) -> dict[str, dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return {}
    with open(p, "r", encoding="utf-8") as f:
        data = json.load(f)
    results = data.get("results", [])
    return {r["case_id"]: r for r in results}


def compare_with_baseline(
    stats: ExecutionStats, baseline: dict[str, dict[str, Any]]
) -> None:
    for r in stats.results:
        prev = baseline.get(r.case_id)
        if not prev:
            r.compared_status = "new"
            continue
        prev_status = prev.get("status")
        if prev_status == r.status:
            r.compared_status = "unchanged"
        elif prev_status in ("passed",) and r.status in ("failed", "error"):
            r.compared_status = "regressed"
        elif prev_status in ("failed", "error") and r.status == "passed":
            r.compared_status = "fixed"
        else:
            r.compared_status = "changed"


def save_run_result(stats: ExecutionStats, path: str | Path) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "start_time": stats.start_time,
        "end_time": stats.end_time,
        "duration": stats.duration,
        "total": stats.total,
        "passed": stats.passed,
        "failed": stats.failed,
        "errored": stats.errored,
        "percentiles": stats.get_percentiles(),
        "results": [
            {
                "case_id": r.case_id,
                "case_name": r.case_name,
                "method": r.method,
                "url": r.url,
                "status": r.status,
                "status_code": r.status_code,
                "elapsed_ms": r.elapsed_ms,
                "passed": r.passed,
                "failed": r.failed,
                "retries": r.retries,
                "error_message": r.error_message,
                "request_body": r.request_body,
                "request_headers": r.request_headers,
                "request_params": r.request_params,
                "request_content_type": r.request_content_type,
                "response_body": r.response_body,
                "response_headers": r.response_headers,
                "warning": r.warning,
                "compared_status": r.compared_status,
                "extracted": r.extracted,
                "assertion_results": [
                    {
                        "passed": a.passed,
                        "message": a.message,
                        "expected": a.expected,
                        "actual": a.actual,
                    }
                    for a in r.assertion_results
                ],
            }
            for r in stats.results
        ],
    }
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def deep_copy_cases(cases: list[TestCase]) -> list[TestCase]:
    return [TestCase.model_validate(copy.deepcopy(c.model_dump())) for c in cases]
