"""模型客户端抽象基类"""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from config import ModelConfig

@dataclass
class RequestBundle:
    """build_request 的返回值 — 完全封装一次 HTTP 请求"""
    url: str
    headers: dict[str, str]
    body: dict
    stream: bool = True

class BaseModelClient(ABC):
    """所有供应商客户端必须继承此类"""

    @abstractmethod
    def build_request(
        self,
        model: ModelConfig,
        api_key: str,
        payload: dict,
    ) -> RequestBundle:
        """
        构造完整的 HTTP 请求参数。
        """
        ...

    @abstractmethod
    def parse_stream_chunk(self, raw: str) -> str | None:
        """
        将供应商特定的 SSE/chunk 格式解析为纯文本内容。
        返回 None 表示该 chunk 无有效内容（如 [DONE] 标记）。
        """
        ...

    @abstractmethod
    def extract_usage(self, raw: str) -> dict | None:
        """
        从最终 chunk 中提取 token 用量信息。
        """
        ...
