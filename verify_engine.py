import asyncio
import sys
import time

from apitest.engine import (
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
)
from apitest.reporter import (
    generate_reports,
    print_console_table,
    render_junit_xml,
    render_markdown,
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


def test_mock_engine():
    """Test the engine with a mock HTTP client scenario - focus on data flow logic"""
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

    outputs = generate_reports(stats, output_dir="./reports/test_output", formats=["html", "junit", "md"])
    assert "html" in outputs and outputs["html"].exists()
    assert "junit" in outputs and outputs["junit"].exists()
    assert "markdown" in outputs and outputs["markdown"].exists()
    print("✓ Stats and reports tests passed")


def main():
    tests = [
        test_jsonpath,
        test_variable_render,
        test_assertions,
        test_extracts,
        test_case_loading,
        test_mock_engine,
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
