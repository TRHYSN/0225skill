"""
tests/test_gateway.py
=====================
针对 Gateway.dispatch 三层调度核心流程的 pytest 单元测试。

测试覆盖点（依据 requirement.md）:
  1. 正常 200 → 流式 chunk 返回
  2. 429 → 重试耗尽 → failover 到下一模型 → 成功
  3. asyncio.TimeoutError → 重试耗尽 → failover → 成功
  4. 400 不可重试 → 立即跳过该凭据
  5. 所有模型均失败 → RuntimeError
  6. 流中途断开 → StreamInterruptedError

所有网络请求均通过 unittest.mock.AsyncMock + pytest-asyncio 进行 Mock，
不发起任何真实 HTTP 连接。
"""
from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from typing import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
import pytest_asyncio

# ── 路径修正（tests/ 子目录需要能 import 上层模块）──────────────────────────
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config import (
    AuthType,
    ModelConfig,
    Provider,
    RetryPolicy,
    SkillConfig,
    TaskType,
    TimeoutPolicy,
)
from gateway import Gateway, StreamInterruptedError
from persistence import StateDB


# ══════════════════════════════════════════════════════════════════
#  Helpers / Fixtures
# ══════════════════════════════════════════════════════════════════


def _make_model(
    name: str,
    priority: int = 0,
    max_retries: int = 2,
    api_key: str = "sk-test",
) -> ModelConfig:
    """构造最小化 ModelConfig，使用内存中的假 API Key。"""
    os.environ[f"FAKE_KEY_{name.upper()}"] = api_key
    return ModelConfig(
        name=name,
        provider=Provider.OPENAI,
        model_id="gpt-4o-mini",
        auth_type=AuthType.API_KEY,
        api_key_envs=[f"FAKE_KEY_{name.upper()}"],
        base_url="https://api.fake-openai.test/v1/chat/completions",
        retry=RetryPolicy(
            max_retries=max_retries,
            backoff_base=0.01,   # 测试中不真的 sleep 太久
            backoff_factor=2,
            backoff_max=0.05,
            jitter=0.0,          # 关闭抖动，使延时可预测
        ),
        timeout=TimeoutPolicy(connect=2.0, read=5.0, total=10.0),
        priority=priority,
    )


def _make_config(*models: ModelConfig) -> SkillConfig:
    """构造包含若干 ModelConfig 的 SkillConfig。"""
    cfg = SkillConfig(
        default_model=models[0].name,
        db_path=":memory:",
    )
    for m in models:
        cfg.register(m)
    return cfg


def _mock_db() -> AsyncMock:
    """返回完全 Mock 的 StateDB，无需真实 SQLite。"""
    db = AsyncMock(spec=StateDB)
    db.connect = AsyncMock()
    db.close = AsyncMock()
    db.record_success = AsyncMock()
    db.record_failure = AsyncMock()
    db.load_oauth_tokens = AsyncMock(return_value={})
    return db


def _make_resp(status: int, chunks: list[str] | None = None) -> MagicMock:
    """
    构造一个模拟 aiohttp.ClientResponse。
    chunks 是流式 SSE 数据行列表（仅 status==200 时使用）。
    """
    resp = MagicMock(spec=aiohttp.ClientResponse)
    resp.status = status
    resp.request_info = MagicMock()
    resp.history = []
    resp.release = AsyncMock()

    if chunks is not None:
        async def _iter_any():
            for c in chunks:
                yield c.encode("utf-8")

        resp.content = MagicMock()
        resp.content.iter_any = _iter_any
    return resp


# SSE chunk 格式（OpenAI 兼容）
_CHUNK_HELLO = 'data: {"choices":[{"delta":{"content":"Hello"}}]}\n'
_CHUNK_DONE  = "data: [DONE]\n"


@asynccontextmanager
async def _gateway(config: SkillConfig, db: AsyncMock):
    """异步上下文管理器：自动调用 gw.start / gw.close，中途绕过 _restore_oauth_tokens。"""
    gw = Gateway(config, db)
    # 注入 Mock session（跳过真实 aiohttp.ClientSession 创建）
    mock_session = AsyncMock(spec=aiohttp.ClientSession)
    mock_session.closed = False
    mock_session.close = AsyncMock()
    gw._session = mock_session
    # 初始化 OAuthManager（需要 session 和 db）
    from oauth import OAuthManager
    gw.oauth = OAuthManager(db, mock_session)
    # 跳过 DB 初始化（已 mock）
    yield gw, mock_session


# ══════════════════════════════════════════════════════════════════
#  Test 1: 正常流式响应
# ══════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_dispatch_success():
    """
    场景: 第一次请求即返回 200，流式 chunk 正确 yield。
    期望: 收到 "Hello" 文本，record_success 被调用一次。
    """
    model = _make_model("gpt-primary")
    cfg = _make_config(model)
    db = _mock_db()

    resp_200 = _make_resp(200, chunks=[_CHUNK_HELLO, _CHUNK_DONE])

    async with _gateway(cfg, db) as (gw, session):
        session.post = AsyncMock(return_value=resp_200)

        chunks = []
        async for chunk in gw.dispatch({"messages": [{"role": "user", "content": "hi"}]}):
            chunks.append(chunk)

    assert "Hello" in "".join(chunks), "期望收到 'Hello' chunk"
    db.record_success.assert_awaited_once()


# ══════════════════════════════════════════════════════════════════
#  Test 2: 429 → 重试耗尽 → failover
# ══════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_dispatch_429_retries_then_failover():
    """
    场景: 第一个模型持续返回 429，耗尽全部 max_retries 次后 failover 到第二个模型。
    期望: 第二个模型成功返回，record_failure 被调用（针对第一个模型的 key），
          最终依然收到正确的流式 chunk。
    """
    model_a = _make_model("gpt-primary",   priority=0, max_retries=2)
    model_b = _make_model("gpt-secondary", priority=1, max_retries=2)
    cfg = _make_config(model_a, model_b)
    db = _mock_db()

    resp_429  = _make_resp(429)
    resp_200  = _make_resp(200, chunks=[_CHUNK_HELLO, _CHUNK_DONE])

    call_count = 0

    async def _post_side_effect(url, **kwargs):
        nonlocal call_count
        call_count += 1
        # 前几次调用（Primary 的重试），均返回 429
        if "primary" in url or call_count <= (model_a.retry.max_retries + 1):
            return resp_429
        return resp_200

    async with _gateway(cfg, db) as (gw, session):
        # 把 session.post 设置为边发边变
        # 更简单：按顺序返回: N 次 429（Primary 耗尽）+ 1 次 200（Secondary 成功）
        side_effects = [resp_429] * (model_a.retry.max_retries + 1) + [resp_200]
        session.post = AsyncMock(side_effect=side_effects)

        # 测试期间跳过真实 sleep
        with patch("gateway.asyncio.sleep", new=AsyncMock()):
            chunks = []
            async for chunk in gw.dispatch({"messages": [{"role": "user", "content": "hi"}]}):
                chunks.append(chunk)

    assert "Hello" in "".join(chunks), "failover 后应收到 Hello"
    db.record_failure.assert_awaited()   # Primary 耗尽后应记录失败


# ══════════════════════════════════════════════════════════════════
#  Test 3: TimeoutError → 重试耗尽 → failover
# ══════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_dispatch_timeout_retries_then_failover():
    """
    场景: 第一个模型抛出 asyncio.TimeoutError，耗尽重试后 failover 到第二个模型。
    期望: 最终收到正确 chunk，record_failure 对第一个模型被调用。
    """
    model_a = _make_model("gpt-primary",   priority=0, max_retries=2)
    model_b = _make_model("gpt-secondary", priority=1, max_retries=1)
    cfg = _make_config(model_a, model_b)
    db = _mock_db()

    resp_200 = _make_resp(200, chunks=[_CHUNK_HELLO, _CHUNK_DONE])

    timeout_calls = 0

    async def _post_side_effect(*args, **kwargs):
        nonlocal timeout_calls
        timeout_calls += 1
        # Primary 的所有重试都超时
        if timeout_calls <= (model_a.retry.max_retries + 1):
            raise asyncio.TimeoutError()
        return resp_200

    async with _gateway(cfg, db) as (gw, session):
        session.post = AsyncMock(side_effect=_post_side_effect)

        with patch("gateway.asyncio.sleep", new=AsyncMock()):
            chunks = []
            async for chunk in gw.dispatch({"messages": [{"role": "user", "content": "hi"}]}):
                chunks.append(chunk)

    assert "Hello" in "".join(chunks)
    # Primary 超时耗尽后记录 failure
    db.record_failure.assert_awaited()


# ══════════════════════════════════════════════════════════════════
#  Test 4: 400 不可重试 → 立即跳过凭据
# ══════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_dispatch_non_retryable_400_skips_key():
    """
    场景: 单一模型 + 两把 Key，第一把 Key 收到 400，第二把 Key 正常返回 200。
    期望: 400 不触发重试（post 只被调用 2 次: Key1→400，Key2→200），最终成功。
    """
    os.environ["FAKE_KEY_A"] = "sk-key-a"
    os.environ["FAKE_KEY_B"] = "sk-key-b"
    model = ModelConfig(
        name="gpt-dual-key",
        provider=Provider.OPENAI,
        model_id="gpt-4o-mini",
        auth_type=AuthType.API_KEY,
        api_key_envs=["FAKE_KEY_A", "FAKE_KEY_B"],
        base_url="https://api.fake.test/v1/",
        retry=RetryPolicy(max_retries=3, backoff_base=0.01, jitter=0.0),
    )
    cfg = _make_config(model)
    db = _mock_db()

    resp_400 = _make_resp(400)
    resp_200 = _make_resp(200, chunks=[_CHUNK_HELLO, _CHUNK_DONE])

    async with _gateway(cfg, db) as (gw, session):
        session.post = AsyncMock(side_effect=[resp_400, resp_200])

        with patch("gateway.asyncio.sleep", new=AsyncMock()):
            chunks = []
            async for chunk in gw.dispatch({"messages": [{"role": "user", "content": "hi"}]}):
                chunks.append(chunk)

    # post 应被调用恰好 2 次: Key-A 400 不重试，Key-B 200 成功
    assert session.post.await_count == 2, (
        f"400 不应触发重试，post 只该调用 2 次，实际: {session.post.await_count}"
    )
    assert "Hello" in "".join(chunks)


# ══════════════════════════════════════════════════════════════════
#  Test 5: 所有模型耗尽 → RuntimeError
# ══════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_dispatch_all_models_fail_raises_runtime_error():
    """
    场景: 所有模型所有凭据均返回 429，全部耗尽。
    期望: dispatch 抛出 RuntimeError，提示"所有模型均失败"。
    """
    model = _make_model("gpt-only", max_retries=1)
    cfg = _make_config(model)
    db = _mock_db()

    resp_429 = _make_resp(429)

    async with _gateway(cfg, db) as (gw, session):
        session.post = AsyncMock(return_value=resp_429)

        with patch("gateway.asyncio.sleep", new=AsyncMock()):
            with pytest.raises(RuntimeError, match="所有模型均失败"):
                async for _ in gw.dispatch({"messages": [{"role": "user", "content": "hi"}]}):
                    pass


# ══════════════════════════════════════════════════════════════════
#  Test 6: 流中途断开 → StreamInterruptedError
# ══════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_dispatch_stream_interrupted():
    """
    场景: 连接建立成功（200），但读取流时中途抛出 aiohttp.ClientError。
    期望: dispatch 透传 StreamInterruptedError，包含 chunks_yielded > 0（已 yield 过第一个 chunk）。
    """
    model = _make_model("gpt-streaming", max_retries=1)
    cfg = _make_config(model)
    db = _mock_db()

    # 自定义流：第一个 chunk 正常，第二个时抛出网络错误
    async def _broken_iter_any():
        yield _CHUNK_HELLO.encode("utf-8")
        raise aiohttp.ClientConnectionError("网络中断")

    resp_broken = _make_resp(200)
    resp_broken.content = MagicMock()
    resp_broken.content.iter_any = _broken_iter_any

    async with _gateway(cfg, db) as (gw, session):
        session.post = AsyncMock(return_value=resp_broken)

        with pytest.raises(StreamInterruptedError) as exc_info:
            async for _ in gw.dispatch({"messages": [{"role": "user", "content": "hi"}]}):
                pass  # 消费 generator，直到异常被抛出

    err = exc_info.value
    assert err.chunks_yielded >= 1, "期望至少 yield 了 1 个 chunk 后才中断"
    assert isinstance(err.cause, aiohttp.ClientConnectionError)
