# Requirement — Openclaw API 调度 Skill

## 目标

开发一个给 Openclaw 用的强壮 API 调度 Skill。所有逻辑封装在 Python 内部，不依赖外部网关。

---

## 核心功能

### F1 · 智能路由

根据任务类型路由到不同模型：

| 任务类型               | 路由目标                                          | 说明           |
| ---------------------- | ------------------------------------------------- | -------------- |
| `traverse` 遍历型任务  | 快速 / 低成本模型（如 gpt-4o-mini、gemini-flash） | 大批量浅层请求 |
| `architect` 架构型任务 | 高能力模型（如 gpt-4o、claude-3-opus）            | 少量深度推理   |

路由规则在 `config.yaml` 中声明，可扩展。

### F2 · 自动重试与静默切换

遇到以下错误时触发重试机制：

| 触发条件   | HTTP 状态码 / 错误类型            |
| ---------- | --------------------------------- |
| 额度耗尽   | `429 Too Many Requests`           |
| 服务端错误 | `500`, `502`, `503`, `504`        |
| 连接失败   | `ConnectionError`, `TimeoutError` |

**不可重试错误**（直接报错，不重试）：

| 条件               | 说明                                         |
| ------------------ | -------------------------------------------- |
| `400 Bad Request`  | 请求体格式错误                               |
| `401 Unauthorized` | API Key 模式下 Key 无效（OAuth 模式下见 F7） |
| `403 Forbidden`    | 权限不足                                     |

> **注意**：OAuth 模式下 `401` 不是终止错误，而是触发 **token refresh**，刷新后自动重试。

#### 重试参数（具体值）

| 参数              | 值    | 说明                                        |
| ----------------- | ----- | ------------------------------------------- |
| `max_retries`     | 3     | 同一凭据最大重试次数                        |
| `backoff_base`    | 2.0   | 指数退避基数（秒）                          |
| `backoff_factor`  | 2     | 退避指数因子：delay = base × factor^attempt |
| `backoff_max`     | 30.0  | 单次等待上限（秒）                          |
| `jitter`          | ±20%  | 随机抖动，避免 thundering herd              |
| `connect_timeout` | 5.0   | TCP 连接超时（秒），超时即 fail-fast        |
| `read_timeout`    | 120.0 | 读取超时（秒）                              |

#### 三层循环逻辑（含 OAuth）

```
外层循环: fallback_chain 中的每个模型
  中层循环: 该模型的每个可用凭据（API Key 或 OAuth Account）
    内层循环: max_retries 次指数退避
      OAuth 401 → 自动 refresh_token → 不消耗重试次数
      成功 → 返回
      可重试错误 (429/5xx) → sleep(backoff) → 重试
      不可重试错误 (400/403) → 跳过此凭据
    所有重试耗尽 → 切换下一个凭据
  所有凭据耗尽 → 静默切换下一个模型
所有模型耗尽 → 抛出最终异常
```

### F3 · 凭据健康度持久化

- 使用 SQLite 追踪每个凭据（API Key / OAuth Account）的失败次数、剩余配额
- 连续失败 ≥ 5 次的凭据标记为不健康，跳过
- OAuth token 的 `access_token`、`refresh_token`、`expires_at` 也存 SQLite
- 不使用全局变量，重启后状态不丢失

### F4 · Prompt Caching

- Claude：默认注入 `anthropic-beta: prompt-caching-2024-07-31` 头
- Gemini：通过 `cachedContents` API 缓存长上下文
- 由 `CachePolicy.enabled` 控制开关

### F5 · 流式响应

- 大型响应使用 `async generator` 逐块 yield
- 禁止一次性加载完整响应到内存

### F6 · 全异步

- 网络层必须基于 `asyncio` + `aiohttp`
- 严禁使用同步阻塞库（requests 等）
- 全局连接池复用 TCP 连接

### F7 · OAuth 多账号支持

支持通过 OAuth session token（如 OpenClaw 方式）登录多个账号，额度耗尽自动切换。

#### 双认证模式

| 认证方式  | 凭据格式                         | 请求头                                 | 有效期     |
| --------- | -------------------------------- | -------------------------------------- | ---------- |
| `API_KEY` | `sk-...`                         | `Authorization: Bearer sk-...`         | 永久       |
| `OAUTH`   | `access_token` + `refresh_token` | `Authorization: Bearer <access_token>` | 有过期时间 |

#### OAuth 特有逻辑

- **Token 过期检测**：每次请求前检查 `expires_at`，过期前 60 秒主动 refresh
- **401 自动刷新**：收到 401 时触发 `refresh_token` 流程，刷新后重试，不消耗重试次数
- **Refresh 失败**：标记该账号为不健康，切换下一个账号
- **Token 持久化**：`access_token`、`refresh_token`、`expires_at` 存 SQLite，重启后不丢失

#### `.env` 配置示例

```bash
# API Key 模式
OPENAI_API_KEY_1=sk-xxxxxxxx

# OAuth 模式 — 多账号
OAUTH_ACCOUNT_1_ACCESS=eyJhbG...
OAUTH_ACCOUNT_1_REFRESH=rt-xxxxxxxx
OAUTH_ACCOUNT_2_ACCESS=eyJhbG...
OAUTH_ACCOUNT_2_REFRESH=rt-xxxxxxxx
```
