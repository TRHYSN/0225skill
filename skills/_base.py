"""技能基类 — 所有 Skill 必须继承此类"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class SkillMeta:
    """技能元信息 — AI agent 可据此判断是否使用该技能"""
    name: str              # 唯一标识
    description: str       # 自然语言描述（供 AI 判断调用时机）
    input_type: str        # 期望输入类型描述
    output_type: str       # 输出类型描述
    tags: list[str] = field(default_factory=list)   # 分类标签，如 ["nlp", "translation"]


class BaseSkill(ABC):
    meta: SkillMeta        # 子类必须定义

    @abstractmethod
    async def execute(self, input_data: dict, model_client) -> dict:
        """执行技能"""
        ...
