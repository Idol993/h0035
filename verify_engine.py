from __future__ import annotations

import asyncio
import json
import shutil
import sys
import time
from pathlib import Path

from apitest.engine import (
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
    get_by_json_path,
    load_cases,
    load_env,
    render_with_context,
    run_assertions,
    perform_extracts,
    save_run_result,
    _prepare_multipart,
)
from apitest.reporter import (
    _content_type_label,
    _sanitize_body_for_display,
    generate_reports,
    load_trend_runs,
    _compute_consecutive_failures,
    _compute_recovered,
    generate_trend_reports,
    print_console_table,
    render_junit_xml,
    render_markdown,
    TrendRun,
)
from apitest.cli import (
    _build_servers,
    _convert_swagger_body_to_request_body,
    _generate_cases_from_openapi,
    _report_single,
    _report_trend,
)


def test_jsonpath():
    data = {"code": 0, "data": {"token": "abc123", "user": {"id": 1}}, "list": [{"a": 1}, {"a": 2}]}
    ok, val = get_by_json_path(data, "$.code")
    assert ok and val == 0
    ok, val = get_by_json_path(data, "$.data.token")
    assert ok and val == "abc123"
    ok, _ = get_by_json_path(data, "$.notexist")
    assert not ok
    print("✓ JSONPath tests passed")


def test_variable_render():
    ctx = {"base_url": "https://example.com", "token": "xyz"}
    result = render_with_context("{{base_url}}/api/users", ctx)
    assert result == "https://example.com/api/users"
    result = render_with_context({"Authorization": "Bearer {{token}}"}, ctx)
    assert result == {"Authorization": "Bearer xyz"}
    print("✓ Variable render tests passed")


def test_assertions():
    assertions = CaseAssertion(
        status_code=200,
        json_paths=[JsonPathAssertion(path="$.code", value=0)],
    )
    results = run_assertions(assertions, 200, {}, {"code": 0})
    assert all(r.passed for r in results)
    fail_assertions = CaseAssertion(status_code=200)
    results = run_assertions(fail_assertions, 500, {}, None)
    assert any(not r.passed for r in results)
    print("✓ Assertion tests passed")


def test_schema_non_json_response():
    assertions = CaseAssertion(
        status_code=200,
        json_schema={"type": "object"},
        json_paths=[JsonPathAssertion(path="$.code", value=0)],
    )
    results = run_assertions(assertions, 200, {"content-type": "text/html"}, "<html>Not JSON</html>")
    failed = [r for r in results if not r.passed]
    assert len(failed) >= 2
    schema_fail = [r for r in failed if "json schema" in r.message.lower() and "not json" in r.message.lower()]
    assert schema_fail
    jp_fail = [r for r in failed if "json path" in r.message.lower() and "not json" in r.message.lower()]
    assert jp_fail
    print("✓ Non-JSON response schema check tests passed")


def test_content_type_label():
    assert _content_type_label("application/json") == "JSON"
    assert _content_type_label("application/x-www-form-urlencoded") == "Form"
    assert _content_type_label("multipart/form-data") == "Multipart"
    assert _content_type_label("text/plain") == "text/plain"
    assert _content_type_label("") == ""
    print("✓ Content type label tests passed")


def test_sanitize_body_multipart():
    import tempfile
    tmp = tempfile.NamedTemporaryFile(suffix=".txt", delete=False, mode="w")
    tmp.write("test content")
    tmp.close()
    body = {
        "name": "test",
        "avatar": f"file://{tmp.name}",
        "photo": tmp.name,
        "tags": ["a", "b"],
    }
    sanitized = _sanitize_body_for_display(body, "multipart/form-data")
    assert sanitized["name"] == "test"
    assert sanitized["avatar"].startswith("<file:"), f"expected <file:...>, got {sanitized['avatar']}"
    assert sanitized["photo"].startswith("<file:"), f"expected <file:...>, got {sanitized['photo']}"
    assert sanitized["tags"] == ["a", "b"]

    json_sanitized = _sanitize_body_for_display(body, "application/json")
    assert json_sanitized["avatar"] == f"file://{tmp.name}", "json body should not sanitize file paths"
    Path(tmp.name).unlink()
    print("✓ Multipart body sanitize tests passed")


def test_prepare_multipart():
    import tempfile
    tmp = tempfile.NamedTemporaryFile(suffix=".txt", delete=False, mode="w")
    tmp.write("hello")
    tmp.close()
    body = {
        "name": "test",
        "file": f"file://{tmp.name}",
        "photo": tmp.name,
        "tags": ["a"],
    }
    files, form_data = _prepare_multipart(body)
    assert "file" in files, f"file field should be in files, got {list(files.keys())}"
    assert "photo" in files, f"photo field should be in files, got {list(files.keys())}"
    assert files["file"][0] == Path(tmp.name).name
    assert files["photo"][0] == Path(tmp.name).name
    assert form_data["name"] == "test"
    assert form_data["tags"] == '["a"]'
    Path(tmp.name).unlink()
    print("✓ Prepare multipart tests passed")


def test_save_restore_full_fields():
    results = [
        CaseResult(
            case_id="1",
            case_name="创建用户",
            method="POST",
            url="/api/users",
            status="failed",
            status_code=400,
            elapsed_ms=65,
            passed=0,
            failed=2,
            request_body={"name": ""},
            request_headers={"Content-Type": "application/json", "Authorization": "Bearer abc"},
            request_params={"page": 1, "size": 20},
            request_content_type="application/json",
            response_body={"code": 400, "message": "name is required"},
            response_headers={"content-type": "application/json", "x-request-id": "req-123"},
            error_message="",
            assertion_results=[
                AssertionResult(passed=False, message="status code mismatch", expected=200, actual=400),
                AssertionResult(passed=False, message="$.code value mismatch", expected=0, actual=400),
            ],
            warning="响应时间超标",
        ),
        CaseResult(
            case_id="2",
            case_name="删除用户",
            method="DELETE",
            url="/api/users/1",
            status="error",
            status_code=None,
            elapsed_ms=0,
            passed=0,
            failed=0,
            request_headers={"Authorization": "Bearer abc"},
            request_params={},
            request_content_type="",
            error_message="Connection timeout",
            assertion_results=[],
        ),
    ]
    stats = ExecutionStats(
        total=2, passed=0, failed=1, errored=1,
        start_time=time.time(), end_time=time.time() + 2.5,
        results=results,
    )

    test_dir = Path("./reports/test_full_fields")
    test_dir.mkdir(exist_ok=True, parents=True)
    run_json = test_dir / "last_run.json"
    save_run_result(stats, run_json)

    with open(run_json, "r", encoding="utf-8") as f:
        saved = json.load(f)

    r1 = saved["results"][0]
    assert r1["request_headers"] == {"Content-Type": "application/json", "Authorization": "Bearer abc"}, "request_headers not saved"
    assert r1["request_params"] == {"page": 1, "size": 20}, "request_params not saved"
    assert r1["request_content_type"] == "application/json", "request_content_type not saved"
    assert r1["response_headers"] == {"content-type": "application/json", "x-request-id": "req-123"}, "response_headers not saved"
    assert r1["assertion_results"][0]["expected"] == 200
    assert r1["assertion_results"][0]["actual"] == 400

    r2 = saved["results"][1]
    assert r2["error_message"] == "Connection timeout"
    assert r2["request_headers"] == {"Authorization": "Bearer abc"}

    outputs = generate_reports(stats, output_dir=test_dir, formats=["html", "junit", "md"])
    assert outputs["html"].exists()
    assert outputs["junit"].exists()
    assert outputs["markdown"].exists()

    html_content = outputs["html"].read_text(encoding="utf-8")
    assert "Query参数" in html_content, "HTML should show query params"
    assert "请求Headers" in html_content, "HTML should show request headers"
    assert "响应Headers" in html_content, "HTML should show response headers"
    assert "JSON" in html_content, "HTML should show content type label"

    junit_content = outputs["junit"].read_text(encoding="utf-8")
    assert "Query参数" in junit_content, "JUnit should contain query params"
    assert "请求Headers" in junit_content, "JUnit should contain request headers"
    assert "期望: 200" in junit_content or "期望" in junit_content, "JUnit should contain expected/actual"
    assert "Connection timeout" in junit_content, "JUnit should contain error message"

    md_content = outputs["markdown"].read_text(encoding="utf-8")
    assert "请求Headers" in md_content, "Markdown should show request headers"
    assert "Query参数" in md_content, "Markdown should show query params"
    assert "响应Headers" in md_content, "Markdown should show response headers"
    assert "JSON" in md_content, "Markdown should show content type"
    print("✓ Save and restore full fields tests passed")


def test_trend_analysis():
    test_dir = Path("./reports/test_trend")
    test_dir.mkdir(exist_ok=True, parents=True)

    for i in range(5):
        run_dir = test_dir / f"run_{i:03d}"
        run_dir.mkdir(exist_ok=True)
        is_failed = i < 4
        data = {
            "start_time": time.time() - (5 - i) * 3600,
            "end_time": time.time() - (5 - i) * 3600 + 2.5,
            "duration": 2.5 + i * 0.1,
            "total": 10,
            "passed": 7 if is_failed else 10,
            "failed": 3 if is_failed else 0,
            "errored": 0,
            "results": [
                {"case_id": "login", "status": "passed"},
                {"case_id": "create_user", "status": "failed" if is_failed else "passed"},
                {"case_id": "delete_user", "status": "failed" if (i < 2) else "passed"},
                {"case_id": "get_users", "status": "passed"},
            ],
        }
        with open(run_dir / "last_run.json", "w", encoding="utf-8") as f:
            json.dump(data, f)

    runs = load_trend_runs(str(test_dir))
    assert len(runs) == 5, f"should load 5 runs, got {len(runs)}"

    runs_last3 = load_trend_runs(str(test_dir), last_n=3)
    assert len(runs_last3) == 3, f"should load 3 runs, got {len(runs_last3)}"

    consecutive = _compute_consecutive_failures(runs)
    cf_ids = [c["case_id"] for c in consecutive]
    assert "create_user" not in cf_ids, "create_user should not be consecutive failure (last run passed)"

    recovered = _compute_recovered(runs)
    recovered_ids = [r["case_id"] for r in recovered]
    assert "create_user" in recovered_ids, f"create_user should be recovered, got {recovered_ids}"

    outputs = generate_trend_reports(runs, output_dir=test_dir, formats=["html", "md"])
    assert outputs["html"].exists()
    assert outputs["markdown"].exists()

    trend_html = outputs["html"].read_text(encoding="utf-8")
    assert "趋势报告" in trend_html
    assert "通过率" in trend_html

    trend_md = outputs["markdown"].read_text(encoding="utf-8")
    assert "已恢复接口" in trend_md, f"Markdown trend should mention recovered interfaces"
    assert "create_user" in trend_md, f"create_user should be in recovered list"
    print("✓ Trend analysis tests passed")


def test_swagger2_full_generation():
    with open("sample_swagger2.json", "r", encoding="utf-8") as f:
        spec = json.load(f)
    cases = _generate_cases_from_openapi(spec)
    assert len(cases) >= 12
    login_success = [c for c in cases if c.id == "auth_login_swagger_success"][0]
    assert login_success.url == "https://api.example.com/api/v2/auth/login"
    assert login_success.headers.get("Content-Type") == "application/json"
    create_user_success = [c for c in cases if c.id == "create_user_swagger_success"][0]
    assert create_user_success.headers.get("Content-Type") == "application/x-www-form-urlencoded"
    print(f"✓ Full Swagger 2.0 generation tests passed ({len(cases)} cases)")


def test_mock_engine():
    case1 = TestCase(
        id="login", name="登录", method="POST",
        url="{{base_url}}/login",
        body={"username": "admin", "password": "123456"},
        assertions=CaseAssertion(status_code=200),
        extracts=[ExtractRule(name="token", json_path="$.data.token")],
    )
    case2 = TestCase(
        id="get_profile", name="获取资料", method="GET",
        url="{{base_url}}/profile",
        headers={"Authorization": "Bearer {{token}}"},
        depends_on=["login"],
        assertions=CaseAssertion(status_code=200),
    )
    env = Environment(variables={"base_url": "https://api.example.com"})
    engine = TestEngine(cases=[case1, case2], env=env)
    engine.context["token"] = "extracted-token"
    rendered = render_with_context({"headers": case2.headers}, engine.context)
    assert rendered["headers"]["Authorization"] == "Bearer extracted-token"
    levels = engine._topological_levels()
    assert len(levels) == 2
    assert "login" in levels[0]
    assert "get_profile" in levels[1]
    print("✓ Mock engine tests passed")


def test_report_auto_detect():
    test_dir = Path("./reports/test_auto_detect")
    if test_dir.exists():
        shutil.rmtree(test_dir)
    test_dir.mkdir(parents=True)

    for i in range(3):
        run_dir = test_dir / f"run_{i:03d}"
        run_dir.mkdir()
        data = {
            "start_time": time.time() - (3 - i) * 3600,
            "end_time": time.time() - (3 - i) * 3600 + 1.0,
            "duration": 1.0,
            "total": 5,
            "passed": 5 - i,
            "failed": i,
            "errored": 0,
            "results": [
                {"case_id": "login", "status": "passed"},
                {"case_id": "create_user", "status": "failed" if i > 0 else "passed"},
                {"case_id": "get_users", "status": "passed"},
            ],
        }
        with open(run_dir / "last_run.json", "w", encoding="utf-8") as f:
            json.dump(data, f)

    runs = load_trend_runs(str(test_dir))
    assert len(runs) == 3, f"auto-detect should find 3 runs, got {len(runs)}"

    single_dir = test_dir / "single_run"
    single_dir.mkdir()
    single_data = {
        "start_time": time.time(),
        "end_time": time.time() + 1.0,
        "duration": 1.0,
        "total": 3,
        "passed": 3,
        "failed": 0,
        "errored": 0,
        "results": [
            {"case_id": "login", "status": "passed", "method": "POST", "url": "/login",
             "case_name": "登录", "elapsed_ms": 100, "passed": 1, "failed": 0,
             "retries": 0, "error_message": "", "request_headers": {},
             "request_params": {}, "request_content_type": "",
             "response_headers": {}, "warning": "", "extracted": {},
             "assertion_results": []},
        ],
    }
    single_json = single_dir / "last_run.json"
    with open(single_json, "w", encoding="utf-8") as f:
        json.dump(single_data, f)

    print("✓ Report auto-detect tests passed")


def test_clean_dry_run():
    test_dir = Path("./reports/test_clean")
    if test_dir.exists():
        shutil.rmtree(test_dir)
    test_dir.mkdir(parents=True)

    for i in range(5):
        run_dir = test_dir / f"run_{i:03d}"
        run_dir.mkdir()
        data = {
            "start_time": time.time() - (5 - i) * 3600,
            "end_time": time.time() - (5 - i) * 3600 + 1.0,
            "duration": 1.0,
            "total": 5,
            "passed": 5,
            "failed": 0,
            "errored": 0,
            "results": [],
        }
        with open(run_dir / "last_run.json", "w", encoding="utf-8") as f:
            json.dump(data, f)

    subdirs_before = [d for d in test_dir.iterdir() if d.is_dir()]
    assert len(subdirs_before) == 5

    import subprocess
    env = {**__import__("os").environ, "PYTHONIOENCODING": "utf-8"}
    result = subprocess.run(
        [sys.executable, "-m", "apitest.cli", "clean", "-r", str(test_dir),
         "--keep-last", "3", "--dry-run"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env,
    )
    assert result.returncode == 0, f"clean --dry-run failed: {result.stderr}"
    assert "dry-run" in result.stdout or "dry-run" in result.stderr, "dry-run output should mention dry-run mode"

    subdirs_after = [d for d in test_dir.iterdir() if d.is_dir()]
    assert len(subdirs_after) == 5, "dry-run should not delete anything"

    result2 = subprocess.run(
        [sys.executable, "-m", "apitest.cli", "clean", "-r", str(test_dir),
         "--keep-last", "3"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env,
    )
    assert result2.returncode == 0, f"clean failed: {result2.stderr}"

    subdirs_final = [d for d in test_dir.iterdir() if d.is_dir()]
    assert len(subdirs_final) == 3, f"should keep 3, got {len(subdirs_final)}"

    print("✓ Clean dry-run tests passed")


def main():
    tests = [
        test_jsonpath,
        test_variable_render,
        test_assertions,
        test_schema_non_json_response,
        test_content_type_label,
        test_sanitize_body_multipart,
        test_prepare_multipart,
        test_save_restore_full_fields,
        test_trend_analysis,
        test_swagger2_full_generation,
        test_mock_engine,
        test_report_auto_detect,
        test_clean_dry_run,
    ]
    failed = []
    for t in tests:
        try:
            t()
        except AssertionError as e:
            failed.append((t.__name__, str(e)))
            print(f"✗ {t.__name__} FAILED: {e}")
        except Exception as e:
            failed.append((t.__name__, repr(e)))
            print(f"✗ {t.__name__} ERROR: {repr(e)}")

    print()
    if failed:
        print(f"FAILED: {len(failed)}/{len(tests)}")
        for name, msg in failed:
            print(f"  - {name}: {msg}")
        return 1
    print(f"All {len(tests)} tests passed!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
