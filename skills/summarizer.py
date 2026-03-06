"""内置技能：文本摘要"""
from skills._base import BaseSkill, SkillMeta


class Summarizer(BaseSkill):
    meta = SkillMeta(
        name="summarize",
        description="将长文本压缩为简洁摘要",
        input_type="长文本字符串",
        output_type="摘要字符串",
        tags=["nlp", "summarization"],
    )

    async def execute(self, input_data: dict, model_client) -> dict:
        text = input_data["text"]
        prompt = f"请用3句话概括以下内容：\n\n{text}"
        result = await model_client.generate(prompt)
        return {"summary": result}
