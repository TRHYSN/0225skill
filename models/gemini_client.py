import json
from models.base import BaseModelClient, RequestBundle
from config import ModelConfig

class GeminiClient(BaseModelClient):

    def build_request(
        self, model: ModelConfig, api_key: str, payload: dict,
    ) -> RequestBundle:
        base = model.base_url or "https://generativelanguage.googleapis.com"
        url = (
            f"{base}/v1beta/models/{model.model_id}"
            f":streamGenerateContent?key={api_key}&alt=sse"
        )
        body: dict = {
            "contents": payload["messages"],  # 需适配 Gemini 格式
            "generationConfig": {
                "maxOutputTokens": model.max_tokens,
                "temperature": model.temperature,
            },
        }
        # ★ Prompt Cache: 引用已创建的 cachedContent
        if model.cache.enabled and "cached_content_name" in payload:
            body["cachedContent"] = payload["cached_content_name"]

        return RequestBundle(
            url=url,
            headers={"Content-Type": "application/json"},
            body=body,
        )

    def parse_stream_chunk(self, raw: str) -> str | None:
        if not raw.startswith("data: "):
            return None
        data_str = raw[6:].strip()
        if not data_str:
            return None
            
        try:
            data = json.loads(data_str)
            candidates = data.get("candidates", [])
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                if parts:
                    return parts[0].get("text")
        except json.JSONDecodeError:
            pass
        return None

    def extract_usage(self, raw: str) -> dict | None:
        if not raw.startswith("data: "):
            return None
        data_str = raw[6:].strip()
        if not data_str:
            return None
        try:
            data = json.loads(data_str)
            return data.get("usageMetadata")
        except json.JSONDecodeError:
            pass
        return None
