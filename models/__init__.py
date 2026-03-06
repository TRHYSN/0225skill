"""模型客户端工厂"""
from config import Provider
from models.base import BaseModelClient
from models.openai_client import OpenAIClient
from models.gemini_client import GeminiClient
from models.claude_client import ClaudeClient
from models.local_client import LocalClient

_CLIENTS: dict[Provider, BaseModelClient] = {
    Provider.OPENAI: OpenAIClient(),
    Provider.GEMINI: GeminiClient(),
    Provider.CLAUDE: ClaudeClient(),
    Provider.LOCAL:  LocalClient(),
}

def get_client(provider: Provider) -> BaseModelClient:
    """按供应商获取客户端单例"""
    if provider not in _CLIENTS:
        raise ValueError(f"未注册的供应商: {provider}")
    return _CLIENTS[provider]
