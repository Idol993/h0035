# API 自动化测试报告

生成时间: 2026-06-20 01:05:53
总耗时: 2.50s

## 汇总

| 指标 | 数值 |
| --- | --- |
| 总用例数 | 2 |
| 通过 | ✅ 0 |
| 失败 | ❌ 1 |
| 错误 | ⚠️ 1 |
| 通过率 | 0.0% |

## 用例结果

| 状态 | 用例 | 方法 | URL | 状态码 | 耗时(ms) |
| --- | --- | --- | --- | --- | --- |
| ❌ | 创建用户 (1) | POST | /api/users | 400 | 65 |
| ⚠️ | 删除用户 (2) | DELETE | /api/users/1 | - | 0 |

## 失败详情

### ❌ 创建用户

- 用例ID: `1`
- 请求: `POST /api/users`
- 状态码: `400`
- 请求体类型: `JSON`

**Query参数:**
```json
{
  "page": 1,
  "size": 20
}
```

**请求Headers:**
```json
{
  "Content-Type": "application/json",
  "Authorization": "Bearer abc"
}
```

**请求体:**
```json
{
  "name": ""
}
```

**响应体:**
```json
{
  "code": 400,
  "message": "name is required"
}
```

**响应Headers:**
```json
{
  "content-type": "application/json",
  "x-request-id": "req-123"
}
```

**失败断言:**
- ❌ status code mismatch (期望: `200`, 实际: `400`)
- ❌ $.code value mismatch (期望: `0`, 实际: `400`)

### ❌ 删除用户

- 用例ID: `2`
- 请求: `DELETE /api/users/1`
- 状态码: `-`
- 错误信息: Connection timeout

**请求Headers:**
```json
{
  "Authorization": "Bearer abc"
}
```