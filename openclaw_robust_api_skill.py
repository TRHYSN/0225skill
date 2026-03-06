"""
openclaw_robust_api_skill.py — OpenClaw Framework Skill Entry Point

将 Gateway 封装为符合 Agent 框架 Tool 规范的 Skill 类。

用法 (被 Agent 调用):
    from openclaw_robust_api_skill import RobustApiSkill
    skill = await RobustApiSkill.create()
    result = await skill.arun(task_intent="traverse", original_prompt="帮我总结这篇文章")
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, AsyncGenerator, ClassVar, Optional

from config import SkillConfig, TaskType
from gateway import Gateway, StreamInterruptedError
from persistence import StateDB

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────
#  参数 JSON Schema  (供大模型 / Tool Caller 读取)
# ─────────────────────────────────────────────────────────────

INPUT_SCHEMA: dict = {
    "type": "object",
    "title": "RobustApiSkillInput",
    "description": "RobustApiSkill 的输入参数",
    "properties": {
        "task_intent": {
            "type": "string",
            "enum": ["traverse", "architect"],
            "description": (
                "任务意图类型。"
                "'traverse'：遍历/批量/搜索类任务，优先使用快速低成本模型（如 gpt-4o-mini）。"
                "'architect'：复杂推理/设计/决策类任务，优先使用高能力模型（如 gpt-4o）。"
            ),
            "default": "traverse",
        },
        "original_prompt": {
            "type": "string",
            "description": "需要发送给大模型的原始自然语言指令（即 user message）。必填。",
        },
        "system_prompt": {
            "type": "string",
            "description": "（可选）系统级指令，用于设定模型角色或约定输出格式。",
            "default": "",
        },
        "stream": {
            "type": "boolean",
            "description": "是否使用流式输出。默认 true。若 Agent 框架不支持流式，请设为 false。",
            "default": True,
        },
        "extra_payload": {
            "type": "object",
            "description": (
                "（可选）附加的 OpenAI 兼容请求字段，例如 {\"temperature\": 0.2, \"max_tokens\": 512}。"
                "这些字段会被合并进最终发出的请求体，可用于精细控制单次请求行为。"
            ),
            "default": {},
        },
    },
    "required": ["original_prompt"],
    "additionalProperties": False,
}

# ─────────────────────────────────────────────────────────────
#  Skill 主类
# ─────────────────────────────────────────────────────────────

class RobustApiSkill:
    """
    OpenClaw Robust API Dispatch Skill

    # Tool 说明（供大模型读取）
    当你需要向任何外部大模型 API 发起请求时，**必须调用本工具，而非直接访问原始 API**。
    具体场景包括：
      - 需要调用 OpenAI / Gemini / Claude / 本地模型等外部接口时。
      - 正在遍历大量数据、批量处理任务时。
      - 遇到 API 频率限制（429 Too Many Requests）、服务超时、网络抖动等错误时。
      - 需要在多个 API Key 或 OAuth 账号之间自动切换时。

    本工具会自动接管以下所有工作，无需你干预：
      1. 智能路由：根据 task_intent 选择最合适的模型（便宜快速 or 强力精准）。
      2. 自动重试：遇到可恢复错误（429, 5xx, 超时）时，指数退避后重试，最多 3 次。
      3. 凭据轮转：同一模型下有多个 API Key / OAuth 账号时，自动逐一尝试。
      4. 模型 Failover：所有凭据耗尽后，自动切换到下一个候选模型（如 gemini → claude）。
      5. OAuth 自动刷新：遇到 401 时自动刷新 token，不消耗重试次数。
      6. 健康度追踪：持续失败的凭据会被标记并自动跳过，保护你的配额。
    """

    # ─── Tool Manifest (for OpenClaw / LangChain / AutoGen) ───

    name: ClassVar[str] = "robust_api_dispatch"
    description: ClassVar[str] = (
        "当你需要发起外部大模型 API 请求、遍历处理数据，或遇到当前 API 额度不足 / 请求报错时，"
        "请调用此工具。它会自动接管重试和模型切换工作，直到请求成功或所有候选模型均耗尽。"
        "你只需提供任务意图（traverse 或 architect）和原始 Prompt，其余全部由工具托管。"
    )
    args_schema: ClassVar[dict] = INPUT_SCHEMA

    # ─── 初始化 ───

    def __init__(self, gateway: Gateway, config: SkillConfig):
        """请勿直接调用。请使用 `await RobustApiSkill.create()` 工厂方法。"""
        self._gw = gateway
        self._config = config
        self._started = True

    @classmethod
    async def create(
        cls,
        config_path: str | Path = "config.yaml",
        db_path: Optional[str] = None,
    ) -> "RobustApiSkill":
        """
        工厂方法：加载配置、初始化 DB 和 Gateway，返回已启动的 Skill 实例。

        Args:
            config_path: config.yaml 的路径，默认在当前工作目录查找。
            db_path:     覆盖 config.yaml 中的 db_path（可选）。
        """
        config = SkillConfig.from_yaml(config_path)
        if db_path:
            config.db_path = db_path

        # 打印启动时的配置警告
        errors = config.validate_all()
        for e in errors:
            logger.warning("配置警告: %s", e)

        db = StateDB(config.db_path)
        gw = Gateway(config, db)
        await gw.start()
        logger.info("RobustApiSkill 已启动，fallback_chain=%s", config.fallback_chain)
        return cls(gateway=gw, config=config)

    async def close(self) -> None:
        """释放连接池和数据库连接。在 Agent 生命周期结束时调用。"""
        await self._gw.close()
        logger.info("RobustApiSkill 已关闭。")

    # ─────────────────────────────────────────────────────────
    #  核心执行接口
    # ─────────────────────────────────────────────────────────

    async def arun(
        self,
        original_prompt: str,
        task_intent: str = "traverse",
        system_prompt: str = "",
        stream: bool = True,
        extra_payload: Optional[dict] = None,
    ) -> str:
        """
        主异步接口（非流式最终返回）。

        供 Agent 框架直接 await 调用：
            result = await skill.arun(original_prompt="...", task_intent="traverse")

        Returns:
            str: 模型返回的完整文本内容。
        Raises:
            RuntimeError: 所有模型和凭据均耗尽时抛出。
            StreamInterruptedError: 流式传输途中意外中断时抛出（调用方可决定是否补全重试）。
        """
        payload = self._build_payload(
            original_prompt=original_prompt,
            system_prompt=system_prompt,
            stream=stream,
            extra_payload=extra_payload or {},
        )
        task_type = self._resolve_task_type(task_intent)
        chunks: list[str] = []
        async for chunk in self._gw.dispatch(payload, task_type):
            chunks.append(chunk)
        return "".join(chunks)

    async def astream(
        self,
        original_prompt: str,
        task_intent: str = "traverse",
        system_prompt: str = "",
        extra_payload: Optional[dict] = None,
    ) -> AsyncGenerator[str, None]:
        """
        流式接口：逐块 yield 文本，适用于支持 SSE 的 Agent 框架。

        用法:
            async for chunk in skill.astream(original_prompt="..."):
                print(chunk, end="", flush=True)
        """
        payload = self._build_payload(
            original_prompt=original_prompt,
            system_prompt=system_prompt,
            stream=True,
            extra_payload=extra_payload or {},
        )
        task_type = self._resolve_task_type(task_intent)
        async for chunk in self._gw.dispatch(payload, task_type):
            yield chunk

    def run(self, original_prompt: str, task_intent: str = "traverse", **kwargs) -> str:
        """
        同步接口（兼容层）。会在新事件循环中运行异步逻辑，适用于不支持 async 的框架。
        生产环境推荐使用 `await arun()`。
        """
        return asyncio.run(
            self.arun(
                original_prompt=original_prompt,
                task_intent=task_intent,
                **kwargs,
            )
        )

    # ─────────────────────────────────────────────────────────
    #  Manifest 工具（供框架注册时读取）
    # ─────────────────────────────────────────────────────────

    @classmethod
    def get_manifest(cls) -> dict:
        """返回完整的 Tool Manifest，包含名称、描述和参数 Schema。"""
        return {
            "name": cls.name,
            "description": cls.description,
            "parameters": cls.args_schema,
        }

    @classmethod
    def dump_manifest_json(cls, indent: int = 2) -> str:
        """将 Tool Manifest 序列化为 JSON 字符串，可直接粘贴到 Coze / GPTs / OpenClaw 注册页。"""
        return json.dumps(cls.get_manifest(), ensure_ascii=False, indent=indent)

    # ─────────────────────────────────────────────────────────
    #  内部辅助
    # ─────────────────────────────────────────────────────────

    @staticmethod
    def _build_payload(
        original_prompt: str,
        system_prompt: str,
        stream: bool,
        extra_payload: dict,
    ) -> dict:
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": original_prompt})
        payload = {"messages": messages, "stream": stream}
        payload.update(extra_payload)
        return payload

    @staticmethod
    def _resolve_task_type(task_intent: str) -> TaskType:
        try:
            return TaskType(task_intent.lower())
        except ValueError:
            logger.warning(
                "未知 task_intent '%s'，降级为 'traverse'", task_intent
            )
            return TaskType.TRAVERSE


# ─────────────────────────────────────────────────────────────
#  快捷函数（单次调用，无需管理生命周期）
# ─────────────────────────────────────────────────────────────

async def quick_dispatch(
    original_prompt: str,
    task_intent: str = "traverse",
    config_path: str | Path = "config.yaml",
    **kwargs: Any,
) -> str:
    """
    无需手动管理生命周期的便捷函数。适用于脚本或 Notebook 场景。

    Example:
        result = await quick_dispatch("请总结这段代码", task_intent="architect")
    """
    skill = await RobustApiSkill.create(config_path=config_path)
    try:
        return await skill.arun(
            original_prompt=original_prompt,
            task_intent=task_intent,
            **kwargs,
        )
    finally:
        await skill.close()


# ─────────────────────────────────────────────────────────────
#  CLI / 调试入口
# ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="OpenClaw Robust API Skill CLI")
    parser.add_argument("prompt", help="发送给模型的 Prompt")
    parser.add_argument(
        "--intent",
        default="traverse",
        choices=["traverse", "architect"],
        help="任务意图类型（默认: traverse）",
    )
    parser.add_argument("--config", default="config.yaml", help="config.yaml 路径")
    parser.add_argument(
        "--dump-manifest",
        action="store_true",
        help="打印 Tool Manifest JSON 后退出",
    )
    args = parser.parse_args()

    if args.dump_manifest:
        print(RobustApiSkill.dump_manifest_json())
    else:
        result = asyncio.run(
            quick_dispatch(
                original_prompt=args.prompt,
                task_intent=args.intent,
                config_path=args.config,
            )
        )
        print(result)
