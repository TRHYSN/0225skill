"""oauth.py — OAuth token 主动刷新 + 401 触发刷新"""
import logging
import time
import aiohttp
from config import OAuthAccount
from persistence import StateDB

logger = logging.getLogger(__name__)

# OpenAI OAuth token endpoint (OpenClaw 兼容)
TOKEN_ENDPOINT = "https://auth0.openai.com/oauth/token"


class OAuthManager:
    def __init__(self, db: StateDB, session: aiohttp.ClientSession):
        self.db = db
        self.session = session

    async def ensure_valid_token(self, account: OAuthAccount) -> str:
        """
        确保 access_token 有效:
        1. 未过期 → 直接返回
        2. 已过期 → refresh → 更新 DB → 返回新 token
        3. refresh 失败 → 标记不健康, 抛异常
        """
        if not account.is_expired():
            return account.access_token

        return await self.refresh(account)

    async def refresh(self, account: OAuthAccount) -> str:
        """执行 refresh_token 流程"""
        logger.info(f"[oauth] 刷新 token: {account.account_id}")
        try:
            async with self.session.post(TOKEN_ENDPOINT, json={
                "grant_type": "refresh_token",
                "refresh_token": account.refresh_token,
            }) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Refresh 失败: HTTP {resp.status}")
                data = await resp.json()

            account.access_token = data["access_token"]
            account.refresh_token = data.get(
                "refresh_token", account.refresh_token
            )
            account.expires_at = (
                data.get("expires_at")
                or (time.time() + data.get("expires_in", 3600))
            )
            # 持久化到 SQLite
            await self.db.save_oauth_token(account)
            return account.access_token

        except Exception as e:
            logger.error(f"[oauth] {account.account_id} refresh 失败: {e}")
            account.is_healthy = False
            await self.db.mark_oauth_unhealthy(account.account_id)
            raise
