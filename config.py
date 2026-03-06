from __future__ import annotations
import os, yaml, time
from enum import Enum
from dataclasses import dataclass, field
from typing import Optional
from pathlib import Path


# ── 枚举 ──

class Provider(str, Enum):
    OPENAI = "openai"
    GEMINI = "gemini"
    CLAUDE = "claude"
    LOCAL  = "local"

class TaskType(str, Enum):
    """F1: 智能路由的任务类型"""
    TRAVERSE  = "traverse"    # 遍历型 → 快/便宜模型
    ARCHITECT = "architect"   # 架构型 → 强模型

class AuthType(str, Enum):
    API_KEY = "api_key"
    OAUTH   = "oauth"


# ── 错误码分类 ──

RETRYABLE_CODES     = {429, 500, 502, 503, 504}
NON_RETRYABLE_CODES = {400, 401, 403}


# ── 策略 Dataclass ──

@dataclass
class RetryPolicy:
    """F2: 指数退避重试参数"""
    max_retries: int   = 3     # 同一凭据最大重试次数
    backoff_base: float = 2.0  # 退避基数（秒）
    backoff_factor: int = 2    # 指数因子: delay = base × factor^attempt
    backoff_max: float = 30.0  # 单次等待上限
    jitter: float      = 0.2   # ±20% 随机抖动

@dataclass
class TimeoutPolicy:
    connect: float = 5.0       # TCP 连接超时 → fail-fast
    read: float    = 120.0
    total: float   = 180.0

@dataclass
class CachePolicy:
    enabled: bool   = True
    type: str       = "ephemeral"
    min_tokens: int = 1024

@dataclass
class PoolConfig:
    limit: int          = 100
    limit_per_host: int = 20
    keepalive: int      = 30


# ── 认证模型 ──

@dataclass
class OAuthAccount:
    """单个 OAuth 账号配置"""
    account_id: str                       # 唯一标识，如 "acct_1"
    access_token_env: str                 # 环境变量名
    refresh_token_env: str                # refresh token 环境变量名
    # 运行时状态（由 persistence 管理，启动时从 SQLite 恢复）
    access_token: Optional[str] = None
    refresh_token: Optional[str] = None
    expires_at: float = 0.0               # Unix timestamp
    is_healthy: bool = True

    def is_expired(self, buffer: int = 60) -> bool:
        """过期前 buffer 秒即视为过期"""
        return time.time() >= (self.expires_at - buffer)

    def load_from_env(self) -> None:
        """从环境变量加载初始 token"""
        self.access_token = os.getenv(self.access_token_env)
        self.refresh_token = os.getenv(self.refresh_token_env)


# ── 模型配置 ──

@dataclass
class ModelConfig:
    name: str
    provider: Provider
    model_id: str
    auth_type: AuthType = AuthType.API_KEY
    # API_KEY 模式
    api_key_envs: list[str] = field(default_factory=list)
    # OAUTH 模式
    oauth_accounts: list[OAuthAccount] = field(default_factory=list)
    base_url: Optional[str]  = None
    max_tokens: int          = 4096
    temperature: float       = 0.7
    timeout: TimeoutPolicy   = field(default_factory=TimeoutPolicy)
    retry: RetryPolicy       = field(default_factory=RetryPolicy)
    cache: CachePolicy       = field(default_factory=CachePolicy)
    rate_limit: int          = 60
    enabled: bool            = True
    priority: int            = 0
    extra: dict              = field(default_factory=dict)

    def get_credentials(self) -> list[str | OAuthAccount]:
        """统一获取所有凭据（API Key 字符串 或 OAuthAccount 对象）"""
        if self.auth_type == AuthType.API_KEY:
            return [k for env in self.api_key_envs if (k := os.getenv(env))]
        else:
            return [a for a in self.oauth_accounts if a.is_healthy]

    def validate(self) -> None:
        if self.provider != Provider.LOCAL and not self.get_credentials():
            if self.auth_type == AuthType.API_KEY:
                raise ValueError(f"[{self.name}] 无可用 Key: {self.api_key_envs}")
            else:
                raise ValueError(f"[{self.name}] 无可用 OAuth Account: {[a.account_id for a in self.oauth_accounts]}")


# ── 全局配置 ──

@dataclass
class SkillConfig:
    default_model: str   = "gpt-4o"
    pool: PoolConfig     = field(default_factory=PoolConfig)
    retry: RetryPolicy   = field(default_factory=RetryPolicy)  # 全局默认
    fallback_chain: list[str] = field(default_factory=list)
    db_path: str         = "skill_state.db"
    route_rules: dict[str, str] = field(default_factory=dict)
    models: dict[str, ModelConfig] = field(default_factory=dict)

    def register(self, m: ModelConfig) -> None:
        self.models[m.name] = m

    def get(self, name: str) -> ModelConfig:
        return self.models[name]

    def route(self, task_type: TaskType) -> ModelConfig:
        """F1: 按任务类型路由"""
        name = self.route_rules.get(task_type.value, self.default_model)
        return self.get(name)

    def healthy_chain(self) -> list[ModelConfig]:
        return sorted(
            (m for m in self.models.values() if m.enabled),
            key=lambda m: m.priority,
        )

    def validate_all(self) -> list[str]:
        errors = []
        for m in self.models.values():
            if m.enabled:
                try: m.validate()
                except ValueError as e: errors.append(str(e))
        return errors

    @classmethod
    def from_yaml(cls, path: str | Path) -> SkillConfig:
        raw = yaml.safe_load(Path(path).read_text("utf-8"))
        p = raw.get("pool", {})
        r = raw.get("retry", {})
        
        cfg = cls(
            default_model=raw.get("default_model", "gpt-4o"),
            fallback_chain=raw.get("fallback_chain", []),
            db_path=raw.get("db_path", "skill_state.db"),
            route_rules=raw.get("route_rules", {}),
            pool=PoolConfig(
                limit=p.get("limit", 100),
                limit_per_host=p.get("limit_per_host", 20),
                keepalive=p.get("keepalive", 30)
            ),
            retry=RetryPolicy(
                max_retries=r.get("max_retries", 3),
                backoff_base=r.get("backoff_base", 2.0),
                backoff_factor=r.get("backoff_factor", 2),
                backoff_max=r.get("backoff_max", 30.0),
                jitter=r.get("jitter", 0.2)
            ),
        )
        
        for mr in raw.get("models", []):
            t = mr.get("timeout", {})
            c = mr.get("cache", {})
            ri = mr.get("retry", {})
            
            oauth_accounts = []
            for acc in mr.get("oauth_accounts", []):
                oauth_accounts.append(OAuthAccount(
                    account_id=acc["account_id"],
                    access_token_env=acc["access_token_env"],
                    refresh_token_env=acc["refresh_token_env"]
                ))
                
            cfg.register(ModelConfig(
                name=mr["name"], 
                provider=Provider(mr["provider"]),
                model_id=mr["model_id"],
                auth_type=AuthType(mr.get("auth_type", "api_key")),
                api_key_envs=mr.get("api_key_envs", []),
                oauth_accounts=oauth_accounts,
                base_url=mr.get("base_url"),
                max_tokens=mr.get("max_tokens", 4096),
                temperature=mr.get("temperature", 0.7),
                timeout=TimeoutPolicy(
                    connect=t.get("connect", 5.0),
                    read=t.get("read", 120.0),
                    total=t.get("total", 180.0)
                ),
                retry=RetryPolicy(
                    max_retries=ri.get("max_retries", cfg.retry.max_retries),
                    backoff_base=ri.get("backoff_base", cfg.retry.backoff_base),
                    backoff_factor=ri.get("backoff_factor", cfg.retry.backoff_factor),
                    backoff_max=ri.get("backoff_max", cfg.retry.backoff_max),
                    jitter=ri.get("jitter", cfg.retry.jitter)
                ),
                cache=CachePolicy(
                    enabled=c.get("enabled", True),
                    type=c.get("type", "ephemeral"),
                    min_tokens=c.get("min_tokens", 1024)
                ),
                rate_limit=mr.get("rate_limit", 60),
                enabled=mr.get("enabled", True),
                priority=mr.get("priority", 0),
                extra=mr.get("extra", {}),
            ))
        return cfg
