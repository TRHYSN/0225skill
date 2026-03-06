import json
from models.base import BaseModelClient, RequestBundle
from config import ModelConfig

class LocalClient(BaseModelClient):

    def build_request(
        self, model: ModelConfig, api_key: str, payload: dict,
    ) -> RequestBundle:
        # 兼容 Ollama OpenAI-compatible API
        base = model.base_url.rstrip("/") if model.base_url else "http://localhost:11434/v1"
        return RequestBundle(
            url=f"{base}/chat/completions",
            headers={"Content-Type": "application/json"},
            body={
                "model": model.model_id,
                "messages": payload["messages"],
                "stream": True,
            },
        )

    def parse_stream_chunk(self, raw: str) -> str | None:
        if not raw.startswith("data: "):
            return None
        data_str = raw[6:].strip()
        if data_str == "[DONE]" or not data_str:
            return None
        
        try:
            data = json.loads(data_str)
            choices = data.get("choices", [])
            if choices and "delta" in choices[0]:
                return choices[0]["delta"].get("content")
        except json.JSONDecodeError:
            pass
        return None

    def extract_usage(self, raw: str) -> dict | None:
        return None
