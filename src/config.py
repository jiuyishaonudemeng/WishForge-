"""
WishForge 统一配置与路径解析模块

- 统一 api_keys.json 解析：兼容多厂商字典格式、单模型扁平格式与环境变量覆盖
- 动态解析嘉立创 EDA 客户端可执行文件与本地工程目录（消除硬编码用户路径）
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Dict, Optional


VENDOR_DEFAULTS: Dict[str, Dict[str, str]] = {
    "OpenAI": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o",
        "env_key": "OPENAI_API_KEY",
    },
    "Anthropic": {
        "base_url": "https://api.anthropic.com/v1",
        "model": "claude-sonnet-4-20250514",
        "env_key": "ANTHROPIC_API_KEY",
    },
    "Google": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "model": "gemini-2.5-pro",
        "env_key": "GOOGLE_API_KEY",
    },
    "DeepSeek": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "env_key": "DEEPSEEK_API_KEY",
    },
    "MiniMax": {
        "base_url": "https://api.minimax.chat/v1",
        "model": "MiniMax-4",
        "env_key": "MINIMAX_API_KEY",
    },
    "Alibaba": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen3-max",
        "env_key": "DASHSCOPE_API_KEY",
    },
    "ZhipuAI": {
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4.6",
        "env_key": "ZHIPU_API_KEY",
    },
}

_VENDOR_ALIASES = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "claude": "Anthropic",
    "google": "Google",
    "gemini": "Google",
    "deepseek": "DeepSeek",
    "minimax": "MiniMax",
    "alibaba": "Alibaba",
    "qwen": "Alibaba",
    "zhipuai": "ZhipuAI",
    "zhipu": "ZhipuAI",
    "glm": "ZhipuAI",
}

_OPENAI_COMPAT_VENDORS = ("DeepSeek", "OpenAI", "Alibaba", "ZhipuAI", "MiniMax")


def _default_key_file() -> Path:
    return Path(__file__).resolve().parent.parent / "api_keys.json"


def _read_key_file(key_file: Optional[str] = None) -> dict:
    path = Path(key_file) if key_file else _default_key_file()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as e:
        print(f"[config] 读取密钥配置失败 {path}: {e}", file=sys.stderr)
        return {}


def _infer_vendor_from_url_or_model(base_url: str, model: str) -> str:
    text = f"{base_url} {model}".lower()
    for alias, canonical in _VENDOR_ALIASES.items():
        if alias in text:
            return canonical
    if "dashscope" in text:
        return "Alibaba"
    if "bigmodel" in text:
        return "ZhipuAI"
    if "gpt" in text or "o1" in text or "o3" in text:
        return "OpenAI"
    return ""


def load_vendor_api_keys(key_file: Optional[str] = None) -> Dict[str, str]:
    """
    加载多厂商 API Key 映射，供多模型编排器使用。
    兼容：
      1) {"OpenAI": "sk-...", "DeepSeek": "sk-..."}
      2) {"DeepSeek": {"api_key": "sk-...", ...}}
      3) {"api_key": "sk-...", "base_url": "...", "model": "..."}
      4) 环境变量 WISHFORGE_API_KEY / DEEPSEEK_API_KEY / OPENAI_API_KEY 等
    """
    raw = _read_key_file(key_file)
    keys: Dict[str, str] = {}

    # 1. 从环境变量读取已知厂商 Key
    for vendor, meta in VENDOR_DEFAULTS.items():
        env_val = os.environ.get(meta["env_key"], "").strip()
        if env_val:
            keys[vendor] = env_val
    if not keys.get("Alibaba"):
        ali_alt = os.environ.get("ALIBABA_API_KEY", "").strip()
        if ali_alt:
            keys["Alibaba"] = ali_alt

    # 2. 从 api_keys.json 读取厂商键值
    vendors_block = raw.get("vendors") if isinstance(raw.get("vendors"), dict) else raw
    for k, v in vendors_block.items():
        canonical = _VENDOR_ALIASES.get(str(k).strip().lower())
        if not canonical:
            continue
        if isinstance(v, str) and v.strip():
            keys[canonical] = v.strip()
        elif isinstance(v, dict) and str(v.get("api_key", "")).strip():
            keys[canonical] = str(v["api_key"]).strip()

    # 3. 兼容扁平单模型格式 {"api_key": "...", "base_url": "...", "model": "..."}
    flat_key = os.environ.get("WISHFORGE_API_KEY", "").strip() or str(raw.get("api_key", "")).strip()
    if flat_key:
        base_url = os.environ.get("WISHFORGE_BASE_URL", "").strip() or str(raw.get("base_url", "")).strip()
        model = os.environ.get("WISHFORGE_MODEL", "").strip() or str(raw.get("model", "")).strip()
        inferred = _infer_vendor_from_url_or_model(base_url, model) or "DeepSeek"
        keys.setdefault(inferred, flat_key)

    return keys


def load_vendor_configs(key_file: Optional[str] = None) -> Dict[str, Dict[str, str]]:
    """
    加载多厂商完整配置（api_key / base_url / model），供编排器与适配器使用。
    兼容字符串值与字典值（{"api_key", "base_url", "model"}），环境变量优先于默认值。
    """
    raw = _read_key_file(key_file)
    vendors_block = raw.get("vendors") if isinstance(raw.get("vendors"), dict) else raw
    keys = load_vendor_api_keys(key_file)
    configs: Dict[str, Dict[str, str]] = {}

    raw_by_canonical: Dict[str, dict] = {}
    for k, v in vendors_block.items():
        canonical = _VENDOR_ALIASES.get(str(k).strip().lower())
        if canonical and isinstance(v, dict):
            raw_by_canonical[canonical] = v

    for vendor, api_key in keys.items():
        meta = dict(VENDOR_DEFAULTS.get(vendor, {"base_url": "", "model": ""}))
        entry = raw_by_canonical.get(vendor) or {}
        base_url = str(entry.get("base_url") or meta.get("base_url", "")).strip()
        model = str(entry.get("model") or meta.get("model", "")).strip()
        configs[vendor] = {
            "api_key": api_key,
            "base_url": base_url,
            "model": model,
        }

    # 若使用扁平 WISHFORGE_API_KEY / api_keys.json 扁平格式，透传自定义 base_url / model
    flat_key = os.environ.get("WISHFORGE_API_KEY", "").strip() or str(raw.get("api_key", "")).strip()
    if flat_key:
        flat_url = os.environ.get("WISHFORGE_BASE_URL", "").strip() or str(raw.get("base_url", "")).strip()
        flat_model = os.environ.get("WISHFORGE_MODEL", "").strip() or str(raw.get("model", "")).strip()
        inferred = _infer_vendor_from_url_or_model(flat_url, flat_model) or "DeepSeek"
        if inferred in configs:
            if flat_url and not raw_by_canonical.get(inferred, {}).get("base_url"):
                configs[inferred]["base_url"] = flat_url
            if flat_model and not raw_by_canonical.get(inferred, {}).get("model"):
                configs[inferred]["model"] = flat_model

    return configs


def load_active_model_config(
    key_file: Optional[str] = None,
    preferred_vendor: str = "",
) -> Dict[str, str]:
    """
    为许愿引擎解析当前可用的单模型调用配置：
    返回 {"vendor": ..., "api_key": ..., "base_url": ..., "model": ...}。

    优先级：
      1) 环境变量 WISHFORGE_API_KEY（配合 WISHFORGE_BASE_URL / WISHFORGE_MODEL）
      2) api_keys.json 扁平格式 {"api_key", "base_url", "model"}
      3) preferred_vendor 或 api_keys.json 中的 "preferred"/"preferred_vendor"
      4) api_keys.json / 环境变量中首个可用的 OpenAI 兼容厂商（DeepSeek/OpenAI/Alibaba/ZhipuAI/MiniMax）
         或其他已配置厂商（Anthropic/Google）
    """
    raw = _read_key_file(key_file)
    default_url = VENDOR_DEFAULTS["DeepSeek"]["base_url"]
    default_model = VENDOR_DEFAULTS["DeepSeek"]["model"]

    # 1) 显式 WISHFORGE_API_KEY 环境变量
    env_key = os.environ.get("WISHFORGE_API_KEY", "").strip()
    if env_key:
        base_url = os.environ.get("WISHFORGE_BASE_URL", "").strip() or str(raw.get("base_url", "")).strip() or default_url
        model = os.environ.get("WISHFORGE_MODEL", "").strip() or str(raw.get("model", "")).strip() or default_model
        vendor = _infer_vendor_from_url_or_model(base_url, model) or "Custom"
        return {"vendor": vendor, "api_key": env_key, "base_url": base_url, "model": model}

    # 2) api_keys.json 扁平配置
    flat_key = str(raw.get("api_key", "")).strip()
    if flat_key:
        base_url = str(raw.get("base_url", "")).strip() or default_url
        model = str(raw.get("model", "")).strip() or default_model
        vendor = _infer_vendor_from_url_or_model(base_url, model) or "Custom"
        return {"vendor": vendor, "api_key": flat_key, "base_url": base_url, "model": model}

    # 3) 多厂商映射格式
    vendor_keys = load_vendor_api_keys(key_file)
    pref = (
        preferred_vendor
        or str(raw.get("preferred_vendor", "") or raw.get("preferred", "")).strip()
    )
    pref_canonical = _VENDOR_ALIASES.get(pref.lower(), pref)

    ordered = []
    if pref_canonical and pref_canonical in vendor_keys:
        ordered.append(pref_canonical)
    for v in _OPENAI_COMPAT_VENDORS + ("Anthropic", "Google"):
        if v in vendor_keys and v not in ordered:
            ordered.append(v)

    if ordered:
        chosen = ordered[0]
        meta = dict(VENDOR_DEFAULTS[chosen])
        vendors_block = raw.get("vendors") if isinstance(raw.get("vendors"), dict) else raw
        raw_entry = vendors_block.get(chosen)
        if isinstance(raw_entry, dict):
            meta["base_url"] = str(raw_entry.get("base_url") or meta["base_url"])
            meta["model"] = str(raw_entry.get("model") or meta["model"])
        return {
            "vendor": chosen,
            "api_key": vendor_keys[chosen],
            "base_url": meta["base_url"],
            "model": meta["model"],
        }

    return {"vendor": "", "api_key": "", "base_url": default_url, "model": default_model}


def get_default_projects_dir() -> Path:
    """
    动态解析嘉立创 EDA 专业版默认本地工程目录，避免硬编码个人用户路径。
    """
    env_dir = os.environ.get("LCEDA_PROJECTS_DIR", "").strip()
    if env_dir:
        return Path(env_dir)

    home = Path.home()
    candidates = [
        home / "Documents" / "LCEDA-Pro" / "projects",
        home / "文档" / "LCEDA-Pro" / "projects",
    ]
    for cand in candidates:
        if cand.is_dir():
            return cand
    return candidates[0]


def resolve_eda_cli_exe(eda_path: str = "") -> str:
    """
    解析 lceda-pro CLI 可执行路径：
    1) 显式传入的 eda_path（目录或可执行文件）
    2) 环境变量 LCEDA_CLI_EXE（文件或安装目录）
    3) PATH 中的 lceda-pro
    4) 常见 Windows 安装路径
    """
    candidates_in = [eda_path, os.environ.get("LCEDA_CLI_EXE", "").strip()]
    for raw in candidates_in:
        if not raw:
            continue
        p = Path(raw)
        if p.is_file():
            return str(p)
        for name in ("lceda-pro.exe", "lceda-pro.EXE", "lceda-pro"):
            cand = p / name
            if cand.is_file():
                return str(cand)

    found = shutil.which("lceda-pro")
    if found:
        return found

    common = [
        Path(r"D:\lceda-pro\lceda-pro.EXE"),
        Path(r"C:\Program Files\lceda-pro\lceda-pro.EXE"),
        Path(r"C:\Program Files (x86)\lceda-pro\lceda-pro.EXE"),
    ]
    for cand in common:
        if cand.is_file():
            return str(cand)

    return "lceda-pro"


def redact_local_paths(val):
    """递归脱敏字符串中的个人用户目录路径（避免写入交付 manifest.json）。"""
    if isinstance(val, str):
        s = re.sub(r"[A-Za-z]:[/\\]+Users[/\\]+(?!<|your|example)[^/\\]+", "<USER_HOME>", val)
        s = re.sub(r"[A-Za-z]:[/\\]+UserData[/\\]+Desktop", "<DESKTOP>", s, flags=re.I)
        return s
    if isinstance(val, list):
        return [redact_local_paths(x) for x in val]
    if isinstance(val, dict):
        return {k: redact_local_paths(v) for k, v in val.items()}
    return val
