"""
WishForge 7家全球云端模型适配器（真实API调用版）

每家厂商实现统一接口 ModelAdapter，支持跨模型交叉验证。
零外部依赖：使用 urllib.request 调用各家云端API。
无API Key时自动降级为模拟模式（开发/测试用）。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Dict, Optional, Union

from ..config import VENDOR_DEFAULTS
from .base import (
    ModelAdapter, ModelConfig, ModelRegistry, ModelResponse, ModelTier, model_registry
)


def _call_openai_compatible(
    api_key: str,
    base_url: str,
    model: str,
    messages: list,
    timeout: int = 60,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
):
    """调用OpenAI兼容API（OpenAI/DeepSeek/MiniMax/阿里通义/智谱GLM均兼容）"""
    url = f"{base_url.rstrip('/')}/chat/completions"
    body = {"model": model, "messages": messages}
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {api_key}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"], data.get("usage", {}).get("total_tokens", 0)


def _call_anthropic(
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout: int = 60,
    base_url: str = "",
    max_tokens: int = 4096,
    temperature: Optional[float] = None,
):
    """调用Anthropic Claude API"""
    root = (base_url or VENDOR_DEFAULTS["Anthropic"]["base_url"]).rstrip("/")
    url = f"{root}/messages"
    body = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_prompt}],
    }
    if temperature is not None:
        body["temperature"] = temperature
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("x-api-key", api_key)
    req.add_header("anthropic-version", "2023-06-01")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = "".join(block["text"] for block in data.get("content", []) if block.get("type") == "text")
    return content, data.get("usage", {}).get("output_tokens", 0)


def _call_google(
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout: int = 60,
    base_url: str = "",
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
):
    """调用Google Gemini API"""
    root = (base_url or VENDOR_DEFAULTS["Google"]["base_url"]).rstrip("/")
    url = f"{root}/models/{model}:generateContent?key={api_key}"
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"parts": [{"text": user_prompt}]}],
    }
    gen_cfg = {}
    if temperature is not None:
        gen_cfg["temperature"] = temperature
    if max_tokens is not None:
        gen_cfg["maxOutputTokens"] = max_tokens
    if gen_cfg:
        body["generationConfig"] = gen_cfg
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = data["candidates"][0]["content"]["parts"][0]["text"]
    return content, data.get("usageMetadata", {}).get("totalTokenCount", 0)


# ========== 统一云端适配器基类 ==========

class _CloudModelAdapter(ModelAdapter):
    _VENDOR = ""
    _TIER = ModelTier.TIER_3
    _PROTOCOL = "openai"
    _MOCK_LABEL = ""

    def __init__(
        self,
        api_key: str = "",
        model_name: str = "",
        base_url: str = "",
    ):
        defaults = VENDOR_DEFAULTS[self._VENDOR]
        self._config = ModelConfig(
            vendor=self._VENDOR,
            model_name=model_name or defaults["model"],
            model_version="latest",
            tier=self._TIER,
            api_key=api_key,
            base_url=(base_url or defaults["base_url"]).rstrip("/"),
        )

    def generate(self, prompt: str, system_prompt: str = "", **kwargs) -> ModelResponse:
        start = time.time()
        try:
            if not self._config.api_key:
                content = self._mock(prompt)
                return ModelResponse(
                    success=True,
                    content=content,
                    latency_ms=int((time.time() - start) * 1000),
                    is_mock=True,
                )
            timeout = int(kwargs.get("timeout", 60) or 60)
            temperature = kwargs.get("temperature")
            max_tokens = kwargs.get("max_tokens")
            if self._PROTOCOL == "anthropic":
                content, tokens = _call_anthropic(
                    self._config.api_key,
                    self._config.model_name,
                    system_prompt,
                    prompt,
                    timeout=timeout,
                    base_url=self._config.base_url,
                    max_tokens=int(max_tokens or 4096),
                    temperature=temperature,
                )
            elif self._PROTOCOL == "google":
                content, tokens = _call_google(
                    self._config.api_key,
                    self._config.model_name,
                    system_prompt,
                    prompt,
                    timeout=timeout,
                    base_url=self._config.base_url,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
            else:
                content, tokens = _call_openai_compatible(
                    self._config.api_key,
                    self._config.base_url,
                    self._config.model_name,
                    [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": prompt},
                    ],
                    timeout=timeout,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
            return ModelResponse(
                success=True,
                content=content,
                tokens_used=tokens,
                latency_ms=int((time.time() - start) * 1000),
            )
        except Exception as e:
            return ModelResponse(
                success=False,
                error=str(e),
                latency_ms=int((time.time() - start) * 1000),
            )

    def get_config(self) -> ModelConfig:
        return self._config

    def validate(self) -> bool:
        return bool(self._config.api_key)

    def _mock(self, prompt: str) -> str:
        label = self._MOCK_LABEL or self._VENDOR
        return f'{{"task":"requirement","status":"mock","note":"{label} - set API key for real call"}}'


# ========== 7 家云端厂商适配器 ==========

class OpenAIAdapter(_CloudModelAdapter):
    _VENDOR = "OpenAI"
    _TIER = ModelTier.TIER_2
    _PROTOCOL = "openai"
    _MOCK_LABEL = "OpenAI"


class AnthropicAdapter(_CloudModelAdapter):
    _VENDOR = "Anthropic"
    _TIER = ModelTier.TIER_2
    _PROTOCOL = "anthropic"
    _MOCK_LABEL = "Anthropic"


class GoogleAdapter(_CloudModelAdapter):
    _VENDOR = "Google"
    _TIER = ModelTier.TIER_2
    _PROTOCOL = "google"
    _MOCK_LABEL = "Google"


class DeepSeekAdapter(_CloudModelAdapter):
    _VENDOR = "DeepSeek"
    _TIER = ModelTier.TIER_3
    _PROTOCOL = "openai"
    _MOCK_LABEL = "DeepSeek"


class MiniMaxAdapter(_CloudModelAdapter):
    _VENDOR = "MiniMax"
    _TIER = ModelTier.TIER_3
    _PROTOCOL = "openai"
    _MOCK_LABEL = "MiniMax"


class QwenAdapter(_CloudModelAdapter):
    _VENDOR = "Alibaba"
    _TIER = ModelTier.TIER_3
    _PROTOCOL = "openai"
    _MOCK_LABEL = "Qwen"


class GlmAdapter(_CloudModelAdapter):
    _VENDOR = "ZhipuAI"
    _TIER = ModelTier.TIER_3
    _PROTOCOL = "openai"
    _MOCK_LABEL = "GLM"


_ADAPTER_CLASSES = {
    "OpenAI": OpenAIAdapter,
    "Anthropic": AnthropicAdapter,
    "Google": GoogleAdapter,
    "DeepSeek": DeepSeekAdapter,
    "MiniMax": MiniMaxAdapter,
    "Alibaba": QwenAdapter,
    "ZhipuAI": GlmAdapter,
}


# ========== 注册所有适配器 ==========

def register_all_adapters(
    api_keys: Optional[Dict[str, Union[str, Dict[str, str]]]] = None,
) -> ModelRegistry:
    """
    注册全部7家云端模型适配器。
    api_keys 支持两种条目格式：
      - 字符串：{"OpenAI": "sk-xxx"}
      - 字典：  {"DeepSeek": {"api_key": "sk-xxx", "base_url": "...", "model": "..."}}
    """
    api_keys = api_keys or {}
    for vendor, cls in _ADAPTER_CLASSES.items():
        entry = api_keys.get(vendor, "")
        if isinstance(entry, dict):
            model_registry.register(
                vendor,
                cls(
                    api_key=str(entry.get("api_key", "") or "").strip(),
                    model_name=str(entry.get("model") or entry.get("model_name") or "").strip(),
                    base_url=str(entry.get("base_url") or "").strip(),
                ),
            )
        else:
            model_registry.register(vendor, cls(api_key=str(entry or "").strip()))
    return model_registry
