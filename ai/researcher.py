"""
Researcher Module for Polymarket Analysis (DeepSeek-V4-Pro / 147ai 代理)。

已从 Google genai SDK 迁移到 OpenAI 兼容端点 + Tavily 联网搜索:
- 市场分析 (analyze_market_with_grounding) 采用两段式:
  ① Tavily 抓实时新闻 + 来源 URL;
  ② DeepSeek 主模型用 json_object 做结构化分析, 把搜索结果注入 prompt。
- PathView shadow (analyze_pathview_for_advisory) 不需要联网, 直接主模型单调用。
"""
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Dict, Any, Optional

from ai.openai_client import chat_json, tavily_search
from ai.prompts import (
    RESPONSE_SCHEMA,
    get_system_instruction,
    get_user_prompt,
    PATHVIEW_AI_SCHEMA,
    get_pathview_ai_system_instruction,
    get_pathview_ai_user_prompt,
)

ET_TIMEZONE = ZoneInfo("America/New_York")


def _dedupe_grounding_sources(sources: list[dict]) -> list[dict]:
    """按 URL 去重，保留前序来源。"""
    seen: set[str] = set()
    deduped: list[dict] = []
    for src in sources:
        url = str(src.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        deduped.append(src)
    return deduped


def _ensure_news_factors_from_grounding(result: Dict[str, Any], sources: list[dict]) -> None:
    """
    保证 BTC短期预测.新闻驱动因子 引用外部检索来源。
    若模型未给出来源URL，则基于 grounding sources 进行兜底填充。
    """
    btc_prediction = result.get("BTC短期预测")
    if not isinstance(btc_prediction, dict):
        return

    news_factors = btc_prediction.get("新闻驱动因子")
    if not isinstance(news_factors, list):
        news_factors = []

    deduped_sources = _dedupe_grounding_sources(sources)
    if not deduped_sources:
        return
    grounded_urls = {str(src.get("url") or "").strip() for src in deduped_sources}
    news_urls = {
        str(item.get("来源") or "").strip()
        for item in news_factors
        if isinstance(item, dict)
    }
    if grounded_urls.intersection(news_urls):
        return

    fallback_items = []
    for src in deduped_sources[:3]:
        title = str(src.get("title") or "").strip() or "外部检索新闻"
        url = str(src.get("url") or "").strip()
        fallback_items.append(
            {
                "事件": title,
                "方向偏置": "偏震荡",
                "影响说明": "该条目来自外部检索来源，请结合K线与成交量确认其方向强度。",
                "发布时间": "未知",
                "来源": url,
            }
        )
    if fallback_items:
        btc_prediction["新闻驱动因子"] = fallback_items


def _gather_news(query: str) -> tuple[str, list[dict]]:
    """搜索阶段: 调 Tavily 抓实时新闻 + 来源。失败则返回空, 不阻断主分析。"""
    try:
        return tavily_search(query, max_results=5)
    except Exception:
        # 搜索失败不应让整个分析挂掉; 主模型仍可基于内部知识与输入数据输出,
        # 后续 _ensure_news_factors_from_grounding 兜底补来源。
        return "", []


def _augment_prompt_with_news(user_prompt: str, news_text: str, sources: list[dict]) -> str:
    """把搜索阶段的新闻正文与来源 URL 注入主模型 user prompt。"""
    if not news_text and not sources:
        return user_prompt
    src_lines = "\n".join(
        f"- {str(s.get('title') or '').strip()}: {str(s.get('url') or '').strip()}"
        for s in _dedupe_grounding_sources(sources)
    )
    block = (
        "\n\n# 外部实时检索结果 (来自 Tavily 联网搜索, 用于校准新闻驱动因子)\n"
        "请把下列检索到的新闻/事件作为『BTC短期预测.新闻驱动因子』的来源依据, "
        "为每条相关因子填写真实可访问的来源URL (取自下方列表), 不要编造URL。\n"
        f"## 检索正文\n{news_text or '（无正文）'}\n"
        f"## 来源列表\n{src_lines or '（无来源）'}\n"
    )
    return user_prompt + block


def analyze_market_with_grounding(
    polymarket_status: list,
    btc_4h_k_data: list,
    btc_1d_k_data: list,
    daily_volatility_profile: dict,
    intraday_volatility_hint: dict,
    future_possibility_context: dict,
    profit_optimization_context: dict,
    market_sentiment_and_funding: dict,
    polymarket_event_situation: dict,
    usdc_balance: str,
    recommendation_memory_context: dict | None = None,
    previous_report: dict | None = None,
    operator_intent: str | None = None,
    monthly_target: str = "月度净值目标 +20%",
) -> Dict[str, Any]:
    """
    Analyze the polymarket positions, orders, event situation, USDC balance, and btc 4h k data.
    previous_report: 上一时间段的报告内容，供本次输出参考与延续。
    operator_intent: 本次分析的操作员意图，如持仓偏好、当前判断等，优先于默认策略。
    monthly_target: 本月收益目标，用于调整策略激进度。
    """
    
    # Get current date for temporal context
    current_date = datetime.now(ET_TIMEZONE).strftime("%Y-%m-%d")

    system_instruction = get_system_instruction(current_date, monthly_target=monthly_target)
    user_prompt = get_user_prompt(
        polymarket_status,
        btc_4h_k_data,
        btc_1d_k_data,
        daily_volatility_profile,
        intraday_volatility_hint,
        future_possibility_context,
        profit_optimization_context,
        market_sentiment_and_funding,
        polymarket_event_situation,
        usdc_balance,
        recommendation_memory_context=recommendation_memory_context,
        previous_report=previous_report,
        operator_intent=operator_intent,
    )

    try:
        # 阶段①: Tavily 联网搜索 BTC 实时新闻与来源
        news_text, sources = _gather_news(
            f"Latest Bitcoin (BTC) price-moving news and macro/crypto headlines as of {current_date}. "
            "Include ETF flows, regulation, macro, and notable on-chain or market events."
        )
        # 阶段②: DeepSeek 主模型结构化分析, 注入搜索结果
        augmented_prompt = _augment_prompt_with_news(user_prompt, news_text, sources)
        result = chat_json(
            system=system_instruction,
            user=augmented_prompt,
            schema=RESPONSE_SCHEMA,
            temperature=0.4,  # 金融分析需要一致性，低温优于高温
            max_tokens=16384,
        )
        _ensure_news_factors_from_grounding(result, sources)
        return result

    except Exception as e:
        raise Exception(f"Error calling analysis API: {str(e)}") from e


def analyze_pathview_for_advisory(
    *,
    batch_id: int,
    batch_as_of_utc: str,
    current_btc_price: float,
    days_left: float,
    gbm_sigma_daily: float,
    gbm_drift_daily: float,
    sigma_source: str,
    btc_panels: dict,
    tokens: list,
    baseline_fair_by_token: dict,
    market_context: Optional[dict] = None,
    temperature: float = 0.3,
    max_output_tokens: int = 32768,
) -> Dict[str, Any]:
    """B3: AI PathView shadow estimator. Returns parsed JSON dict matching
    PATHVIEW_AI_SCHEMA. Caller must validate via pathview_validator before
    persisting. NEVER drives production trading."""
    user_prompt = get_pathview_ai_user_prompt(
        batch_id=batch_id,
        batch_as_of_utc=batch_as_of_utc,
        current_btc_price=current_btc_price,
        days_left=days_left,
        gbm_sigma=gbm_sigma_daily,
        gbm_drift=gbm_drift_daily,
        sigma_source=sigma_source,
        btc_panels=btc_panels,
        tokens=tokens,
        baseline_fair_by_token=baseline_fair_by_token,
        market_context=market_context or {},
    )
    return chat_json(
        system=get_pathview_ai_system_instruction(),
        user=user_prompt,
        schema=PATHVIEW_AI_SCHEMA,
        temperature=temperature,
        max_tokens=max_output_tokens,
    )
