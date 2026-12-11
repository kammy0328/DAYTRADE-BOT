"""내 주식 분석 (12-11 요청): 일봉 차트 지표 + 증권사 목표주가 컨센서스(Claude 웹 검색).

- 차트 분석: 토스 일봉 200개로 이동평균(5·20·60·120), 추세, RSI(14), 최근 200일 고저 위치, 20·60일 지지·저항,
  기간 수익률, 거래량, 하루 변동폭(ATR). 계산만 하고 판단 문구는 사실 위주로.
- 컨센서스: Claude 가 웹을 검색해 평균·최고·최저 목표가, 투자의견, 리포트 수, 기준일, 출처를 낸다. 모르면 비워 둔다.
  하루 한 번만 (종목별 캐시). 매수·매도 권유는 하지 않는다.
"""
from __future__ import annotations

import logging
from datetime import date

log = logging.getLogger("insight")


def _ma(xs: list[float], n: int) -> float | None:
    return sum(xs[-n:]) / n if len(xs) >= n else None


def _rsi(closes: list[float], n: int = 14) -> float | None:
    if len(closes) < n + 1:
        return None
    gains, losses = [], []
    for a, b in zip(closes[:-1], closes[1:]):
        d = b - a
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag = (ag * (n - 1) + g) / n
        al = (al * (n - 1) + l) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


def tech(daily: list[dict], last: float | None = None) -> dict | None:
    """일봉(오래된 → 최근, 마지막이 오늘일 수 있음)으로 차트 지표."""
    rows = [d for d in daily if d.get("c")]
    if len(rows) < 20:
        return None
    closes = [float(d["c"]) for d in rows]
    if last:
        closes[-1] = float(last)
    highs = [float(d.get("h") or d["c"]) for d in rows]
    lows = [float(d.get("l") or d["c"]) for d in rows]
    vols = [float(d.get("v") or 0) for d in rows]
    c = closes[-1]
    ma = {n: _ma(closes, n) for n in (5, 20, 60, 120)}
    rsi = _rsi(closes)
    hi, lo = max(highs), min(lows)
    prev = closes[:-1]
    sup20, res20 = min(lows[-21:-1]), max(highs[-21:-1])
    sup60 = min(lows[-61:-1]) if len(lows) > 61 else None
    res60 = max(highs[-61:-1]) if len(highs) > 61 else None
    trs = [max(h - l, abs(h - pc), abs(l - pc)) for h, l, pc in zip(highs[1:], lows[1:], closes[:-1])]
    atr = sum(trs[-14:]) / min(14, len(trs)) if trs else None
    ret = {k: (c / closes[-1 - k] - 1) if len(closes) > k else None for k in (5, 20, 60, 120)}
    v20 = sum(vols[-21:-1]) / 20 if len(vols) > 21 else None

    if ma[20] and ma[60] and c > ma[20] > ma[60]:
        trend = "상승 추세 (주가 > 20일선 > 60일선)"
    elif ma[20] and ma[60] and c < ma[20] < ma[60]:
        trend = "하락 추세 (주가 < 20일선 < 60일선)"
    elif ma[20] and c >= ma[20]:
        trend = "단기 반등 (20일선 위, 중기 추세는 아직)"
    else:
        trend = "횡보·약세 (20일선 아래)"
    notes = []
    if rsi is not None:
        notes.append(f"RSI {rsi:.0f}" + (" · 과열권 (70 이상)" if rsi >= 70 else " · 과매도권 (30 이하)" if rsi <= 30 else ""))
    if hi > lo:
        notes.append(f"최근 {len(rows)}거래일 범위에서 {((c - lo) / (hi - lo)) * 100:.0f}% 위치 (최고가 대비 {(c / hi - 1) * 100:+.1f}%)")
    if c > res20:
        notes.append("20일 고점 돌파")
    elif c < sup20:
        notes.append("20일 저점 이탈")
    if ma[5] and ma[20] and len(prev) >= 20:
        p5, p20 = _ma(prev, 5), _ma(prev, 20)
        if p5 and p20 and p5 <= p20 < ma[20] <= ma[5]:
            notes.append("5일선이 20일선 위로 (골든크로스)")
        elif p5 and p20 and p5 >= p20 > ma[20] >= ma[5]:
            notes.append("5일선이 20일선 아래로 (데드크로스)")
    return {"price": c, "ma": ma, "trend": trend, "rsi": rsi, "hi": hi, "lo": lo, "days": len(rows),
            "support": [x for x in (sup20, sup60) if x], "resistance": [x for x in (res20, res60) if x],
            "atr_pct": (atr / c) if atr and c else None, "ret": ret,
            "vol_ratio": (vols[-1] / v20) if v20 else None, "notes": notes}


CONSENSUS_SCHEMA = {
    "type": "object",
    "properties": {
        "target_avg": {"type": ["number", "null"], "description": "증권사 평균(컨센서스) 목표주가. 현지 통화, 숫자만"},
        "target_high": {"type": ["number", "null"]},
        "target_low": {"type": ["number", "null"]},
        "analysts": {"type": ["integer", "null"], "description": "목표가를 낸 증권사·애널리스트 수"},
        "opinion": {"type": ["string", "null"], "description": "투자의견 컨센서스 (예: 매수, 중립, Buy 4.2/5)"},
        "as_of": {"type": ["string", "null"], "description": "자료 기준일 (YYYY-MM-DD 또는 보이는 그대로)"},
        "recent": {"type": "array", "items": {"type": "string"}, "description": "최근 리포트·뉴스 요지 0~3개 (증권사명·날짜 포함, 한 줄씩)"},
        "summary": {"type": "string", "description": "컨센서스와 아래 차트 상태를 함께 본 2~3문장 요약 (한국어). 사실 위주, 매수·매도 권유나 단정 금지"},
        "risks": {"type": "array", "items": {"type": "string"}, "description": "자료에 나온 위험 요인 0~3개"},
    },
    "required": ["summary"],
}


def _chart_line(t: dict | None) -> str:
    if not t:
        return "차트 자료 없음"
    ma = t["ma"]
    parts = [t["trend"], *t["notes"]]
    if ma.get(20):
        parts.append(f"20일선 {ma[20]:,.0f}")
    if ma.get(60):
        parts.append(f"60일선 {ma[60]:,.0f}")
    r20 = t["ret"].get(20)
    if r20 is not None:
        parts.append(f"20거래일 수익률 {r20 * 100:+.1f}%")
    return " · ".join(parts)


async def consensus(claude, name: str, symbol: str, market: str, t: dict | None) -> dict:
    """Claude 웹 검색으로 목표주가 컨센서스. 실패하면 {'error': 이유}."""
    if claude is None or not getattr(claude, "ready", False):
        return {"error": "Claude API 키가 없어 증권사 전망은 찾지 못했습니다 (설정 > AI·재료)"}
    if market == "KR":
        q = (f"국내 주식 {name} (종목코드 {symbol}) 의 최근 증권사 목표주가 컨센서스(평균·최고·최저), 투자의견, "
             f"목표가를 낸 증권사 수, 최근 리포트 요지를 찾아 줘. 네이버 증권·에프앤가이드·한경 컨센서스·증권사 리포트 기사를 우선.")
    else:
        q = (f"US stock {name} ({symbol}): latest analyst consensus price target (average, high, low), rating consensus, "
             f"number of analysts, and recent analyst notes. Prefer MarketBeat, TipRanks, Nasdaq, Reuters, company IR. "
             f"요약·위험 요인은 한국어로.")
    q += f"\n\n지금 가격 {t['price']:,.2f} · 차트: {_chart_line(t)}" if t else ""
    system = ("너는 주식 리서치 보조다. 웹 검색 결과에 실제로 나온 숫자만 쓴다. 찾지 못한 값은 null 로 둔다. "
              "목표가는 최근 3개월 자료를 우선하고, 기준일을 적는다. 사지·팔지 권유하거나 오를 것이라 단정하지 않는다.")
    out, src = await claude.ask_web_json(system, q, CONSENSUS_SCHEMA, max_uses=4, purpose="insight")
    if out is None:
        return {"error": getattr(claude, "last_error", "") or "검색 실패", "sources": src}
    out = dict(out)
    out["sources"] = src[:6]
    out["day"] = date.today().isoformat()
    for k in ("target_avg", "target_high", "target_low"):
        try:
            out[k] = float(out[k]) if out.get(k) not in (None, "") else None
        except (TypeError, ValueError):
            out[k] = None
    return out
