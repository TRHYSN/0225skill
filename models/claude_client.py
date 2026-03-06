import json
from models.base import BaseModelClient, RequestBundle
from config import ModelConfig

class ClaudeClient(BaseModelClient):

    def build_request(
        self, model: ModelConfig, api_key: str, payload: dict,
    ) -> RequestBundle:
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        # ★ Prompt Cache 头注入（由 CachePolicy 控制）
        if model.cache.enabled:
            headers["anthropic-beta"] = "prompt-caching-2024-07-31"

        body: dict = {
            "model": model.model_id,
            "max_tokens": model.max_tokens,
            "stream": True,
        }
        # ★ system prompt 标记为可缓存
        if model.cache.enabled and "system" in payload:
            body["system"] = [{
                "type": "text",
                "text": payload["system"],
                "cache_control": {"type": model.cache.type},
            }]
        elif "system" in payload:
            body["system"] = payload["system"]

        body["messages"] = payload["messages"]

        return RequestBundle(
            url=model.base_url or "https://api.anthropic.com/v1/messages",
            headers=headers,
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
            if data.get("type") == "content_block_delta":
                delta = data.get("delta", {})
                if delta.get("type") == "text_delta":
                    return delta.get("text")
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
            if data.get("type") in ("message_start", "message_delta"):
                return data.get("usage")
        except json.JSONDecodeError:
            pass
        return None
