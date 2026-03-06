"""轻量级 SQLite — Key 健康度 & 配额 (含 OAuth 支持)"""
import aiosqlite
from pathlib import Path
from config import OAuthAccount

SCHEMA = Path(__file__).parent / "schema.sql"

class StateDB:
    def __init__(self, db_path: str = "skill_state.db"):
        self.path = db_path
        self._db: aiosqlite.Connection | None = None

    async def connect(self):
        self._db = await aiosqlite.connect(self.path)
        await self._db.executescript(SCHEMA.read_text("utf-8"))
        await self._db.commit()

    async def close(self):
        if self._db: await self._db.close()

    async def record_success(self, key_env: str, provider: str):
        await self._db.execute("""
            INSERT INTO key_health(api_key_env, provider, success_count, last_used_at)
            VALUES(?,?,1,datetime('now'))
            ON CONFLICT(api_key_env) DO UPDATE SET
              success_count=success_count+1, last_used_at=datetime('now')
        """, (key_env, provider))
        await self._db.commit()

    async def record_failure(self, key_env: str, provider: str):
        await self._db.execute("""
            INSERT INTO key_health(api_key_env, provider, fail_count,
                                   last_fail_at, is_healthy)
            VALUES(?,?,1,datetime('now'),1)
            ON CONFLICT(api_key_env) DO UPDATE SET
              fail_count=fail_count+1, last_fail_at=datetime('now'),
              is_healthy=CASE WHEN fail_count+1>=5 THEN 0 ELSE 1 END
        """, (key_env, provider))
        await self._db.commit()

    async def healthy_keys(self, provider: str) -> list[str]:
        cur = await self._db.execute(
            "SELECT api_key_env FROM key_health "
            "WHERE provider=? AND is_healthy=1 ORDER BY fail_count",
            (provider,))
        return [r[0] for r in await cur.fetchall()]

    async def save_oauth_token(self, account: OAuthAccount) -> None:
        await self._db.execute("""
            INSERT INTO oauth_tokens
                (account_id, provider, access_token, refresh_token,
                 expires_at, is_healthy)
            VALUES (?, ?, ?, ?, ?, 1)
            ON CONFLICT(account_id) DO UPDATE SET
                access_token=?, refresh_token=?, expires_at=?,
                updated_at=datetime('now')
        """, (
            account.account_id, "openai",
            account.access_token, account.refresh_token,
            account.expires_at,
            account.access_token, account.refresh_token,
            account.expires_at,
        ))
        await self._db.commit()

    async def load_oauth_tokens(self) -> dict[str, dict]:
        """启动时从 DB 恢复所有 token 状态"""
        cur = await self._db.execute(
            "SELECT account_id, access_token, refresh_token, "
            "expires_at, is_healthy FROM oauth_tokens"
        )
        return {
            r[0]: {
                "access_token": r[1], "refresh_token": r[2],
                "expires_at": r[3], "is_healthy": bool(r[4]),
            }
            for r in await cur.fetchall()
        }

    async def mark_oauth_unhealthy(self, account_id: str) -> None:
        await self._db.execute(
            "UPDATE oauth_tokens SET is_healthy=0 WHERE account_id=?",
            (account_id,))
        await self._db.commit()
