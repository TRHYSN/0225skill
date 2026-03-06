import json
from models.base import BaseModelClient, RequestBundle
from config import ModelConfig

class OpenAIClient(BaseModelClient):
    
    def build_request(
        self, model: ModelConfig, api_key: str, payload: dict,
    ) -> RequestBundle:
        return RequestBundle(
            url=model.base_url or "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            body={
                "model": model.model_id,
                "messages": payload["messages"],
                "max_tokens": model.max_tokens,
                "temperature": model.temperature,
                "stream": True,
                **model.extra,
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
        if not raw.startswith("data: "):
            return None
        data_str = raw[6:].strip()
        if data_str == "[DONE]" or not data_str:
            return None
        try:
            data = json.loads(data_str)
            return data.get("usage")
        except json.JSONDecodeError:
            pass
        return None
