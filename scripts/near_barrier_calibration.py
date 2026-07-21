"""近障碍区间 touch 概率校准检验。

对每个 (recommendation_run 时点 × 市场) 提取：
  - model_yes_prob        模型触碰概率
  - prob_yes_calibrated   校准后触碰概率
  - current_yes_price     市场隐含触碰概率
  - distance_pct          当时距 barrier 距离
按最终该市场是否被触碰（月末结算 payout）结算，按 distance 分桶比较：
  模型 vs 市场 vs 实际频率，看近障碍区间谁被系统性错误定价。

只用已结算月份（4/5/6 月），7 月未结束不纳入结算统计。
"""
import sys, json, re
from collections import defaultdict
sys.path.insert(0, '/root/auto_polymarket')

from data.database import get_cursor
from services.monthly_goal_attribution import _monthly_event_resolution_by_token

MONTHS = {
    "2026-04": "what-price-will-bitcoin-hit-in-april-2026",
    "2026-05": "what-price-will-bitcoin-hit-in-may-2026",
    "2026-06": "what-price-will-bitcoin-hit-in-june-2026",
}

def build_touch_map():
    """(ym, question小写) -> touched(bool)。

    touched = 该市场【Yes】outcome 最终结算为赢（Yes 最终价≈1）。
    直接查 gamma，按 outcomes 顺序取 Yes 对应的 outcomePrice，避免
    _monthly_event_resolution_by_token 里 question 级别 payout 被 No 覆盖的问题。
    """
    import requests

    def _ensure_list(v):
        if isinstance(v, list):
            return v
        if isinstance(v, str):
            try:
                p = json.loads(v)
                return p if isinstance(p, list) else []
            except json.JSONDecodeError:
                return []
        return []

    touched = {}
    for ym, slug in MONTHS.items():
        r = requests.get(f"https://gamma-api.polymarket.com/events/slug/{slug}", timeout=20)
        ev = r.json()
        for m in ev.get("markets") or []:
            q = str(m.get("question") or "").strip().lower()
            outcomes = [str(o).lower() for o in _ensure_list(m.get("outcomes"))]
            prices = [float(p) for p in _ensure_list(m.get("outcomePrices")) if p not in (None, "")]
            if not q or "yes" not in outcomes or len(prices) != len(outcomes):
                continue
            # 只纳入已结算（价格是 0/1 的干净结算）
            if not all(pp <= 0.001 or pp >= 0.999 for pp in prices):
                continue
            yes_idx = outcomes.index("yes")
            touched[(ym, q)] = prices[yes_idx] >= 0.999
    return touched


def iter_run_markets():
    """产出 (ym, created_at, market_dict) for each swing_opportunity across runs."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT created_at, to_char(created_at,'YYYY-MM') ym, input_snapshot
            FROM recommendation_runs
            WHERE profile='analyze' AND status IN ('completed','partial')
              AND input_snapshot IS NOT NULL
              AND to_char(created_at,'YYYY-MM') IN ('2026-04','2026-05','2026-06')
            ORDER BY created_at ASC
        """)
        rows = cur.fetchall()
    for r in rows:
        snap = r["input_snapshot"]
        if isinstance(snap, str):
            snap = json.loads(snap)
        poc = (snap or {}).get("profit_optimization_context") or {}
        for m in poc.get("swing_opportunities") or []:
            if isinstance(m, dict):
                yield r["ym"], r["created_at"], m


def bucket_of(dist):
    if dist is None:
        return None
    if dist <= 2.5:
        return "0-2.5%"
    if dist <= 4.0:
        return "2.5-4%"
    if dist <= 6.0:
        return "4-6%"
    if dist <= 10.0:
        return "6-10%"
    return ">10%"


def main():
    touch = build_touch_map()
    print(f"已结算 (月,问题) 条目: {len(touch)}\n")

    # 每个桶收集：模型概率、校准概率、市场价、实际是否触碰
    agg = defaultdict(lambda: {"n": 0, "model": 0.0, "calib": 0.0, "mkt": 0.0,
                               "actual": 0, "brier_model": 0.0, "brier_mkt": 0.0})
    matched = 0
    unmatched = 0
    for ym, created_at, m in iter_run_markets():
        q = str(m.get("question") or "").strip().lower()
        key = (ym, q)
        if key not in touch:
            unmatched += 1
            continue
        dist = m.get("distance_pct")
        b = bucket_of(dist)
        if b is None:
            continue
        model = m.get("model_yes_prob")
        calib = m.get("prob_yes_calibrated")
        mkt = m.get("current_yes_price")
        if model is None or mkt is None:
            continue
        actual = 1 if touch[key] else 0
        matched += 1
        a = agg[b]
        a["n"] += 1
        a["model"] += float(model)
        a["calib"] += float(calib) if calib is not None else float(model)
        a["mkt"] += float(mkt)
        a["actual"] += actual
        a["brier_model"] += (float(model) - actual) ** 2
        a["brier_mkt"] += (float(mkt) - actual) ** 2

    print(f"matched (run市场↔结算): {matched}   unmatched: {unmatched}\n")
    order = ["0-2.5%", "2.5-4%", "4-6%", "6-10%", ">10%"]
    hdr = f"{'距离桶':>8} {'样本':>6} {'模型P':>7} {'校准P':>7} {'市场P':>7} {'实际频率':>8} {'模型-实际':>9} {'市场-实际':>9} {'Brier模型':>9} {'Brier市场':>9}"
    print(hdr)
    print("-" * len(hdr))
    for b in order:
        if b not in agg:
            continue
        a = agg[b]
        n = a["n"]
        if n == 0:
            continue
        mp, cp, kp = a["model"]/n, a["calib"]/n, a["mkt"]/n
        af = a["actual"]/n
        print(f"{b:>8} {n:>6} {mp:>7.3f} {cp:>7.3f} {kp:>7.3f} {af:>8.3f} "
              f"{mp-af:>+9.3f} {kp-af:>+9.3f} {a['brier_model']/n:>9.4f} {a['brier_mkt']/n:>9.4f}")


if __name__ == "__main__":
    main()
