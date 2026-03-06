"""gateway.py — 三层调度：模型 Failover → 凭据轮转 → 指数退避重试"""
import asyncio, random, logging
from typing import AsyncGenerator
import aiohttp

from config import (
    SkillConfig, ModelConfig, RetryPolicy, TaskType, AuthType, OAuthAccount,
    RETRYABLE_CODES, NON_RETRYABLE_CODES,
)
from models import get_client
from models.base import RequestBundle
from persistence import StateDB
from oauth import OAuthManager

logger = logging.getLogger(__name__)


class StreamInterruptedError(Exception):
    """缺陷修复 #3: 流式传输中途断开 — 不可静默重试"""
    def __init__(self, model_name: str, chunks_yielded: int, cause: Exception):
        self.model_name = model_name
        self.chunks_yielded = chunks_yielded
        self.cause = cause
        super().__init__(
            f"[{model_name}] 流在第 {chunks_yielded} 个 chunk 后中断: {cause}"
        )


class Gateway:
    """
    有状态网关 — 持有连接池 + DB 引用 + OAuth 管理

    生命周期:
        gw = Gateway(config, db)
        await gw.start()
        async for chunk in gw.dispatch(payload): ...
        await gw.close()
    """

    def __init__(self, config: SkillConfig, db: StateDB):
        self.config = config
        self.db = db
        self._session: aiohttp.ClientSession | None = None
        self.oauth: OAuthManager | None = None

    async def start(self) -> None:
        """启动连接池 + 初始化 DB 及 OAuth"""
        self._session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(
                limit=self.config.pool.limit,
                limit_per_host=self.config.pool.limit_per_host,
                keepalive_timeout=self.config.pool.keepalive,
                enable_cleanup_closed=True,
            )
        )
        await self.db.connect()
        self.oauth = OAuthManager(self.db, self._session)
        # 从 SQLite 恢复 OAuth token 状态
        await self._restore_oauth_tokens()

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        await self.db.close()

    async def _restore_oauth_tokens(self) -> None:
        """启动时从 DB 恢复 token"""
        saved = await self.db.load_oauth_tokens()
        for model in self.config.models.values():
            for acct in model.oauth_accounts:
                if acct.account_id in saved:
                    s = saved[acct.account_id]
                    acct.access_token = s["access_token"]
                    acct.refresh_token = s["refresh_token"]
                    acct.expires_at = s["expires_at"]
                    acct.is_healthy = s["is_healthy"]
                else:
                    acct.load_from_env()

    # ────────────────────────────────────────
    #  三层调度
    # ────────────────────────────────────────

    async def dispatch(
        self,
        payload: dict,
        task_type: TaskType | None = None,
    ) -> AsyncGenerator[str, None]:
        """
        三层调度（requirement.md F2）:

        外层 → 模型 failover
          中层 → 凭据（Key/OAuth）轮转
            内层 → 指数退避重试（仅连接阶段）
        """
        chain = self._resolve_chain(task_type)
        last_error: Exception | None = None

        # ── 外层: 模型 Failover ──
        for model in chain:
            creds = model.get_credentials()
            if not creds and model.provider.value != "local":
                logger.warning(f"[skip] {model.name}: 无可用凭据")
                continue
            creds = creds or [""] # 为 local 模型提供假的"凭据"

            # ── 中层: 凭据轮转 ──
            for cred in creds:
                result = await self._try_with_retries(model, cred, payload)
                if result is not None:
                    # 成功 — yield 流并返回
                    async for chunk in result:
                        yield chunk
                    return
                # 该凭据全部重试耗尽，继续下一个凭据

            logger.warning(
                f"[failover] {model.name} 所有凭据耗尽，切换下一模型")

        raise RuntimeError(f"所有模型均失败")

    # ────────────────────────────────────────
    #  内层: 指数退避重试（连接阶段安全 & OAuth 401 处理）
    # ────────────────────────────────────────

    async def _try_with_retries(
        self,
        model: ModelConfig,
        cred: str | OAuthAccount,
        payload: dict,
    ) -> AsyncGenerator[str, None] | None:
        """
        对单个凭据进行 max_retries 次重试。
        此处处理了 Oauth token 的预确保以及 401 自动刷新。
        """
        retry = model.retry
        client = get_client(model.provider)
        oauth_refreshed = False

        attempt = 0
        while attempt <= retry.max_retries:
            # ★ OAuth: 确保 token 有效
            if isinstance(cred, OAuthAccount):
                try:
                    api_key = await self.oauth.ensure_valid_token(cred)
                except Exception:
                    return None  # refresh 失败 → 下一个账号
            else:
                api_key = cred  # API Key 模式

            bundle: RequestBundle = client.build_request(model, api_key, payload)

            try:
                timeout = aiohttp.ClientTimeout(
                    sock_connect=model.timeout.connect,
                    sock_read=model.timeout.read,
                    total=model.timeout.total,
                )

                resp = await self._session.post(
                    bundle.url,
                    json=bundle.body,
                    headers=bundle.headers,
                    timeout=timeout,
                )

                # ★ 401 处理: 分 API_KEY / OAuth 两种语义
                if resp.status == 401:
                    await resp.release()
                    if isinstance(cred, OAuthAccount) and not oauth_refreshed:
                        logger.info(f"[oauth-401] {cred.account_id} 刷新中…")
                        try:
                            await self.oauth.refresh(cred)
                            oauth_refreshed = True
                            continue  # ★ 刷新成功后重试，不消耗 retry 次数 (不执行 attempt += 1)
                        except Exception:
                            return None
                    else:
                        logger.error(f"[{model.name}] 401 不可重试")
                        return None

                # 不可重试 (400/403 等) → 直接跳过此 Key
                if resp.status in NON_RETRYABLE_CODES:
                    logger.error(f"[{model.name}] {resp.status} 不可重试")
                    await resp.release()
                    return None

                # 可重试 (429/5xx) → 退避
                if resp.status in RETRYABLE_CODES:
                    await resp.release()
                    raise aiohttp.ClientResponseError(
                        request_info=resp.request_info,
                        history=resp.history,
                        status=resp.status,
                    )

                # ── 成功: 记录状态，返回安全的流式生成器 ──
                await self.db.record_success(
                    key_env=self._env_name(model, cred),
                    provider=model.provider.value,
                )
                return self._safe_stream(resp, model, client)

            except (asyncio.TimeoutError,
                    aiohttp.ClientError,
                    ConnectionError) as e:
                
                if attempt < retry.max_retries:
                    delay = _calc_backoff(retry, attempt)
                    logger.warning(
                        f"[retry] {model.name} "
                        f"attempt {attempt+1}/{retry.max_retries} "
                        f"sleep {delay:.1f}s | {e}")
                    await asyncio.sleep(delay)
                    attempt += 1   # 连接报错/退避时增加尝试计数
                else:
                    logger.warning(
                        f"[exhausted] {model.name} "
                        f"{retry.max_retries} 次重试耗尽")
                    await self.db.record_failure(
                        key_env=self._env_name(model, cred),
                        provider=model.provider.value,
                    )
                    return None  # → 下一个 Key
            except Exception as e:
                # Other unknown errors
                logger.error(f"Unknown error: {e}")
                return None

        return None

    # ────────────────────────────────────────
    #  安全流式生成器
    # ────────────────────────────────────────

    async def _safe_stream(
        self,
        resp: aiohttp.ClientResponse,
        model: ModelConfig,
        client,
    ) -> AsyncGenerator[str, None]:
        """
        包装 resp 为 async generator，处理中途中断:
          - 中途网络断开 → 抛 StreamInterruptedError（不静默重试）
          - 调用方收到此异常后自行决定是否重新请求完整内容
        """
        chunks_yielded = 0
        try:
            async for raw_chunk in resp.content.iter_any():
                decoded = raw_chunk.decode("utf-8", errors="ignore")
                parsed = client.parse_stream_chunk(decoded)
                if parsed is not None:
                    chunks_yielded += 1
                    yield parsed
        except (aiohttp.ClientError, ConnectionError) as e:
            raise StreamInterruptedError(
                model_name=model.name,
                chunks_yielded=chunks_yielded,
                cause=e,
            ) from e
        finally:
            await resp.release()

    # ── 辅助 ──

    def _resolve_chain(
        self, task_type: TaskType | None,
    ) -> list[ModelConfig]:
        """F1: 智能路由 — 优先使用路由规则指定的模型"""
        chain = self.config.healthy_chain()
        if task_type and task_type.value in self.config.route_rules:
            preferred = self.config.route_rules[task_type.value]
            if preferred in self.config.models:
                target = self.config.models[preferred]
                chain = [target] + [m for m in chain if m.name != preferred]
        return chain

    @staticmethod
    def _env_name(model: ModelConfig, cred: str | OAuthAccount) -> str:
        """反查 Key 对应的环境名（用于 SQLite 追踪）"""
        if isinstance(cred, OAuthAccount):
            return cred.account_id
            
        import os
        for env in model.api_key_envs:
            if os.getenv(env) == cred:
                return env
        return model.api_key_envs[0] if model.api_key_envs else "LOCAL_NO_KEY"


def _calc_backoff(retry: RetryPolicy, attempt: int) -> float:
    delay = retry.backoff_base * (retry.backoff_factor ** attempt)
    delay = min(delay, retry.backoff_max)
    jitter_range = delay * retry.jitter
    return delay + random.uniform(-jitter_range, jitter_range)
