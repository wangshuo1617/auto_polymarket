"""DeepSeek-V4-Pro (147ai OpenAI 兼容代理) 共享客户端 + Tavily 联网搜索适配。

position analyze 已从 Google genai SDK 迁移到 OpenAI 兼容的 /v1/chat/completions:
- 主分析模型 (DEEPSEEK_MODEL_ID, 默认 deepseek-v4-pro): 用 response_format=
  json_object 做结构化输出。DeepSeek 不支持 OpenAI 的 strict json_schema，
  因此把松散 schema 紧凑注入 prompt，让模型按字段输出，解析阶段再做围栏兜底。
- 联网搜索走 Tavily REST API (非 OpenAI 兼容)，返回结果 reshape 成与原 Gemini
  grounding 一致的 [{url, title}] 形状，可直接喂给 _ensure_news_factors_from_grounding。
"""
from __future__ import annotations

import json
from typing import Any, Optional

import requests
from openai import OpenAI

from config import (
    DEEPSEEK_API_KEY,
    DEEPSEEK_BASE_URL,
    DEEPSEEK_MODEL_ID,
    TAVILY_API_KEY,
    TAVILY_SEARCH_URL,
)

_client: Optional[OpenAI] = None

def get_client() -> OpenAI:
    """惰性初始化共享 OpenAI 客户端 (指向 147ai 代理 / DeepSeek)。"""
    global _client
    if _client is None:
        if not DEEPSEEK_API_KEY:
            raise ValueError(
                "DEEPSEEK_API_KEY (或回退的 OPENAI_API_KEY) 未设置, 请检查 .env"
            )
        _client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL)
    return _client


def _extract_json(text: str) -> dict[str, Any]:
    """容错解析: 直接 parse, 失败则剥离 ```json``` 围栏后再 parse。"""
    text = (text or "").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    if "```json" in text:
        s = text.find("```json") + 7
        e = text.find("```", s)
        text = text[s:e].strip()
    elif "```" in text:
        s = text.find("```") + 3
        e = text.find("```", s)
        text = text[s:e].strip()
    return json.loads(text)


def _schema_hint(schema: dict[str, Any]) -> str:
    """把松散 schema 紧凑序列化, 注入 prompt 供 DeepSeek 按字段输出。

    DeepSeek 只支持 response_format=json_object (保证是合法 JSON), 不支持
    strict json_schema (无法硬保证字段齐全)。这里把 schema 作为软约束写进
    prompt，配合 _ensure_* 兜底逻辑覆盖模型偶发漏字段。
    """
    compact = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    return (
        "\n\n# 输出格式要求 (强制)\n"
        "你必须只输出一个 JSON 对象, 不要输出任何解释性文字或 Markdown 围栏。\n"
        "该 JSON 必须严格符合下面的 JSON Schema (字段名、层级、enum 取值一致, "
        "不要新增 schema 之外的顶层字段):\n"
        f"{compact}\n"
    )
def chat_json(
    *,
    system: str,
    user: str,
    schema: dict[str, Any],
    model: Optional[str] = None,
    temperature: float = 0.4,
    max_tokens: int = 16384,
) -> dict[str, Any]:
    """用主模型 (DeepSeek) 做结构化输出调用, 返回已解析的 dict。

    schema 以软约束形式注入 prompt; response_format=json_object 保证返回是
    合法 JSON。解析阶段保留围栏剥离兜底以防代理包裹 Markdown。
    """
    client = get_client()
    resp = client.chat.completions.create(
        model=model or DEEPSEEK_MODEL_ID,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user + _schema_hint(schema)},
        ],
        response_format={"type": "json_object"},
        temperature=temperature,
        max_tokens=max_tokens,
    )
    content = resp.choices[0].message.content
    return _extract_json(content)


def tavily_search(
    query: str,
    *,
    max_results: int = 5,
    timeout: float = 20.0,
) -> tuple[str, list[dict[str, str]]]:
    """用 Tavily REST API 做联网搜索, 返回 (摘要正文, 来源列表[{url,title}])。

    来源形状与原 Gemini grounding sources 一致, 可直接喂给
    _ensure_news_factors_from_grounding。key 缺失或请求失败时由调用方兜底,
    这里对 key 缺失直接抛出, 网络异常则让 requests 抛出交上层 try 捕获。
    """
    if not TAVILY_API_KEY:
        raise ValueError("TAVILY_API_KEY 未设置, 无法联网检索")
    resp = requests.post(
        TAVILY_SEARCH_URL,
        json={
            "api_key": TAVILY_API_KEY,
            "query": query,
            "search_depth": "basic",
            "include_answer": True,
            "max_results": max_results,
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    answer = str(data.get("answer") or "").strip()
    sources: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in data.get("results") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        title = str(item.get("title") or "").strip() or url
        sources.append({"url": url, "title": title})
    return answer, sources


