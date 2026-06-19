from __future__ import annotations

import asyncio
import json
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
)
from apitest.reporter import (
    generate_reports,
    print_console_table,
    render_junit_xml,
    render_markdown,
)
from apitest.cli import (
    _build_servers,
    _convert_swagger_body_to_request_body,
    _generate_cases_from_openapi,
    _generate_success_case,
)


def test_jsonpath():
    data = {"code": 0, "data": {"token": "abc123", "user": {"id": 1, "name": "test"}}, "list": [{"a": 1}, {"a": 2}]}
    ok, val = get_by_json_path(data, "$.code")
    assert ok and val == 0, f"$.code failed: {val}"
    ok, val = get_by_json_path(data, "$.data.token")
    assert ok and val == "abc123", f"$.data.token failed: {val}"
    ok, val = get_by_json_path(data, "$.data.user.id")
    assert ok and val == 1, f"$.data.user.id failed: {val}"
    ok, val = get_by_json_path(data, "$.list[1].a")
    assert ok and val == 2, f"$.list[1].a failed: {val}"
    ok, _ = get_by_json_path(data, "$.notexist")
    assert not ok, "$.notexist should not exist"
    print("✓ JSONPath tests passed")


def test_variable_render():
    ctx = {"base_url": "https://example.com", "token": "xyz"}
    result = render_with_context("{{base_url}}/api/users", ctx)
    assert result == "https://example.com/api/users", f"got {result}"
    result = render_with_context({"Authorization": "Bearer {{token}}"}, ctx)
    assert result == {"Authorization": "Bearer xyz"}, f"got {result}"
    result = render_with_context([1, "{{token}}", 3], ctx)
    assert result == [1, "xyz", 3], f"got {result}"
    result = render_with_context("no vars", ctx)
    assert result == "no vars", f"got {result}"
    print("✓ Variable render tests passed")


def test_assertions():
    assertions = CaseAssertion(
        status_code=200,
        headers=[HeaderAssertion(name="content-type")],
        json_paths=[
            JsonPathAssertion(path="$.code", value=0),
            JsonPathAssertion(path="$.data.token", exists=True),
            JsonPathAssertion(path="$.data.user.id", type="integer"),
        ],
    )
    results = run_assertions(
        assertions,
        200,
        {"content-type": "application/json"},
        {"code": 0, "data": {"token": "abc", "user": {"id": 1}}},
    )
    all_passed = all(r.passed for r in results)
    assert all_passed, f"assertions failed: {[r.message for r in results if not r.passed]}"

    fail_assertions = CaseAssertion(status_code=200)
    results = run_assertions(fail_assertions, 500, {}, None)
    assert any(not r.passed for r in results), "should have failed status"
    print("✓ Assertion tests passed")


def test_schema_non_json_response():
    """测试需求4：配置了JSON Schema的用例遇到非JSON响应时应该明确判失败"""
    assertions = CaseAssertion(
        status_code=200,
        json_schema={"type": "object", "properties": {"code": {"type": "integer"}}},
        json_paths=[JsonPathAssertion(path="$.code", value=0)],
    )
    results = run_assertions(
        assertions,
        200,
        {"content-type": "text/html"},
        "<html>Not JSON</html>",
    )
    failed = [r for r in results if not r.passed]
    assert len(failed) >= 2, f"should have at least 2 failures, got {len(failed)}: {[r.message for r in failed]}"
    schema_fail = [r for r in failed if "json schema" in r.message.lower()]
    assert schema_fail, "should have json schema failure"
    assert "not JSON" in schema_fail[0].message, f"message should mention not JSON: {schema_fail[0].message}"
    jp_fail = [r for r in failed if "json path" in r.message.lower()]
    assert jp_fail, "should have json path failure"
    print("✓ Non-JSON response schema check tests passed")


def test_extracts():
    extracts = [ExtractRule(name="token", json_path="$.data.token")]
    data = {"data": {"token": "my-secret-token"}}
    result = perform_extracts(extracts, data)
    assert result.get("token") == "my-secret-token", f"got {result}"
    print("✓ Extract tests passed")


def test_case_loading():
    env = load_env("staging.yaml")
    assert env.variables.get("base_url") == "https://api.staging.example.com", env.variables
    cases = load_cases("cases/demo.yaml")
    assert len(cases) > 0, "should load cases"
    assert cases[0].id == "auth_login_success"
    print(f"✓ Case loading tests passed ({len(cases)} cases loaded)")


def test_swagger2_servers():
    """测试需求1：Swagger 2.0的host/basePath/schemes能正确构建base URL"""
    swagger_spec = {
        "swagger": "2.0",
        "host": "api.example.com",
        "basePath": "/api/v2",
        "schemes": ["https"],
        "paths": {},
    }
    servers = _build_servers(swagger_spec)
    assert len(servers) == 1
    assert servers[0] == "https://api.example.com/api/v2", f"got {servers[0]}"

    swagger_spec_no_host = {"swagger": "2.0", "paths": {}}
    servers = _build_servers(swagger_spec_no_host)
    assert servers[0] == "{{base_url}}", f"got {servers[0]}"

    openapi3_spec = {
        "openapi": "3.0.0",
        "servers": [{"url": "https://api.example.com/v1"}],
        "paths": {},
    }
    servers = _build_servers(openapi3_spec)
    assert servers[0] == "https://api.example.com/v1", f"got {servers[0]}"
    print("✓ Swagger 2.0 servers tests passed")


def test_swagger_body_conversion():
    """测试需求1：Swagger 2.0的body参数和formData参数能正确转换"""
    spec = {}
    body_params = [
        {
            "in": "body",
            "name": "body",
            "required": True,
            "schema": {
                "type": "object",
                "required": ["username", "password"],
                "properties": {
                    "username": {"type": "string"},
                    "password": {"type": "string"},
                },
            },
        }
    ]
    other, request_body = _convert_swagger_body_to_request_body(spec, body_params)
    assert other == []
    assert request_body["required"] is True
    assert "application/json" in request_body["content"]
    assert request_body["content"]["application/json"]["schema"]["required"] == ["username", "password"]

    form_params = [
        {"in": "formData", "name": "name", "type": "string", "required": True},
        {"in": "formData", "name": "email", "type": "string", "format": "email", "required": True},
        {"in": "formData", "name": "age", "type": "integer", "default": 18, "required": False},
    ]
    other, request_body = _convert_swagger_body_to_request_body(spec, form_params)
    assert other == []
    assert request_body["required"] is True
    assert "application/x-www-form-urlencoded" in request_body["content"]
    schema = request_body["content"]["application/x-www-form-urlencoded"]["schema"]
    assert schema["properties"]["age"]["default"] == 18
    assert "name" in schema["required"]
    assert "age" not in schema["required"]
    print("✓ Swagger body/formData conversion tests passed")


def test_swagger2_full_generation():
    """测试需求1：完整Swagger 2.0文档生成用例"""
    with open("sample_swagger2.json", "r", encoding="utf-8") as f:
        spec = json.load(f)
    cases = _generate_cases_from_openapi(spec)
    assert len(cases) >= 12, f"should have at least 12 cases, got {len(cases)}"

    login_success = [c for c in cases if c.id == "auth_login_swagger_success"][0]
    assert login_success.url == "https://api.example.com/api/v2/auth/login"
    assert login_success.body == {"username": "admin", "password": "123456", "remember": False}
    assert login_success.headers.get("Content-Type") == "application/json"

    get_users_success = [c for c in cases if c.id == "get_users_swagger_success"][0]
    assert "page" in get_users_success.params
    assert get_users_success.params["page"] == 1
    assert "size" in get_users_success.params, "optional param 'size' should also be filled"
    assert get_users_success.params["size"] == 20
    assert "status" in get_users_success.params, "optional param 'status' should also be filled"
    assert get_users_success.params["status"] == "active"
    assert "X-Request-Id" in get_users_success.headers, "optional header should also be filled"
    assert get_users_success.headers["X-Request-Id"] == "auto-gen-id"

    create_user_success = [c for c in cases if c.id == "create_user_swagger_success"][0]
    assert create_user_success.headers.get("Content-Type") == "application/x-www-form-urlencoded"
    assert isinstance(create_user_success.body, dict)
    assert create_user_success.body["name"] == "test_string"
    assert create_user_success.body["email"] == "test@example.com"
    assert create_user_success.body["role"] == "admin"
    assert create_user_success.body["age"] == 18, "optional form param 'age' should be filled"
    print(f"✓ Full Swagger 2.0 generation tests passed ({len(cases)} cases)")


def test_openapi3_optional_params():
    """测试需求1：OpenAPI 3可选参数也被填充"""
    with open("sample_openapi.json", "r", encoding="utf-8") as f:
        spec = json.load(f)
    cases = _generate_cases_from_openapi(spec)
    get_users_success = [c for c in cases if c.id == "get_users_success"][0]
    assert "page" in get_users_success.params
    assert "size" in get_users_success.params, "OpenAPI3 optional param 'size' should also be filled"
    print("✓ OpenAPI 3 optional params tests passed")


def test_mock_engine():
    case1 = TestCase(
        id="login",
        name="登录",
        method="POST",
        url="{{base_url}}/login",
        body={"username": "admin", "password": "123456"},
        assertions=CaseAssertion(status_code=200),
        extracts=[ExtractRule(name="token", json_path="$.data.token")],
    )
    case2 = TestCase(
        id="get_profile",
        name="获取个人资料",
        method="GET",
        url="{{base_url}}/profile",
        headers={"Authorization": "Bearer {{token}}"},
        depends_on=["login"],
        assertions=CaseAssertion(status_code=200),
    )

    env = Environment(variables={"base_url": "https://api.example.com"})
    engine = TestEngine(cases=[case1, case2], env=env)

    rendered = render_with_context(
        {"url": case1.url, "body": case1.body, "headers": case1.headers},
        engine.context,
    )
    assert rendered["url"] == "https://api.example.com/login", rendered["url"]

    engine.context["token"] = "extracted-token"
    rendered2 = render_with_context(
        {"url": case2.url, "headers": case2.headers},
        engine.context,
    )
    assert rendered2["headers"]["Authorization"] == "Bearer extracted-token", rendered2["headers"]

    levels = engine._topological_levels()
    assert len(levels) == 2, f"should have 2 levels, got {len(levels)}"
    assert "login" in levels[0], f"login should be first, got {levels}"
    assert "get_profile" in levels[1], f"get_profile should be second, got {levels}"
    print("✓ Mock engine tests passed (data flow + dependency levels)")


def test_save_and_restore_results():
    """测试需求2：last_run.json保存完整数据，report命令可恢复"""
    results = [
        CaseResult(
            case_id="1",
            case_name="登录成功",
            method="POST",
            url="/login",
            status="passed",
            status_code=200,
            elapsed_ms=120,
            passed=3,
            failed=0,
            request_body={"username": "admin", "password": "123456"},
            response_body={"code": 0, "data": {"token": "abc123"}},
            assertion_results=[
                AssertionResult(passed=True, message="status 200 == 200"),
                AssertionResult(passed=True, message="$.code ok, value=0"),
            ],
            extracted={"token": "abc123"},
        ),
        CaseResult(
            case_id="2",
            case_name="创建用户失败",
            method="POST",
            url="/users",
            status="failed",
            status_code=400,
            elapsed_ms=65,
            passed=0,
            failed=2,
            request_body={"name": ""},
            response_body={"code": 400, "message": "name is required"},
            error_message="",
            assertion_results=[
                AssertionResult(passed=False, message="status code mismatch", expected=200, actual=400),
                AssertionResult(passed=False, message="$.code value mismatch", expected=0, actual=400),
            ],
            warning="响应时间超标",
        ),
        CaseResult(
            case_id="3",
            case_name="删除用户错误",
            method="DELETE",
            url="/users/1",
            status="error",
            status_code=None,
            elapsed_ms=0,
            passed=0,
            failed=0,
            error_message="Connection timeout",
            assertion_results=[],
        ),
    ]
    stats = ExecutionStats(
        total=3,
        passed=1,
        failed=1,
        errored=1,
        start_time=time.time(),
        end_time=time.time() + 2.5,
        results=results,
    )
    stats.results = results

    test_dir = Path("./reports/test_restore")
    test_dir.mkdir(exist_ok=True, parents=True)
    run_json = test_dir / "last_run.json"
    save_run_result(stats, run_json)

    with open(run_json, "r", encoding="utf-8") as f:
        saved = json.load(f)
    saved_results = saved.get("results", [])
    assert len(saved_results) == 3

    r1 = saved_results[0]
    assert r1.get("request_body") == {"username": "admin", "password": "123456"}, "request_body should be saved"
    assert r1.get("response_body") == {"code": 0, "data": {"token": "abc123"}}, "response_body should be saved"
    assert "assertion_results" in r1, "assertion_results should be saved"
    assert len(r1["assertion_results"]) == 2
    assert r1["assertion_results"][0]["expected"] is None
    assert r1["assertion_results"][0]["actual"] is None

    r2 = saved_results[1]
    assert r2.get("warning") == "响应时间超标", "warning should be saved"
    assert r2["assertion_results"][0]["expected"] == 200, "expected should be saved"
    assert r2["assertion_results"][0]["actual"] == 400, "actual should be saved"

    r3 = saved_results[2]
    assert r3.get("error_message") == "Connection timeout", "error_message should be saved"

    outputs = generate_reports(stats, output_dir=test_dir, formats=["html", "junit", "md"])
    assert outputs["html"].exists()
    assert outputs["junit"].exists()
    assert outputs["markdown"].exists()

    html_content = outputs["html"].read_text(encoding="utf-8")
    assert "创建用户失败" in html_content, "case name should be in html"
    assert "name is required" in html_content, "response body should be in html"
    assert "status code mismatch" in html_content, "assertion message should be in html"
    assert "Connection timeout" in html_content, "error message should be in html"
    print("✓ Save and restore results tests passed (full failure details)")


def test_stats_and_reports():
    results = [
        CaseResult(case_id="1", case_name="登录成功", method="POST", url="/login", status="passed", status_code=200, elapsed_ms=120, passed=3, failed=0),
        CaseResult(case_id="2", case_name="获取用户", method="GET", url="/users", status="passed", status_code=200, elapsed_ms=80, passed=2, failed=0),
        CaseResult(case_id="3", case_name="创建用户失败", method="POST", url="/users", status="failed", status_code=400, elapsed_ms=65, passed=0, failed=2),
        CaseResult(case_id="4", case_name="删除用户错误", method="DELETE", url="/users/1", status="error", status_code=None, elapsed_ms=0, passed=0, failed=0, error_message="timeout"),
    ]
    stats = ExecutionStats(
        total=4,
        passed=2,
        failed=1,
        errored=1,
        start_time=time.time(),
        end_time=time.time() + 2.5,
        results=results,
    )
    stats.results = results

    assert stats.pass_rate == 0.5, f"pass rate wrong: {stats.pass_rate}"
    percentiles = stats.get_percentiles()
    assert "1" in percentiles

    baseline = {"3": {"status": "passed", "elapsed_ms": 50}, "4": {"status": "error"}}
    compare_with_baseline(stats, baseline)
    regressed = [r for r in stats.results if r.compared_status == "regressed"]
    assert len(regressed) == 1 and regressed[0].case_id == "3", "case 3 should be regressed"

    outputs = generate_reports(stats, output_dir="./reports/test_output2", formats=["html", "junit", "md"])
    assert "html" in outputs and outputs["html"].exists()
    assert "junit" in outputs and outputs["junit"].exists()
    assert "markdown" in outputs and outputs["markdown"].exists()
    print("✓ Stats and reports tests passed")


def main():
    tests = [
        test_jsonpath,
        test_variable_render,
        test_assertions,
        test_schema_non_json_response,
        test_extracts,
        test_case_loading,
        test_swagger2_servers,
        test_swagger_body_conversion,
        test_swagger2_full_generation,
        test_openapi3_optional_params,
        test_mock_engine,
        test_save_and_restore_results,
        test_stats_and_reports,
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
