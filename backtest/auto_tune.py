"""자동 판단: 장 마감 뒤 최근 거래일을 후보 전략마다 리플레이해 성적표를 갱신하고 다음 거래일 전략을 고른다.

- 후보: 모멘텀 돌파(여러 청산 방식), 눌림 재돌파(종일/오전), 스캘핑 2종
- 성적표(data/wf_matrix_{market}.json): 후보 × 날짜 → 그날 순수익률. 이미 계산한 날은 다시 돌리지 않는다
- 고르는 법 (보수적): 검증된 기본 전략(mom_base)을 그대로 쓰고,
  · 최근 30거래일(최소 20일 쌓인 뒤) 합계 수익이 기본 전략보다 2%p 이상 높은 후보가 있으면 그 후보로 교체
  · 기본 전략이 30일 동안 -3% 이하이고 모든 후보가 손실이면 관망
  2026-11~12 리플레이에서 10일 성적으로 매일 바꾸는 방식은 국내·미국 모두 기본 고정보다 나빴다
  (국내 +1.39% → +0.81%, 미국 +0.70% → +0.10%). 하루하루 성적은 운이 커서 짧게 보고 바꾸면 소음을 쫓게 된다.
- 결과는 data/active_params_{market}.json 에 쓰고, 엔진이 다음 거래일 시작 전에 다시 읽는다
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
from datetime import date, datetime, timedelta

from backtest.walkforward import candidates, make_settings, write_active
from config.settings import DATA_DIR

log = logging.getLogger("auto_tune")

DEFAULT = "mom_base"
LOOKBACK = 60          # 비교 기간 (거래일). 매일 하루씩 쌓여 60거래일까지 늘어난다 (한 달 장세에 휘둘리지 않게)
FIRST_DAYS = 30        # 처음(또는 계산 방식이 바뀌어 새로) 만들 때 받는 거래일 수
MIN_DAYS = 20          # 이만큼 쌓이기 전에는 기본 전략 유지
# 교체 기준 (2026-12-08 개정): 합계가 기본보다 1%p 이상 높고, 비교 기간을 앞·뒤로 나눠도 양쪽 모두 기본 이상.
# 예전 기준(2%p)은 세 데이터(토스 실데이터 22일·리플레이 미국 19일·국내 20일)에서 한 번도 교체하지 못했고,
# 새 기준은 같은 데이터에서 손해 없이 토스 실데이터 구간 +0.37% → +0.83% (교체 1회).
SWITCH_MARGIN = 0.01
# 교체 신뢰도: 날짜를 다시 뽑아(부트스트랩) 기본보다 나을 확률. 몇 날 우연히 이긴 후보로 바꾸지 않게
CONF_MIN = 0.80
CONF_MIN_DAYS = 8          # 기본과 결과가 다른 날이 이보다 적으면 판단하지 않는다
RECENT_DAYS = 10       # 기간 조정: 전체(최대 60일)·앞뒤 절반에 더해 최근 10거래일에서도 기본보다 못하지 않아야 교체
BROKEN = -0.03         # 기본 전략이 이 이하 + 모든 후보 손실 → 관망
# 12-09: 40 이라 비교 기간이 60일까지 늘지 못하고 40일에서 멈췄다 (오래된 날을 지움) → 60일 + 여유
KEEP_DAYS = LOOKBACK + 2
# 여러 후보 중 1등이 기본보다 나은 게 '후보를 많이 겨뤄서 생긴 운'일 확률 (한센 SPA, 후보 수 보정).
# 이보다 크면 교체하지 않는다. 12-09 표: 국내 1등 8% (교체 유지), 미국 1등 27% (기본으로)
SPA_MAX = 0.20
LB_OPTIONS = (20, 30, 45, 60)   # 비교 기간 후보 (60 = 기본 LOOKBACK)
LB_TEST_DAYS = 15                # 비교 기간끼리 날짜 순 재연으로 겨루는 최근 거래일
LB_MARGIN = 0.005                # 기본(60일)보다 이만큼 나아야 기간을 바꿈
LB_FWD_EARLY = 10                # 바꾼 뒤 이 날 수부터 60일보다 LB_MARGIN 넘게 뒤지면 되돌림
LB_FWD_DROP = 20                 # 바꾼 뒤 이 날 수가 지나도 60일보다 못하면 되돌림
LB_BLOCK_DAYS = 20               # 되돌린 기간은 이만큼(거래일 근사: 평일) 다시 안 씀
LB_FWD_KEEP = 80                 # 사후 기록 보관 날 수


def _add_days(day: str, n: int) -> str:
    """평일 기준 n일 뒤 (휴장일은 무시한 근사)."""
    d = date.fromisoformat(day)
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d.isoformat()


def _next_key(day: str) -> str:
    return _add_days(day, 1)
UNIVERSE_WIDE = 250    # 리플레이용으로 받는 종목 수 (후보 성적은 상위 150 기준, u250_* 만 250 전부)
CHUNK_DAYS = 8         # 이만큼 계산할 때마다 저장 (업데이트·재시작 때 잃는 계산을 줄임)
MATRIX_VERSION = 9     # 9: 가상 체결 모델 2 (사고파는 왕복에 호가 한 틱. 예전엔 마지막 가격에 그대로 체결돼 실거래보다 건당 0.08%p 후했음)
#    + 토스 1분봉 시각을 '시작'으로 바로잡음 (core/bar_label.py) + RVOL 을 과거 같은 '초까지'와 비교, 8: 경제 일정 규칙을 리플레이에 반영 + 규칙 끈 후보, 3: 국내 하락장 인버스(보유) 반영, 4: 국내 거래량 기준 4배·미국 오전 후보 추가, 5: 국내 급등 허용(등락 20%) 후보, 6: 인버스 신중 후보, 7: 국내 지수 분봉 대용(예전 표는 지수 가격 0 을 급락으로 읽어 0건)
# v2: 1.1.17~1.1.20 은 리플레이 엔진이 '정지' 상태로 시작해 거래 0회로 기록됨 → 다시 계산

MARKET_V = {"US": 2}    # 시장별 추가 버전 (그 시장 표만 새로 계산). US 1: 12-09 인버스(SH) 기본으로 켬 · 2: 12-10 다시 끔


def mver(market: str):
    """표 계산 방식 버전 (시장별). 국내는 MATRIX_VERSION 그대로라 국내 표는 다시 계산하지 않는다."""
    n = MARKET_V.get(market, 0)
    return MATRIX_VERSION if not n else f"{MATRIX_VERSION}.{n}"


LABELS = {
    "mom_base": "모멘텀 돌파 (기본)",
    "ev_off": "기본 · 경제 일정 규칙 끔",
    "ev_open_skip": "기본 · 일정 발표 직후 30분 쉼",
    "ev_open_half": "기본 · 일정 발표 직후 60분 절반",
    "vol_half": "기본 · 변동성 큰 동안 절반",
    "vol_half_tight": "기본 · 변동성 큰 동안 절반 (민감)",
    "mom_classic": "모멘텀 돌파 (예전 기본값)",
    "mom_classic_exit": "모멘텀 돌파 (일반 청산)",
    "mom_staged": "모멘텀 돌파 + 단계별 청산",
    "pb_default": "눌림 재돌파",
    "pb_morning": "눌림 재돌파 (오전만)",
    "pb_am_w": "눌림 재돌파 오전 · 12시까지",
    "ext2_invw60": "거래량 2배 + 단계별 청산 · VWAP 2% · 인버스 비중 60%",
    "ext2_invw80": "거래량 2배 + 단계별 청산 · VWAP 2% · 인버스 비중 80%",
    "ext3": "거래량 2배 + 단계별 청산 · VWAP 이격 +3% 까지",
    "ext2_bull": "거래량 2배 + 단계별 청산 · VWAP 2% · 상승장 지수 ETF",
    "ext2_cool15": "거래량 2배 + 단계별 청산 · VWAP 2% · 인버스 판 뒤 15분 쉼",
    "ext2_invr75": "인버스 비중 60% · 인버스만 1회 손실 한도 0.75%",
    "ext2_kqinv": "인버스 비중 60% · 더 많이 내린 지수 인버스 (코스피/코스닥)",
    "ext2_kqinv_r75": "인버스 비중 60% · 코스피/코스닥 인버스 · 한도 0.75%",
    "gapcap2": "모멘텀 돌파 (기본) · 시초 갭 +2% 이하만",
    "gapcap2_b2s": "거래량 2배 · 단계별 청산 · 시초 갭 +2% 이하만",
    "gapcap2_pm": "거래량 2배 · 단계별 청산 · 오후만 · 시초 갭 +2% 이하만",
    "gapcap0_pm": "거래량 2배 · 단계별 청산 · 오후만 · 보합·하락 출발만",
    "gap3_orb": "급등주: 갭 3%+ 시초 5분 고가 돌파 (장 마감까지)",
    "gap3_orb_st": "급등주: 갭 3%+ 시초 5분 고가 돌파 · 단계별 청산",
    "gap3_lead": "급등주: 지금 1등 전략을 갭 3%+ 종목에서만",
    "gap3_lead_wide": "급등주: 지금 1등 전략을 갭 3%+ 종목에서만 · 감시 등락률 상한 20%",
    "flow_wide": "수급 몰림: 등락 20%까지 · 급등 차단 완화",
    "flow_prev10": "수급 몰림: 등락 20%까지 · 전일 +10% 강세 종목만",
    "flow_gap3_prev5": "수급 몰림: 등락 20%까지 · 시초 갭 3%+ · 전일 +5%+",
    "flow_inst5": "수급 몰림: 등락 20%까지 · 기관 5일 순매수 종목만",
    "lead_inst5": "지금 1등 · 기관 5일 순매수 종목만",
    "flow_amt20": "수급 몰림: 등락 20%까지 · 최근 5분 거래대금 20억+",
    "flow_amt50": "수급 몰림: 등락 20%까지 · 최근 5분 거래대금 50억+",
    "flow_amt20_r5": "수급 몰림: 5분 거래대금 20억+ · 거래대금 상위 5",
    "prev10_lead": "급등주: 지금 1등 전략을 전일 +10% 종목에서만",
    "prev10_pb": "급등주: 전일 +10% 종목 다음 날 눌림 재돌파",
    "ext2_strict": "거래량 2배 + 단계별 청산 · VWAP 2% · 인버스는 -1% 넘게 내린 날만",
    "pb_am2": "눌림 재돌파 오전 + 마감 1시간",
    "pb_am_rvol2": "눌림 재돌파 오전 · 거래량 2배부터",
    "pb_am_amt10": "눌림 재돌파 오전 · 거래대금 1천만 달러부터",
    "pb_am_wide": "눌림 재돌파 오전 · 등락률 20%까지",
    "pb_am_tp2r": "눌림 재돌파 오전 · 1차 목표 2R",
    "pb_am_runner": "눌림 재돌파 오전 · 30%만 익절",
    "pb_am_pos1": "눌림 재돌파 오전 · 한 종목에",
    "pb_am_psq": "눌림 재돌파 오전 · 나스닥 인버스(PSQ)",
    "pb_am_inv_strict": "눌림 재돌파 오전 · 인버스는 -1% 넘게 내린 날만",
    "pb_am_inv_wait30": "눌림 재돌파 오전 · 인버스는 잠금 30분 뒤",
    "pb_am_inv_cool15": "눌림 재돌파 오전 · 인버스 손절 뒤 15분 쉼",
    "pb_am_inv_sh": "눌림 재돌파 오전 · 인버스(SH)",
    "pb_am_ev_skip": "눌림 재돌파 오전 · 일정 발표 직후 30분만 쉼",
    "mom_morning": "모멘텀 돌파 (오전만)",
    "rvol2": "모멘텀 돌파 (거래량 2배부터)",
    "inv_cool15": "모멘텀 돌파 (인버스 판 뒤 15분 쉼)",
    "rvol2_pb": "눌림 재돌파 (거래량 2배부터)",
    "lock3": "기본 · 시장 필터 3분 유지",
    "b2s_trail_wide": "거래량 2배 + 단계별 청산 · 트레일 넓게",
    "b2s_tp2r": "거래량 2배 + 단계별 청산 · 1차 목표 2R",
    "b2s_runner": "거래량 2배 + 단계별 청산 · 1차 30%만 팔고 길게",
    "u250_base": "기본 · 리플레이 종목 250개 (검증용: 150개와 차이)",
    "u250_b2s": "거래량 2배 + 단계별 청산 · 리플레이 종목 250개 (검증용)",
    "b2s_am_w": "거래량 2배 + 단계별 청산 · 오전만",
    "b2s_pos3": "거래량 2배 + 단계별 청산 · 3종목까지",
    "b2s_both": "거래량 2배 + 단계별 청산 · 돌파 + VWAP 회복",
    "b2s_reclaim": "거래량 2배 + 단계별 청산 · VWAP 회복만",
    "b2s_lb10": "거래량 2배 + 단계별 청산 · 10봉 고점 돌파",
    "b2s_lb3": "거래량 2배 + 단계별 청산 · 3봉 고점 돌파",
    "b2s_ext2": "거래량 2배 + 단계별 청산 · VWAP 이격 +2% 까지",
    "b2s_pm_w": "거래량 2배 + 단계별 청산 · 오후만",
    "inv_vwap": "기본 · 인버스는 VWAP 근처로 눌릴 때만",
    "rvol2_staged_inv_vwap": "거래량 2배 + 단계별 청산 · 인버스는 눌릴 때만",
    "inv_off": "기본 · 하락장 인버스 안 씀",
    "rvol2_staged_inv_off": "거래량 2배 + 단계별 청산 · 인버스 안 씀",
    "inv_tc60": "기본 · 인버스 1시간 본전이면 정리",
    "inv_w20": "기본 · 인버스 비중 20%",
    "inv_w60": "기본 · 인버스 비중 60%",
    "pos1": "기본 · 한 번에 1종목",
    "pos3": "기본 · 3종목까지 (종목당 30%)",
    "plock2": "기본 · 하루 +2% 벌면 매수 멈춤",
    "loss15": "기본 · 하루 손실 한도 -1.5%",
    "rvol2_staged_lock3": "거래량 2배 + 단계별 청산 · 시장 필터 3분 유지",
    "mom_wide": "모멘텀 돌파 (급등주 등락 20%까지)",
    "inv_strict": "모멘텀 돌파 (인버스는 지수 -1% 이상일 때만)",
    "mom_bull": "모멘텀 돌파 + 상승장 지수 ETF 보유",
    "scalp_tight": "스캘핑 (+0.6% 익절 / -0.4% 손절)",
    "scalp_wide": "스캘핑 (+1.0% 익절 / -0.5% 손절)",
}
from config.penny import PENNY_LABELS as _PL  # noqa: E402
LABELS.update(_PL)
# 후보에서 빠졌지만 PC 의 active_params 에 남아 있을 수 있는 이름 (12-10: 미국 기본이 인버스 끔이 되며 pb_am_inv_off 삭제
# → 재시작 로그·후보 페이퍼 설명에 'pb_am_inv_off' 가 그대로 보였다). 후보 목록에는 넣지 않고 이름만 풀어 준다.
RETIRED_LABELS = {
    "pb_am_inv_off": "눌림 재돌파 오전 · 인버스 안 씀",
}


PAPER_CALIB_MIN = 20      # 체결가 비교(매수·매도 각각)가 이만큼(같은 거래 10쌍) 쌓이면 페이퍼 비교로 체결 보정
PAPER_CALIB_DAYS = 20


def _read_calib(path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_calib(path, body: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")


def _final_pen(cal: dict) -> int:
    """최종 체결 보정(틱): 같은 신호끼리 비교한 페이퍼 쪽이 충분하면 그것을, 아니면 리플레이 비교 값."""
    if int(cal.get("paper_n") or 0) >= PAPER_CALIB_MIN and cal.get("paper_pen") is not None:
        return int(cal["paper_pen"])
    return int(cal.get("replay_pen", cal.get("penalty_ticks", 0)) or 0)


def calibrate_from_paper(market: str, db, day: str) -> dict | None:
    """그날 실거래 vs 페이퍼(같은 신호)의 체결가 차이를 틱으로 바꿔 체결 보정에 반영한다.
    페이퍼 체결에는 이미 그때 보정값이 들어가 있으므로 필요한 보정 = 쓰던 보정 + 실거래가 더 불리했던 틱.
    하루에 1틱 넘게 바꾸지 않는다 (한 번 튄 날에 휘둘리지 않게). 결과는 페이퍼·리플레이 체결 계산에 쓰인다."""
    from core.market import sec_of
    from core.ticks import tick_size
    from execution.insights import MATCH_S, _t
    path = DATA_DIR / f"exec_calib_{market.lower()}.json"
    cal = _read_calib(path)
    from broker.paper_broker import FILL_MODEL
    if cal.get("fill_model") != FILL_MODEL:          # 예전 체결 방식으로 잰 차이는 새 방식의 보정에 쓰지 않는다
        cal["fill_model"], cal["paper_history"], cal["paper_n"] = FILL_MODEL, [], 0
        cal.pop("paper_pen", None)
    used = int(cal.get("penalty_ticks", 0) or 0)
    replay = int(cal.get("replay_pen", cal.get("penalty_ticks", 0)) or 0)   # 예전 파일: 그때 값은 리플레이 비교로 정한 것
    rows = db._query("""SELECT mode, symbol, entry_time, entry_price, exit_price FROM trades
                        WHERE day=? AND mode IN ('live','paper')""", (day,))
    live = [r for r in rows if r["mode"] == "live"]
    paper = [r for r in rows if r["mode"] == "paper"]
    gaps, taken = [], set()
    for a in live:
        ta = _t(a["entry_time"])
        best = None
        for i, b in enumerate(paper):
            tb = _t(b["entry_time"])
            if i in taken or b["symbol"] != a["symbol"] or ta is None or tb is None or abs(ta - tb) > MATCH_S:
                continue
            if best is None or abs(ta - tb) < abs(ta - _t(paper[best]["entry_time"])):
                best = i
        if best is None:
            continue
        taken.add(best)
        b, sec = paper[best], sec_of(a["symbol"])
        if b["entry_price"] and a["entry_price"]:
            gaps.append((float(a["entry_price"]) - float(b["entry_price"])) / tick_size(float(b["entry_price"]), sec))
        if b["exit_price"] and a["exit_price"]:
            gaps.append((float(b["exit_price"]) - float(a["exit_price"])) / tick_size(float(a["exit_price"]), sec))
    hist = [h for h in cal.get("paper_history", []) if h.get("day") != day]
    if gaps:
        hist.append({"day": day, "pen_used": used, "n": len(gaps), "gap": round(sum(gaps) / len(gaps), 3)})
    hist = sorted(hist, key=lambda h: h["day"])[-60:]
    recent = hist[-PAPER_CALIB_DAYS:]
    n = sum(h["n"] for h in recent)
    cal["paper_history"] = hist
    cal["paper_n"] = n
    if n:
        need = sum((h["pen_used"] + h["gap"]) * h["n"] for h in recent) / n
        target = max(0, min(5, round(need)))
        prev = cal.get("paper_pen")
        prev = used if prev is None else int(prev)
        cal["paper_pen"] = max(prev - 1, min(prev + 1, target))
    cal["replay_pen"] = replay
    cal["market"] = market
    cal["penalty_ticks"] = _final_pen(cal)
    _write_calib(path, cal)
    return {"day": day, "pairs_today": len(gaps) // 2 if gaps else 0, "n": n, "paper_pen": cal.get("paper_pen"),
            "penalty_ticks": cal["penalty_ticks"], "changed": cal["penalty_ticks"] != used}


CHALLENGER_SKIP = {"ev_off", "ev_open_skip", "ev_open_half"}   # 규칙 검증용 후보는 리플레이로만 비교 (후보 페이퍼 자리는 다른 전략에)
REPLAY_ONLY = {"scanner.replay_top", "risk.fill_penalty_ticks"}   # 리플레이에만 쓰는 값 (실전 매매는 같음)


def live_params(ov: dict) -> dict:
    """실전에서 실제로 달라지는 설정만 (리플레이 전용 값 뺌)."""
    return {k: v for k, v in (ov or {}).items() if k not in REPLAY_ONLY}


def challenger(market: str) -> dict | None:
    """후보 전략 페이퍼에 쓸 전략: 자동 판단 성적표에서 지금 쓰는 전략을 뺀 것 중, 만든 뒤 '처음 보는 날짜'에서도
    지금 전략 이상인 후보의 1등 (12-29: 예전에는 과거 합계 1등이라 이미 본 날짜에 맞춘 후보를 돌렸다. backtest/born.py).
    리플레이(과거 시세 재생)로만 보던 후보를 실시간 시세로 지금 전략과 나란히 돌려 본다. 표가 없으면 None."""
    from backtest.walkforward import candidates
    try:
        body = json.loads((DATA_DIR / f"wf_matrix_{market.lower()}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    mat = body.get("matrix") or {}
    try:
        act = json.loads((DATA_DIR / f"active_params_{market.lower()}.json").read_text(encoding="utf-8")).get("pick") or DEFAULT
    except (OSError, ValueError):
        act = DEFAULT
    cands = candidates(market)
    days = sorted({d for row in mat.values() for d in row})[-LOOKBACK:]
    cache = DATA_DIR / f"challenger_{market.lower()}.json"

    def cached():
        try:
            c = json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        nm = c.get("name")
        if (nm not in cands or nm == act or live_params(cands[nm]) == live_params(cands.get(act, {}))
                or "scanner.replay_top" in cands[nm]):
            return None
        return c
    if len(days) < 5:                                                  # 막 다시 계산하기 시작함: 지난번에 고른 후보를 이어서
        return cached()
    full = lambda row: all(d in row for d in days)                     # noqa: E731
    # 다시 계산하는 중(표가 일부만 찬 상태)에는 반쪽 성적으로 고르지 않고 지난번 결과를 쓴다
    # (12-09: 다시 계산 도중 지금 전략 줄이 비어 '지금 전략 +0.00%' 와 비교하던 문제)
    if not full(mat.get(act, {})):
        return cached()
    # 12-09: 다시 계산하는 동안 후보가 하나 끝날 때마다 1등이 바뀌어 후보 페이퍼를 저녁 내내 껐다 켰다 → 다 끝난 뒤에만 고른다
    # 12-10: 표에 아직 안 들어온 후보를 빼고 봐서 계산 도중(06:31·07:02)에 또 바뀌었다 → 계산 중인 표면 어제 고른 것
    if body.get("computing") or any(not full(mat.get(c, {})) for c in cands if c not in CHALLENGER_SKIP and c in mat):
        return cached()
    act_live = live_params(cands.get(act, {}))
    rows: dict[str, dict] = {}
    for name, row in mat.items():
        if name == act or name not in cands or name in CHALLENGER_SKIP or not full(row):
            continue
        if live_params(cands[name]) == act_live:       # 실전에선 지금 전략과 똑같음 (예: 리플레이 종목 250개 검증용)
            continue
        if "scanner.replay_top" in cands[name]:        # 12-09 저녁: 검증용(u250_*)은 실전에선 다른 후보와 같은 전략 → 후보 페이퍼 자리에 안 씀
            continue
        rows[name] = row
    from backtest.born import born_dates, choose
    best, fresh = choose(rows, mat.get(act, {}), days, born_dates(market, rows, days[-1]), (cached() or {}).get("name"))
    if best is None:
        return cached()
    score = sum(mat[best].get(d, 0.0) for d in days)
    base = sum(mat.get(act, {}).get(d, 0.0) for d in days)
    out = {"name": best, "label": label(best), "params": cands[best], "score": score, "days": len(days),
           "active": act, "active_label": label(act), "active_score": base, "fresh": fresh}
    # 지금 전략과 이 후보 둘 다 같은 날들로 다 계산된 결과는 기억해 둔다 (다시 계산하는 동안에도 후보 페이퍼가 이어지게).
    # 예전엔 모든 후보가 다 끝났을 때만 기억해서, 후보가 많은 미국은 새로 계산하는 동안 후보가 아예 없었다
    try:
        cache.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return out


def label(name: str | None) -> str:
    if not name:
        return "관망"
    if name in LABELS:
        return LABELS[name]
    if name in RETIRED_LABELS:
        return RETIRED_LABELS[name]
    if name.startswith("miss_"):
        from backtest import missed_candidates
        return missed_candidates.labels().get(name, name)
    if name.startswith("ai_"):
        from backtest import ai_candidates
        for m in ("KR", "US"):
            lb = ai_candidates.labels(m).get(name)
            if lb:
                return lb
    if name.startswith("ex_"):
        from backtest import explore
        for m in ("KR", "US"):
            lb = explore.labels(m).get(name)
            if lb:
                return lb
    return name


def spa_pvalue(mat: dict, keys: list[str], base_key: str = DEFAULT, B: int = 1000, block: int = 3,
               seed: int = 7, pick: str | None = None) -> float:
    """한센(2005) SPA 일관 p값: '후보 여럿 중 1등이 기본보다 낫다'가 후보를 많이 겨뤄서 생긴 운일 확률.
    날짜를 3일 덩어리로 다시 뽑아(정지 부트스트랩) 후보마다 기본 대비 평균을 표준화하고, 1등의 값이 '아무 후보도
    기본보다 낫지 않은 세상'에서 얼마나 흔한지 센다. 많이 진 후보는 보정에서 빼 후보를 늘려도 과하게 엄해지지 않는다.
    pick 을 주면 '그 후보' 의 값으로 잰다 (12-12: 고를 수 없는 다른 후보(새 날짜 확인 전 조합 탐색 등)의 높은 값 덕에
    실제로 고른 후보가 통과하던 문제 — 06:17 '우연 확률 22% → 기본 유지' 가 07:44 탐색 후보 추가 뒤 '7% → 교체' 로 뒤집힘)."""
    base = mat.get(base_key, {})
    n = len(keys)
    if n < 5 or any(d not in base for d in keys):
        return 1.0
    ks = [k for k, row in mat.items() if k != base_key and all(d in row for d in keys)]
    if not ks:
        return 1.0
    diffs = [[mat[k][d] - base[d] for d in keys] for k in ks]
    means = [sum(v) / n for v in diffs]
    rng = random.Random(seed)
    q = 1.0 / max(1, block)
    boots = []
    for _ in range(B):
        cnt = [0] * n
        i = rng.randrange(n)
        for _j in range(n):
            cnt[i] += 1
            i = rng.randrange(n) if rng.random() < q else (i + 1) % n
        boots.append(cnt)
    sq = math.sqrt(n)
    lim = math.sqrt(2 * math.log(max(math.log(n), 1.0001)))
    stats, center = [], []
    for v, mu in zip(diffs, means):
        bm = [sum(c * x for c, x in zip(cnt, v) if c) / n for cnt in boots]
        avg = sum(bm) / B
        om = max(1e-12, math.sqrt(sum((m - avg) ** 2 for m in bm) / B * n))
        stats.append((bm, om))
        center.append(mu if mu >= -om / sq * lim else 0.0)
    if pick is not None and pick in ks:
        i = ks.index(pick)
        t_obs = max(0.0, sq * means[i] / stats[i][1])
    else:
        t_obs = max(0.0, max(sq * mu / om for mu, (_bm, om) in zip(means, stats)))
    if t_obs <= 0:
        return 1.0
    hit = 0
    for b in range(B):
        tb = max(0.0, max(sq * (bm[b] - c) / om for (bm, om), c in zip(stats, center)))
        if tb >= t_obs:
            hit += 1
    return hit / B


_PENDING: set[str] = set()    # 자동 판단(본 계산)이 계산 잠금을 기다리는 시장 → 조합 탐색은 바로 양보한다
_HOLDER: dict = {"key": "", "what": "", "since": 0.0}    # 지금 계산 잠금을 쥔 일 (화면 '계산 순서' 표시용)
_PENDING_L: set[str] = set()  # 동전주 자동 판단 (따로 줄 섬, 조합 탐색은 양보하지 않음)
_HOLDER_L: dict = {"key": "", "what": "", "since": 0.0}
_KEY_KO = {"kr": "국내", "us": "미국", "kr_penny": "국내 동전주", "us_penny": "미국 동전주"}


def queue_view() -> dict:
    """PC 계산 순서: 지금 하는 일과 기다리는 자동 판단 (한 번에 하나씩 돈다)."""
    now = [f"{_KEY_KO.get(h['key'], h['key'])} {h['what']}" for h in (_HOLDER, _HOLDER_L) if h["key"]]
    return {"now": " · ".join(now),
            "wait": [f"{_KEY_KO.get(k, k)} 자동 판단" for k in sorted(_PENDING) + sorted(_PENDING_L)]}


def eta_text(sec: float | None) -> str:
    if not sec or sec <= 0:
        return ""
    m = int(sec // 60)
    if m < 1:
        return "1분 안"
    return f"약 {m // 60}시간 {m % 60:02d}분" if m >= 60 else f"약 {m}분"


_PROOF: dict[str, tuple[float, dict | None]] = {}


def proof(market: str) -> dict | None:
    """대시보드 '전략별 성적'에 보일 기본 전략의 리플레이 성적 (표 파일이 바뀔 때만 다시 읽는다).
    12-30: 화면에 예전 숫자(+8.1%)가 글자로 박혀 있어, 체결을 실거래에 맞춰 손실로 바뀐 뒤에도 그대로 보였다."""
    p = DATA_DIR / f"wf_matrix_{market.lower()}.json"
    try:
        mt = p.stat().st_mtime
        hit = _PROOF.get(str(p))
        if hit and hit[0] == mt:
            return hit[1]
        b = json.loads(p.read_text(encoding="utf-8"))
        row = (b.get("matrix") or {}).get(DEFAULT) or {}
        out = None
        if b.get("v") == mver(market) and len(row) >= 5:
            eq = peak = mdd = 0.0
            for d in sorted(row):
                eq += row[d]
                peak = max(peak, eq)
                mdd = max(mdd, peak - eq)
            full = [r for r in b["matrix"].values() if all(d in r for d in row)]
            out = {"days": len(row), "ret": eq, "mdd": mdd, "n": len(full), "plus": sum(1 for r in full if sum(r[d] for d in row) > 0),
                   "computing": bool(b.get("computing"))}
        _PROOF[str(p)] = (mt, out)
        return out
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def _weekdays(since: str) -> int:
    """since 부터 오늘까지 평일 수 (거래일 수의 위쪽 어림)."""
    d, n = date.fromisoformat(since), 0
    while d <= date.today():
        n += d.weekday() < 5
        d += timedelta(days=1)
    return n


class AutoTuner:
    def __init__(self, settings, client=None, dataset_builder=None):
        self.s = settings
        self.market = settings.market
        self.lane = getattr(settings, "lane", "")
        self.key = settings.fkey if hasattr(settings, "fkey") else self.market.lower()
        self.cli = client
        self.path = DATA_DIR / f"wf_matrix_{self.key}.json"
        self.status = ""
        self.running = False
        self.progress: dict = {}             # 계산 중: 남은 날짜·남은 시간 (화면 표시)
        self.last_result: dict | None = None
        self._build = dataset_builder        # 테스트에서 가짜 데이터셋 주입
        self.busy = None                     # 다른 시장이 장중이면 True 를 주는 함수 (계산을 잠시 멈춤)

    # ------------------------------------------------------------------ 성적표
    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def load(self) -> dict[str, dict[str, float]]:
        return self._read().get("matrix", {})

    def save(self, mat: dict, detail: dict | None = None, penalty: int | None = None, computing: bool = False,
             keep_from: str | None = None) -> None:
        """keep_from: 계산 방식이 바뀌어 처음부터 다시 계산할 때, 예전 표가 시작한 날 (그날부터 채운다). None = 적힌 것을 그대로."""
        body = self._read()
        keep_from = body.get("from", "") if keep_from is None else keep_from
        detail = detail if detail is not None else body.get("detail", {})
        keys = sorted({d for row in mat.values() for d in row})[-KEEP_DAYS:]
        keep = set(keys)
        mat = {k: {d: v for d, v in row.items() if d in keep} for k, row in mat.items()}
        detail = {k: {d: v for d, v in row.items() if d in keep} for k, row in detail.items()}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # settled: 장이 끝난 날만 계산하는 버전이 쓴 표 (예전 표는 마지막 날을 한 번 다시 계산)
        out = {"market": self.market, "v": mver(self.market), "penalty": penalty if penalty is not None else body.get("penalty", 0),
               "settled": True, "computing": computing, "from": keep_from, "matrix": mat, "detail": detail}
        tmp = self.path.with_suffix(".tmp")                 # 쓰는 도중 꺼져도 며칠 치 계산이 든 표가 깨지지 않게
        tmp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def session_done(self) -> bool:
        """오늘(시장 현지) 장이 끝났나: 마감 10분 뒤부터. 끝나기 전에는 오늘을 계산하지 않는다.
        12-09: 08:47 에 이어서 계산하던 것이 장중 09:06 에 '오늘'을 0건으로 계산해 그대로 굳었다
        (이미 계산한 날은 다시 안 돌리므로 오늘 실제 결과가 영영 안 들어감)."""
        tz = self.s.profile.tz
        now = datetime.now(tz)
        try:
            close = self.s.t("market_close")
        except Exception:  # noqa: BLE001
            return True
        # 장 마감 시각부터 (마감 직후 자동 판단이 바로 오늘을 넣게. 10분 여유를 두니 15:30 계산이 늘 오늘을 빼먹었다)
        return now >= datetime.combine(now.date(), close, tzinfo=tz)

    async def collect_today(self) -> int:
        """동전주: 장이 끝난 날 그날(과 전날) 분봉을 받아 캐시에 쌓는다. 토스가 동전주 지난 분봉을 며칠치만 줘서,
        자동 판단이 그날 못 돌면 그 날짜는 영영 리플레이할 수 없었다 (12-09 국내 동전주 성적이 4일에 멈춘 이유).
        계산 잠금은 쓰지 않는다 (네트워크만, 메모리 작음). 받은 종목 수를 돌려준다."""
        if not self.lane:
            return 0
        # 12-09: 장 마감 뒤(AFTER)에만 받아 미국은 06:00~08:30 KST 뿐이었고 재시작에 끊겼다 → 장외면 언제든 최근 2거래일
        ds = await self._dataset(2, include_today=self.session_done())
        n = ds.n_symbols() if hasattr(ds, "n_symbols") else len(ds.bars)
        release_dataset(ds)
        del ds
        return n

    def needs_today(self) -> bool:
        """장이 끝난 평일인데 성적표에 오늘 칸이 없나 (마감 전에 돈 계산이 오늘을 뺐을 때 한 번 더 채우려고)."""
        if not self.session_done():
            return False
        today = datetime.now(self.s.profile.tz).date()
        if today.weekday() >= 5:
            return False
        mat = self.load()
        return bool(mat) and not any(today.isoformat() in row for row in mat.values())

    # ------------------------------------------------------------------ 체결 보정
    @property
    def calib_path(self):
        return DATA_DIR / f"exec_calib_{self.key}.json"

    def penalty_ticks(self) -> int:
        try:
            return int(json.loads(self.calib_path.read_text(encoding="utf-8")).get("penalty_ticks", 0))
        except (OSError, ValueError):
            return 0

    def compare_today(self, day: str, pick: str | None, actual_pct: float, actual_trades: int,
                      live_slip: dict, live: bool) -> dict | None:
        """오늘 실제(페이퍼/실거래) 결과 vs 같은 날 리플레이. 실거래면 체결 차이로 리플레이 보정값을 갱신."""
        from broker.paper_broker import FILL_MODEL
        name = pick or DEFAULT
        body = self._read()
        ret = body.get("matrix", {}).get(name, {}).get(day)
        if ret is None:
            return None
        det = body.get("detail", {}).get(name, {}).get(day) or {}
        rep = {"day": day, "pick": name, "label": label(name), "actual_pct": round(actual_pct, 5),
               "replay_pct": round(ret, 5), "gap": round(actual_pct - ret, 5), "actual_trades": actual_trades,
               "replay_trades": det.get("trades"), "live_slip": live_slip, "replay_slip": det.get("slip"),
               "mode": "live" if live else "paper", "pen_used": int(body.get("penalty", 0)), "fm": FILL_MODEL}
        try:
            hist = json.loads(self.calib_path.read_text(encoding="utf-8")).get("history", [])
        except (OSError, ValueError):
            hist = []
        hist = [h for h in hist if h.get("day") != day] + [rep]
        hist = hist[-60:]
        pen = self.penalty_ticks()
        need = []      # 리플레이가 실제만큼 불리하려면 필요한 틱 = 그때 쓰던 보정 + (실제 - 리플레이)
        for h in hist:
            if h.get("mode") != "live" or h.get("fm") != FILL_MODEL:      # 예전 체결 방식의 리플레이와 잰 차이는 뺀다
                continue
            ls, rs = h.get("live_slip") or {}, h.get("replay_slip") or {}
            for k in ("entry", "exit"):
                a, b = (ls.get(k) or {}).get("ticks"), (rs.get(k) or {}).get("ticks")
                if a is not None and b is not None:
                    need.append(h.get("pen_used", 0) + a - b)
        if len(need) >= 10:                      # 실거래 체결 비교가 10건 이상 쌓이면 보정
            pen = max(0, min(5, round(sum(need) / len(need))))
        cal = _read_calib(self.calib_path)
        cal.update({"market": self.market, "replay_pen": pen, "history": hist})
        if self.lane and not live:
            # 가상 매매 탭(동전주): 가상 결과가 리플레이보다 꾸준히 나쁘면 리플레이가 낙관적 → 체결 보정 +1틱
            from backtest.doctor import lane_bump
            nb = lane_bump(hist, cal)
            if nb is not None:
                cal["replay_pen"] = nb
                cal["lane_bump_day"] = day
                rep["lane_bump"] = nb
        cal["penalty_ticks"] = _final_pen(cal)
        _write_calib(self.calib_path, cal)
        rep["penalty_ticks"] = cal["penalty_ticks"]
        from backtest.doctor import diagnose, live_guard
        rep["doctor"] = diagnose(hist, int(cal["penalty_ticks"]))
        if not self.lane:                          # 실거래 안전장치 (메인 단타만)
            g = live_guard(hist, int((cal.get("guard") or {}).get("level", 0)))
            rep["guard_prev"] = int((cal.get("guard") or {}).get("level", 0))
            cal["guard"] = g
            _write_calib(self.calib_path, cal)
            rep["guard"] = g
        return rep

    # ------------------------------------------------------------------ 실행
    async def _dataset(self, n_days: int, include_today: bool = True):
        if self._build is not None:
            return await self._build(n_days)
        from backtest.toss_dataset import build_from_toss
        if self.lane:     # 동전주: 그날 전일 종가가 가격대 안이고 거래대금이 기준 이상인 종목 중 상위
            sc = self.s.scanner
            return await build_from_toss(self.s, self.market, n_days, top_n=80, progress=lambda *_: None, cli=self.cli,
                                         include_today=include_today, band=(sc.min_price, sc.max_price or 1e18),
                                         min_amount=sc.min_trading_amount * 0.5)
        # 12-09: 하루 전체 거래대금 상위 150개만 받으면 장 초반 급등 후 꺼진 종목이 빠져 돌파 전략이 좋게 나올 수 있다 →
        # 250개를 받아 두고, 기존 후보는 상위 150(replay_top)만 써서 예전 성적과 그대로 비교, u250_* 후보로 차이를 잰다
        return await build_from_toss(self.s, self.market, n_days, top_n=UNIVERSE_WIDE, progress=lambda *_: None,
                                     cli=self.cli, include_today=include_today)

    async def run(self) -> dict:
        self.running = True
        lock = lane_lock() if self.lane else heavy_lock()   # 12-09: 동전주는 작아서 본 계산과 따로 (본 계산 뒤에서 굶었음)
        pend = _PENDING_L if self.lane else _PENDING
        got = False
        try:
            from backtest.market_replay import cleanup_temp
            await asyncio.to_thread(cleanup_temp)       # 예전 버전이 남긴 리플레이 임시 폴더
        except Exception:  # noqa: BLE001
            pass
        try:
            body = self._read()
            pen = self.penalty_ticks()
            mat, detail = body.get("matrix", {}), body.get("detail", {})
            keep_from = body.get("from") or ""
            if body and (body.get("penalty", 0) != pen or body.get("v") != mver(self.market)):
                # 체결 보정값이 바뀌었거나 예전 계산 방식이면 새로 계산. 12-29: 예전에는 최근 30일부터 다시 쌓아 비교 기간이
                # 57일 → 32일로 줄었다 → 예전 표가 시작한 날부터 채운다 (꺼졌다 켜져도 이어지게 표에 적어 둔다)
                old = sorted({d for row in mat.values() for d in row})[-LOOKBACK:]
                keep_from = min([d for d in (old[:1] + [keep_from]) if d], default="")
                mat, detail = {}, {}
                self.save(mat, detail, pen, computing=True, keep_from=keep_from)
            done = self.session_done()
            drop = set() if done else {datetime.now(self.s.profile.tz).date().isoformat()}
            if mat and not body.get("settled"):
                # 예전 버전이 장 마감 전에 계산했을 수 있는 마지막 날을 한 번 다시 계산 (12-09 국내 09:06 의 0건)
                last = max((d for row in mat.values() for d in row), default=None)
                if last:
                    drop.add(last)
            hit = False
            for row in list(mat.values()) + list(detail.values()):
                for d in drop:
                    hit = row.pop(d, None) is not None or hit
            if hit:
                self.save(mat, detail, pen)        # 지운 칸은 바로 저장 (계산할 게 없어도 장중 칸이 남지 않게)
            cands = candidates(self.market, self.lane)
            cands = self._ordered(cands)
            if not self.lane:
                try:                    # 조합 탐색에서 올린 조합: 탐색 때 계산한 줄을 옮겨 다시 돌리지 않는다
                    from backtest import explore
                    for k, (row, tr) in explore.rows(self.market, pen, mver(self.market)).items():
                        if k in cands and k not in mat and row:
                            mat[k] = dict(row)
                            detail[k] = {d: {"trades": tr.get(d, 0), "slip": None} for d in row}
                except Exception:  # noqa: BLE001 — 탐색 기록 문제로 자동 판단이 멈추면 안 됨
                    log.warning("조합 탐색 줄 옮기기 실패", exc_info=True)
            have = sorted({d for row in mat.values() for d in row})
            window = have[-min(LOOKBACK, max(len(have), MIN_DAYS)):]
            # 새로 넣은 후보가 지난 날짜 기록이 없으면 그 기간을 다시 받아 같은 날들로 비교한다
            missing = any(any(d not in mat.get(c, {}) for d in window) for c in cands)
            # 12-10: 조합 탐색은 PC 메모리 85% 넘으면 묶음을 따로 못 만들어 한 번도 돌지 못했다 (국내·미국 0개)
            # → 오늘 탐색 몫이 남았으면 본 계산이 전체 기간 묶음을 받고, 끝난 뒤 그 묶음으로 탐색까지 이어서 한다
            want_x = self._explore_wanted(len(have), done)
            n = FIRST_DAYS + 2 if len(have) < MIN_DAYS else (len(window) + 2 if missing or want_x else 3)
            if len(have) >= LOOKBACK:
                keep_from = ""                                  # 60거래일이 다 찼다: 예전처럼 앞으로만 늘린다
            if keep_from and (missing or len(have) < MIN_DAYS):
                n = max(n, min(LOOKBACK, _weekdays(keep_from)) + 2)
            while self.busy is not None and self.busy():       # 시세 받기도 토스 API 를 많이 써서 장중엔 기다린다
                self.status = "다른 시장이 장중이라 전략 계산을 잠시 멈췄습니다 (장이 끝나면 이어서)"
                await asyncio.sleep(30)
            if lock.locked():                     # 12-09: 미국·국내·동전주 계산 3개가 한꺼번에 돌아 PC 가 1분 멈춤 → 하나씩
                self.status = "다른 전략 계산이 끝나면 이어서 합니다 (PC 부담을 줄이려고 하나씩)"
            pend.add(self.key)
            try:
                await lock.acquire()
            finally:
                pend.discard(self.key)
            got = True
            holder = _HOLDER_L if self.lane else _HOLDER
            holder.update(key=self.key, what="자동 판단", since=time.time())
            self.status = f"최근 {n}거래일 시세 받는 중"
            ds = await self._dataset(n, include_today=done)
            self._ds_open = ds                    # 끝나면(오류로 나가도) 캐시 연결·분봉 조각을 내려놓는다
            days: list[date] = ds.days()
            if len(have) >= MIN_DAYS and window:
                # 12-09: 시세 묶음은 여유로 2일 더 받는데, 그 오래된 날까지 계산하면 비교 기간이 재시작마다 뒤로 2일씩 늘어
                # 다 끝난 후보도 다시 '미완료'가 됐다 (오늘 업데이트 5번에 38일 → 43일). 기간은 앞으로만(새 날짜) 늘린다
                days = [d for d in days if d.isoformat() >= min(window[0], keep_from or window[0])]
            elif keep_from:
                days = [d for d in days if d.isoformat() >= keep_from]
            plan = {nm: [d for d in days if d.isoformat() not in mat.get(nm, {})] for nm in cands}
            left = sum(len(v) for v in plan.values())        # 남은 리플레이 날짜 수 (남은 시간 계산용)
            self.progress = {"done": 0, "total": sum(1 for v in plan.values() if v), "left_days": left, "eta_s": None,
                             "t0": time.time(), "days_done": 0}
            for i, (name, ov) in enumerate(cands.items()):
                row = mat.setdefault(name, {})
                todo = [d for d in days if d.isoformat() not in row]
                if not todo:
                    continue
                self.status = f"전략 비교 중 {i + 1}/{len(cands)} · {label(name)}"
                ov2 = {**ov, "risk.fill_penalty_ticks": pen} if pen else ov
                while self.busy is not None and self.busy():
                    self.status = "다른 시장이 장중이라 전략 계산을 잠시 멈췄습니다 (장이 끝나면 이어서)"
                    await asyncio.sleep(30)
                run_note = self.status = f"전략 비교 중 {i + 1}/{len(cands)} · {label(name)}"

                def _wait_note(on: bool, run_note=run_note):
                    self.status = "다른 시장이 장중이라 전략 계산을 잠시 멈췄습니다 (장이 끝나면 이어서)" if on else run_note
                kw = {"busy": self.busy, "on_wait": _wait_note} if self.busy is not None else {}
                if self.lane:
                    kw["lane"] = self.lane
                drow = detail.setdefault(name, {})
                for c0 in range(0, len(todo), CHUNK_DAYS):     # 나눠 계산·저장: 업데이트로 꺼져도 최대 몇 분만 다시
                    t_c = time.time()
                    part = todo[c0:c0 + CHUNK_DAYS]
                    per_day = await asyncio.to_thread(_replay_blocking, self.market, ov2, ds, part, **kw)
                    pg = self.progress
                    pg["days_done"] += len(part)
                    pg["left_days"] = max(0, pg["left_days"] - len(part))
                    pg["spd"] = (time.time() - pg["t0"]) / max(1, pg["days_done"])     # 날짜 하루 계산에 걸린 평균 초
                    pg["eta_s"] = pg["spd"] * pg["left_days"]
                    pg["done"] = sum(1 for nm in cands if not [d for d in days if d.isoformat() not in mat.get(nm, {})])
                    self.status = (f"전략 비교 중 {i + 1}/{len(cands)} · {label(name)}"
                                   + (f" · 남은 시간 {eta_text(pg['eta_s'])}" if pg["eta_s"] else ""))
                    del t_c
                    for d, v in per_day.items():
                        if isinstance(v, dict):
                            row[d] = v["ret"]
                            drow[d] = {"trades": v.get("trades"), "slip": v.get("slip")}
                            if v.get("syms"):           # 01-02: 리플레이가 산 종목·시각 (가상 vs 리플레이 차이 원인 찾기용)
                                drow[d]["syms"] = v["syms"]
                        else:
                            row[d] = v
                    self.save(mat, detail, pen, computing=True)
            self.save(mat, detail, pen)           # 다 끝남 (후보 페이퍼는 이 표시가 꺼진 뒤에만 고름)
            keep = ds if want_x and len(days) >= MIN_DAYS else None
            if keep is None:
                release_dataset(self.__dict__.pop("_ds_open", None))
            del ds                                # 시세 묶음을 놓고 다음 계산에 자리 넘김 (탐색할 땐 판단 뒤에)
            self.progress = {}
            if keep is None:
                holder.update(key="", what="", since=0.0)
                lock.release()
                got = False
            mat = {k: v for k, v in self.load().items() if k in cands}
            if self.lane:
                res = self.decide_lane(mat)
            else:
                lb, note = LOOKBACK, ""
                try:
                    self.status = "비교 기간(20·30·45·60일) 날짜 순 재연 중"
                    lb, note = await asyncio.to_thread(self.choose_lookback, mat)
                except Exception:  # noqa: BLE001 — 실패하면 기본 60일
                    log.warning("비교 기간 자동 조정 실패", exc_info=True)
                res = self.decide(mat, lookback=lb)
                if note:
                    res["why"] = f"{res['why']} · {note}"
                    self.status = f"{self.status} · {note}"
                    log.info("%s %s", self.market, note)
            warn = self.sanity(detail, mat)
            if warn:
                res["anomaly"] = warn
                self.status = f"자동 판단 자료 이상: {warn}. 기본 전략으로 매매합니다"
                log.warning("%s %s", self.market, self.status)
            if keep is not None:                   # 다음 거래일 전략을 정한 뒤, 같은 묶음으로 조합 탐색
                st0 = self.status
                try:
                    from backtest import explore
                    msg = await explore.session(self, self._explore_stop_now, ds_ready=keep)
                    if msg:
                        log.info("%s %s", self.market, msg)
                except Exception:  # noqa: BLE001 — 탐색이 실패해도 자동 판단 결과는 그대로
                    log.warning("%s 조합 탐색 (본 계산 묶음) 실패", self.market, exc_info=True)
                finally:
                    del keep
                    self.status = st0
            return res
        finally:
            release_dataset(self.__dict__.pop("_ds_open", None))
            if got:
                (_HOLDER_L if self.lane else _HOLDER).update(key="", what="", since=0.0)
                self.progress = {}
                lock.release()
            self.running = False

    explore_stop = None        # 엔진이 넣어 줌: 탐색을 멈출 조건 (장 시작·프로그램 종료·탐색 끔)

    def _explore_stop_now(self) -> bool:
        if self.busy is not None and self.busy():
            return True
        f = self.explore_stop
        return bool(f()) if f is not None else False

    def _explore_wanted(self, n_have: int, done: bool) -> bool:
        """본 계산 뒤 같은 묶음으로 조합 탐색을 할까: 메인 단타 · 성적 20일 이상 · 장 끝남 · 오늘 몫 남음 · 멈출 조건 없음."""
        if self.lane or self.explore_stop is None or n_have < MIN_DAYS or not done:
            return False
        try:
            from backtest import explore
            return explore.wants(self.market) and not self._explore_stop_now()
        except Exception:  # noqa: BLE001
            return False

    def _ordered(self, cands: dict) -> dict:
        """계산 순서: 기본 → 지금 쓰는 전략 → 지난 2등 → 나머지. 표를 새로 만들 때 '지금 vs 2등' 비교(후보 페이퍼)가
        가장 먼저 가능해지도록."""
        first = [DEFAULT if not self.lane else "pn_base"]
        try:
            first.append(json.loads((DATA_DIR / f"active_params_{self.key}.json").read_text(encoding="utf-8")).get("pick"))
        except (OSError, ValueError):
            pass
        try:
            first.append(json.loads((DATA_DIR / f"challenger_{self.key}.json").read_text(encoding="utf-8")).get("name"))
        except (OSError, ValueError):
            pass
        # 12-09: 실거래 인버스 3번 모두 손실 → '인버스 안 씀'과 인버스 변형을 다른 새 후보보다 먼저 계산
        first += ["rvol2_staged_inv_off", "inv_off", "rvol2_staged_inv_vwap", "inv_vwap", "inv_tc60", "inv_w20", "inv_w60"]
        out = {k: cands[k] for k in dict.fromkeys(x for x in first if x in cands)}
        out.update({k: v for k, v in cands.items() if k not in out})
        return out

    @staticmethod
    def sanity(detail: dict, mat: dict) -> str:
        """리플레이 표가 말이 되는지: 최근 5일 넘게 모든 전략이 0건이면 자료가 잘못된 것 (예전 국내 지수 가격 0 문제)."""
        keys = sorted({d for row in mat.values() for d in row})[-LOOKBACK:]
        if len(keys) < 5:
            return ""
        trades = sum((detail.get(k, {}).get(d) or {}).get("trades") or 0 for k in mat for d in keys)
        if trades == 0:
            return f"최근 {len(keys)}일 모든 전략 리플레이가 0건"
        return ""

    @staticmethod
    def self_confidence(mat: dict, k: str, keys: list[str]) -> tuple[float, int]:
        """전략 하나의 날짜별 결과를 2,000번 다시 뽑아 합계가 + 인 비율, 거래한 날 수."""
        import random
        vals = [mat.get(k, {}).get(d, 0.0) for d in keys]
        nd = sum(1 for v in vals if abs(v) > 1e-12)
        if not vals or nd == 0:
            return 0.0, nd
        rng = random.Random(7)
        n = len(vals)
        return sum(1 for _ in range(2000) if sum(rng.choice(vals) for _ in range(n)) > 0) / 2000, nd

    @staticmethod
    def confidence(mat: dict, k: str, keys: list[str]) -> tuple[float, int]:
        """기본 대비 후보의 날짜별 차이를 2,000번 다시 뽑아 합계가 + 인 비율 (같은 입력이면 같은 값)."""
        import random
        base, row = mat.get(DEFAULT, {}), mat.get(k, {})
        diffs = [row.get(d, 0.0) - base.get(d, 0.0) for d in keys]
        n_diff = sum(1 for x in diffs if abs(x) > 1e-9)
        if not diffs or n_diff == 0:
            return 0.0, n_diff
        rng = random.Random(7)
        n = len(diffs)
        win = sum(1 for _ in range(2000) if sum(rng.choice(diffs) for _ in range(n)) > 0)
        return win / 2000, n_diff

    @property
    def lb_path(self):
        return DATA_DIR / f"lookback_{self.key}.json"

    def lb_state(self) -> dict:
        try:
            st = json.loads(self.lb_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st = {}
        st.setdefault("lb", LOOKBACK)
        st.setdefault("since", "")          # 지금 기간으로 바꾼 뒤 처음 기록할 날짜 (이 날부터 '바꾼 뒤 성적')
        st.setdefault("start", "")          # 기록을 시작한 날 (이 날 뒤의 날짜만 새 날짜로 기록 → 처음 15일은 사후가 아님)
        st.setdefault("fwd", {})            # 날짜 → {기간: 그날 성적}. 처음 본 값으로 고정 (나중에 표가 바뀌어도 안 고침)
        st.setdefault("blocked", {})        # 기간 → 다시 쓸 수 있는 날 (사후 검증에서 진 기간은 잠시 제외)
        st.setdefault("events", [])
        return st

    def lb_fwd(self, st: dict, L: int) -> tuple[int, float, float]:
        """지금 기간으로 바꾼 뒤 새 날짜들: (날 수, 그 기간 합, 60일 합)."""
        ds = [d for d in sorted(st["fwd"]) if d >= st["since"]] if st["since"] else []
        return (len(ds), sum(st["fwd"][d].get(str(L), 0.0) for d in ds),
                sum(st["fwd"][d].get(str(LOOKBACK), 0.0) for d in ds))

    def choose_lookback(self, mat: dict) -> tuple[int, str]:
        """비교 기간 자동 조정 (12-09 '날짜 유동적 조정'): 20·30·45·60거래일 중 어느 기간으로 고르는 게 나았나를
        최근 15거래일 날짜 순 재연으로 비교한다 (그날 전까지의 기록으로만 고르고 그날 성적을 받음 → 미래를 보지 않음).
        60일(기본)보다 0.5%p 이상 나은 기간이 있을 때만 바꾼다.
        사후 검증: 바꾼 뒤 새 거래일 성적을 처음 본 값으로 고정 기록하고, 10일 뒤 60일보다 0.5%p 넘게 뒤지거나
        20일 지나도 60일보다 못하면 60일로 되돌리고 그 기간은 20거래일 동안 빼 둔다. 돌려주는 값: (기간, 설명)."""
        allk = sorted({d for row in mat.values() for d in row})
        if len(allk) < MIN_DAYS + LB_TEST_DAYS:
            return LOOKBACK, ""
        res, daily = {}, {}
        win = allk[-LB_TEST_DAYS:]
        for L in LB_OPTIONS:
            vals = []
            for t in range(len(allk) - LB_TEST_DAYS, len(allk)):
                hist = allk[:t][-L:]
                sub = {k: {d: r[d] for d in hist if d in r} for k, r in mat.items()}
                pick = self.decide(sub, dry=True)["pick"]
                vals.append(mat.get(pick, {}).get(allk[t], 0.0) if pick else 0.0)
            res[L], daily[L] = sum(vals), vals
        self.lookback_test = {"res": res, "days": LB_TEST_DAYS}
        txt = " · ".join(f"{L}일 {v * 100:+.2f}%" for L, v in sorted(res.items()))
        st = self.lb_state()
        if not st["start"]:
            st["start"] = allk[-1]
        for i, d in enumerate(win):                       # 새 날짜만, 처음 본 값으로
            if d > st["start"] and d not in st["fwd"]:
                st["fwd"][d] = {str(L): daily[L][i] for L in LB_OPTIONS}
        for d in sorted(st["fwd"])[:-LB_FWD_KEEP]:
            del st["fwd"][d]
        last = allk[-1]
        st["blocked"] = {k: v for k, v in st["blocked"].items() if v > last}
        cur = int(st["lb"]) if int(st["lb"]) in LB_OPTIONS else LOOKBACK
        h = LB_TEST_DAYS // 2

        def beats(L: int, ref: int) -> bool:
            both = all(sum(daily[L][a:b]) >= sum(daily[ref][a:b]) - 1e-12 for a, b in ((0, h), (h, None)))
            return res[L] >= res[ref] + LB_MARGIN and both

        def switch(L: int, why: str) -> None:
            st["events"] = (st["events"] + [{"day": last, "from": cur, "to": L, "why": why}])[-20:]
            st.update(lb=L, since=_next_key(last))
        note = ""
        if cur != LOOKBACK:
            n, mine, base = self.lb_fwd(st, cur)
            fwd_txt = f"바꾼 뒤 {n}일: {cur}일 {mine * 100:+.2f}% vs 60일 {base * 100:+.2f}%"
            if (n >= LB_FWD_EARLY and mine < base - LB_MARGIN) or (n >= LB_FWD_DROP and mine < base):
                st["blocked"][str(cur)] = _add_days(last, LB_BLOCK_DAYS)
                switch(LOOKBACK, f"사후 검증 실패 ({fwd_txt})")
                note = f"비교 기간 60일로 되돌림 (사후 검증: {fwd_txt}) · {cur}일은 {LB_BLOCK_DAYS}거래일 동안 안 씀"
                cur = LOOKBACK
            else:
                alt = [L for L in LB_OPTIONS if L not in (cur, LOOKBACK) and str(L) not in st["blocked"] and beats(L, cur)]
                if alt:
                    to = max(alt, key=lambda L: res[L])
                    switch(to, f"재연에서 {cur}일보다 나음")
                    note = f"비교 기간 {cur}일 → {to}일 (최근 {LB_TEST_DAYS}일 날짜 순 재연: {txt})"
                    cur = to
                else:
                    note = f"비교 기간 {cur}일 유지 ({fwd_txt} · 재연: {txt})"
        if not note:
            ok = [L for L in LB_OPTIONS if L != LOOKBACK and str(L) not in st["blocked"] and beats(L, LOOKBACK)]
            if ok:
                to = max(ok, key=lambda L: (res[L], L))
                switch(to, "재연에서 60일보다 나음")
                note = f"비교 기간 {to}일 (최근 {LB_TEST_DAYS}일 날짜 순 재연: {txt})"
                cur = to
            else:
                bl = f" · 쉬는 기간 {', '.join(k + '일' for k in sorted(st['blocked']))}" if st["blocked"] else ""
                note = f"비교 기간 {LOOKBACK}일 유지 (최근 {LB_TEST_DAYS}일 날짜 순 재연: {txt}){bl}"
        st["res"] = {str(k): v for k, v in res.items()}
        st["note"] = note
        try:
            self.lb_path.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        except OSError:
            log.warning("비교 기간 기록 저장 실패", exc_info=True)
        return cur, note

    def decide(self, mat: dict[str, dict[str, float]], lookback: int | None = None, dry: bool = False) -> dict:
        keys = sorted({d for row in mat.values() for d in row})[-(lookback or LOOKBACK):]
        sums = {k: sum(row.get(d, 0.0) for d in keys) for k, row in mat.items()}
        ranking = [(label(k), round(v * 100, 2)) for k, v in sorted(sums.items(), key=lambda x: -x[1])[:5]]
        pick: str | None = DEFAULT
        if len(keys) < MIN_DAYS:
            why = f"성적 쌓는 중 ({len(keys)}/{MIN_DAYS}거래일). 검증된 기본 전략으로 매매합니다"
        else:
            base = sums.get(DEFAULT, 0.0)
            h = len(keys) // 2

            def halves(k: str) -> tuple[float, float]:
                row = mat.get(k, {})
                return sum(row.get(d, 0.0) for d in keys[:h]), sum(row.get(d, 0.0) for d in keys[h:])
            b1, b2 = halves(DEFAULT)
            recent = keys[-RECENT_DAYS:]

            def rsum(k: str) -> float:
                return sum(mat.get(k, {}).get(d, 0.0) for d in recent)
            from backtest import explore
            fwd = {k: explore.forward(self.market, k, mat, keys) for k in sums if k.startswith("ex_")}
            rivals = {k: v for k, v in sums.items() if k != DEFAULT and v > 0 and v >= base + SWITCH_MARGIN
                      and halves(k)[0] >= b1 and halves(k)[1] >= b2
                      and rsum(k) >= rsum(DEFAULT) - 1e-12               # 12-09: 최근 10거래일에도 기본보다 못하지 않을 것
                      and all(d in mat.get(k, {}) for d in keys)        # 같은 날들로 계산된 후보끼리만 비교
                      and (k not in fwd or fwd[k]["ok"])}               # 조합 탐색에서 찾은 것은 올린 뒤 새 날짜에서도 확인
            conf = {k: self.confidence(mat, k, keys) for k in rivals}
            weak = {k for k, (c, nd) in conf.items() if c < CONF_MIN or nd < CONF_MIN_DAYS}
            strong = {k: v for k, v in rivals.items() if k not in weak}
            best = max(strong, key=strong.get) if strong else None
            spa = spa_pvalue(mat, keys, B=300 if dry else 1000, pick=best) if best else 1.0
            n_c = sum(1 for k, row in mat.items() if k != DEFAULT and all(d in row for d in keys))
            if best and spa > SPA_MAX:
                why = (f"최근 {len(keys)}일 {label(best)} {strong[best] * 100:+.2f}% > 기본 {base * 100:+.2f}% 이지만, "
                       f"후보 {n_c}개를 겨룬 운을 빼면 우연일 확률 {spa * 100:.0f}% (기준 {SPA_MAX * 100:.0f}%) → 기본 유지")
                best = None
                spa_blocked = True
            else:
                spa_blocked = False
            if best:
                pick = best
                why = (f"최근 {len(keys)}일 {label(best)} {strong[best] * 100:+.2f}% > 기본 {base * 100:+.2f}% "
                       f"(차이 {SWITCH_MARGIN * 100:.0f}%p 이상, 앞·뒤 절반 모두 우세, 신뢰도 {conf[best][0] * 100:.0f}%, "
                       f"후보 {n_c}개 운 보정 우연 확률 {spa * 100:.0f}%) → 교체")
            elif spa_blocked:
                pass                                   # 이유(why)는 위에서: 후보 수 운 보정 때문에 기본 유지
            elif rivals:
                k = max(rivals, key=rivals.get)
                c, nd = conf[k]
                why = (f"최근 {len(keys)}일 {label(k)} {rivals[k] * 100:+.2f}% 가 더 높지만 신뢰도 {c * 100:.0f}% "
                       f"(다른 날 {nd}일) 로 우연일 수 있어 기본 유지 (기준 {CONF_MIN * 100:.0f}%·{CONF_MIN_DAYS}일)")
            elif base <= BROKEN and all(v <= 0 for v in sums.values()):
                pick = None
                why = f"최근 {len(keys)}일 모든 전략 손실 (기본 {base * 100:+.2f}%) → 관망"
            else:
                why = f"최근 {len(keys)}일 기본 전략 {base * 100:+.2f}%, 뚜렷하게 나은 후보 없음 → 유지"
            if pick is not None:
                # 12-09: 고른 전략 자신도 '이익이 우연이 아닌지' 본다 (미국: 36일 +2.7% 처럼 약할 때 실제 돈을 넣지 않게).
                # 날짜별 결과를 2,000번 다시 뽑아 합계가 + 인 비율이 80% 미만이거나 거래한 날이 8일 미만이면 관망
                sc, nd = self.self_confidence(mat, pick, keys)
                if sc < CONF_MIN or nd < CONF_MIN_DAYS:
                    why = (f"{why} · 그런데 {label(pick)} 자체의 이익도 우연일 수 있어 (신뢰도 {sc * 100:.0f}%, 거래한 날 {nd}일) "
                           f"→ 관망 (가상 매매는 기본 전략으로 계속, 나아지면 자동으로 다시 매매)")
                    pick = None
        if dry:                                          # 비교 기간 재연용: 파일·상태는 건드리지 않음
            return {"pick": pick, "why": why}
        write_active(self.market, pick, sums.get(pick, 0.0) if pick else 0.0, len(keys), "next")
        self.last_result = {"pick": pick, "label": label(pick), "trade": pick is not None, "days": len(keys),
                            "ranking": ranking, "why": why}
        if len(keys) >= MIN_DAYS:
            try:
                from backtest import explore
                explore.maintain(self.market, mat, keys)       # 올린 조합: 새 날짜 성적으로 유지·내림
            except Exception:  # noqa: BLE001 — 탐색 기록 문제로 자동 판단이 멈추면 안 됨
                log.warning("조합 탐색 기록 정리 실패", exc_info=True)
        self.status = f"다음 거래일: {label(pick)} · {why}"
        log.info("%s 자동 판단: %s", self.market, self.status)
        return self.last_result


LANE_MIN_DAYS = 5          # 탭(동전주) 자동 판단: 이만큼 쌓이기 전에는 기본 후보로 가상 매매


def lane_stats(mat: dict, keys: list[str]) -> dict:
    """후보마다: 합계·앞/뒤 절반·이익일 비율·'합계가 + 일 확률'(날짜를 다시 뽑아 2,000번)·최대 낙폭 (일 수익률 누적)."""
    import random
    out = {}
    h = len(keys) // 2
    for k, row in mat.items():
        if not keys or not all(d in row for d in keys):
            continue
        vals = [row[d] for d in keys]
        rng = random.Random(11)
        n = len(vals)
        conf = sum(1 for _ in range(2000) if sum(rng.choice(vals) for _ in range(n)) > 0) / 2000 if any(vals) else 0.0
        eq = pk = mdd = 0.0
        for v in vals:
            eq += v
            pk = max(pk, eq)
            mdd = max(mdd, pk - eq)
        out[k] = {"sum": sum(vals), "first": sum(vals[:h]), "second": sum(vals[h:]), "conf": conf, "mdd": mdd,
                  "days": n, "active_days": sum(1 for v in vals if abs(v) > 1e-12)}
    return out


def lane_eligible(st: dict, days: int) -> bool:
    """실거래 후보 조건: 20거래일 이상, 합계 +, 앞·뒤 절반 모두 +, 우연일 확률 20% 미만, 거래한 날 8일 이상."""
    return (days >= MIN_DAYS and st["sum"] > 0 and st["first"] > 0 and st["second"] > 0
            and st["conf"] >= CONF_MIN and st["active_days"] >= CONF_MIN_DAYS)


def _decide_lane(self, mat: dict[str, dict[str, float]]) -> dict:
    """동전주 같은 탭: 검증된 기본 전략이 없으므로 '기본 유지'가 아니라 후보끼리 겨룬다.
    - 조건(lane_eligible)을 넘는 후보가 있으면 그중 1등 → 실거래 후보 (proven)
    - 없으면 최근 성적 1등으로 가상 매매만 계속 (기록을 쌓아 실제·리플레이 차이를 진단하기 위해)"""
    from config.penny import DEFAULT_PICK
    default = DEFAULT_PICK.get(self.lane, "pn_base")
    keys = sorted({d for row in mat.values() for d in row})[-LOOKBACK:]
    # 12-09: 동전주 종목의 지난 분봉은 토스에서 최근 며칠치만 받을 수 있어, 앞쪽 날들은 모든 후보가 0건(자료 없음)이었다.
    # 그 빈 날까지 '앞 절반'으로 치면 영원히 통과를 못 하고 기록도 부풀려진다 → 처음으로 거래가 있었던 날부터 센다.
    first = next((i for i, d in enumerate(keys) if any(abs(row.get(d, 0.0)) > 1e-12 for row in mat.values())), len(keys))
    if first:
        keys = keys[first:]
    st = lane_stats(mat, keys)
    ranking = [(label(k), round(v["sum"] * 100, 2)) for k, v in sorted(st.items(), key=lambda x: -x[1]["sum"])[:5]]
    ok = {k: v for k, v in st.items() if lane_eligible(v, len(keys))}
    if ok:
        pick, proven = max(ok, key=lambda k: ok[k]["sum"]), True
        v = ok[pick]
        why = (f"최근 {len(keys)}일 {label(pick)} {v['sum'] * 100:+.2f}% (앞 {v['first'] * 100:+.2f}% · 뒤 {v['second'] * 100:+.2f}%, "
               f"신뢰도 {v['conf'] * 100:.0f}%) → 실거래 후보")
    elif len(keys) < LANE_MIN_DAYS or not st:
        pick, proven = default, False
        why = (f"성적 쌓는 중 ({len(keys)}/{MIN_DAYS}거래일, 토스가 동전주 지난 분봉을 며칠치만 줘서 매일 쌓는 중). "
               f"기본 후보로 가상 매매만 합니다")
    else:
        pick, proven = max(st, key=lambda k: st[k]["sum"]), False
        v = st[pick]
        why = (f"최근 {len(keys)}일 검증을 넘은 전략이 없습니다 (1등 {label(pick)} {v['sum'] * 100:+.2f}%, "
               f"신뢰도 {v['conf'] * 100:.0f}%). 가상 매매로만 기록을 쌓습니다")
    pv = st.get(pick) or {}
    write_active(self.market, pick, pv.get("sum", 0.0), len(keys), "next", lane=self.lane,
                 extra={"proven": proven, "replay_mdd": pv.get("mdd", 0.0), "conf": pv.get("conf", 0.0), "why": why})
    self.last_result = {"pick": pick, "label": label(pick), "trade": True, "proven": proven, "days": len(keys),
                        "ranking": ranking, "why": why}
    self.status = f"다음 거래일: {label(pick)} · {why}"
    log.info("%s %s 자동 판단: %s", self.market, self.lane, self.status)
    return self.last_result


AutoTuner.decide_lane = _decide_lane


from backtest.replay_worker import ReplayStopped  # noqa: E402 — 계산 도중 시세 묶음을 내려놓음 → 리플레이를 멈춤


def _released(ds) -> bool:
    return ds is not None and bool(ds.__dict__.get("_released"))


def release_dataset(ds) -> None:
    """시세 묶음을 다 쓴 뒤: 캐시 DB 연결·올려 둔 분봉 조각(과 리플레이 작업 프로세스)을 내려놓는다. 없거나 이미 닫았으면 아무 일도 안 함.
    12-31: '내려놓음' 표시를 남긴다. 업데이트로 끌 때 취소된 작업의 finally 가 이걸 부르는 동안에도 to_thread 리플레이 스레드는
    계속 돌아, 꺼진 작업 프로세스 대신 닫힌 묶음으로 본 프로세스에서 다시 계산했다 (12-30 07:21·17:52 경고와 Traceback)."""
    if ds is None:
        return
    ds.__dict__["_released"] = True
    from core.repeat_log import first_warn
    try:
        w = ds.__dict__.pop("_worker", None)
        if w is not None:
            w.close()
            # 본 프로그램의 '프로그램 상태' 줄에는 작업 프로세스의 메모리가 잡히지 않는다 → 끌 때 한 줄로 남긴다
            log.info("리플레이 작업 프로세스를 껐습니다 (계산한 날 %d개 · 메모리 최대 %s)", w.days_done,
                     f"{w.mem_max:,.0f}MB" if w.mem_max else "모름")
    except Exception:  # noqa: BLE001
        first_warn(log, "리플레이 작업 프로세스를 닫지 못했습니다")
    try:
        close = getattr(ds, "close", None)
        if close is not None:
            close()
    except Exception:  # noqa: BLE001
        first_warn(log, "시세 묶음을 닫지 못했습니다")


def _hold(busy, on_wait=None, step: float = 15.0) -> None:
    """다른 시장이 장중(또는 곧 개장)이면 무거운 계산을 멈추고 기다린다. 계산 스레드가 CPU 를 잡아
    실시간 매매·화면이 느려지는 것을 막는다 (같은 프로그램이라 파이썬 GIL 을 나눠 쓴다)."""
    import time as _t
    first = True
    while busy is not None and busy():
        if first and on_wait is not None:
            on_wait(True)
        first = False
        _t.sleep(step)
    if not first and on_wait is not None:
        on_wait(False)


_HEAVY: dict[int, asyncio.Lock] = {}
_LANE: dict[int, asyncio.Lock] = {}


def lane_lock() -> asyncio.Lock:
    """동전주 자동 판단끼리만 하나씩 (종목 80개·며칠치라 가벼움). 본 계산과 같은 잠금을 쓰면 매일 맨 뒤로 밀려
    미국 동전주는 한 번도 못 돌았다 (12-09)."""
    key = id(asyncio.get_running_loop())
    if key not in _LANE:
        _LANE.clear()
        _LANE[key] = asyncio.Lock()
    return _LANE[key]


def heavy_lock() -> asyncio.Lock:
    """시세 묶음 + 리플레이는 PC 를 많이 써서 한 번에 하나만 (국내·미국·동전주 자동 판단이 같이 돌지 않게). 이벤트 루프마다 하나."""
    key = id(asyncio.get_running_loop())
    if key not in _HEAVY:
        _HEAVY.clear()
        _HEAVY[key] = asyncio.Lock()
    return _HEAVY[key]


def _low_priority() -> None:
    """리플레이 스레드는 윈도우에서 '낮음 이상' 우선순위로 (다른 프로그램·실시간 매매가 먼저)."""
    import sys
    if sys.platform != "win32":
        return
    try:
        import ctypes
        k = ctypes.windll.kernel32
        k.SetThreadPriority(k.GetCurrentThread(), -1)        # THREAD_PRIORITY_BELOW_NORMAL
    except Exception:  # noqa: BLE001
        pass


_WORKER_FAILS = [0]        # 작업 프로세스를 못 띄운 횟수 (이 프로그램이 켜져 있는 동안). 3번이면 더 시도하지 않는다
WORKER_MAX_FAILS = 3


def _worker_for(ds):
    """이 시세 묶음에 붙은 작업 프로세스 (없으면 띄운다). 쓸 수 없으면 None → 예전처럼 같은 프로세스에서 계산."""
    from backtest import replay_worker as rw
    if getattr(ds, "store", None) is None or not rw.enabled() or _WORKER_FAILS[0] >= WORKER_MAX_FAILS:
        return None
    w = ds.__dict__.get("_worker")
    if w is not None and w.alive():
        return w
    from core.repeat_log import first_warn
    try:
        if w is not None:
            w.close()
        w = rw.ReplayWorker().start()
        w.init(ds)
        ds.__dict__["_worker"] = w
        log.info("리플레이 작업 프로세스를 띄웠습니다 (pid %s)", getattr(w.proc, "pid", "?"))
        return w
    except rw.WorkerError as e:
        _WORKER_FAILS[0] += 1
        ds.__dict__.pop("_worker", None)
        first_warn(log, "리플레이 작업 프로세스를 쓰지 못해 같은 프로세스에서 계산합니다 (%s)", e, key="replay-worker-start")
        return None


def _replay_in_worker(w, market: str, ov: dict, days: list[date], busy, on_wait, lane: str, ds=None) -> dict:
    """작업 프로세스에 하루씩 시킨다. 하루 끝날 때마다 busy 를 확인하는 자리는 예전과 같다.
    12-30: busy 로 몇 시간 기다리는 사이(국내 표 계산 중 미국 개장) 작업 프로세스는 일이 없어 15분 뒤 스스로 끝난다.
    예전엔 다음 날 계산이 '작업 프로세스가 꺼져 있음' 으로 실패해 경고·Traceback 을 남기고 묶음 전체를 본 프로세스에서
    다시 계산했다 → 꺼져 있으면 새로 띄워 이어서 계산한다 (못 띄우면 예전처럼 실패로 올려 본 프로세스에서 계산)."""
    from backtest.replay_worker import WorkerError
    out: dict = {}
    for d in days:
        if _released(ds):
            raise ReplayStopped("시세 묶음을 내려놓음")
        if ds is not None and not w.alive():
            if ds.__dict__.get("_worker") is w:
                ds.__dict__.pop("_worker", None)
            w.close()
            nw = _worker_for(ds)
            if nw is None:
                raise WorkerError("작업 프로세스가 꺼져 있음 (다시 띄우지 못함)")
            w = nw
        r = w.day(market, ov, lane, d)
        out[r["day"]] = {"ret": r["ret"], "trades": r.get("trades"), "slip": r.get("slip"), "syms": r.get("syms")}
        _hold(busy, on_wait)
    return out


def _replay_blocking(market: str, ov: dict, ds, days: list[date], busy=None, on_wait=None, lane: str = "") -> dict[str, float]:
    """리플레이 (실시간 엔진·화면이 멈추지 않게 본 루프 밖에서). 하루 끝날 때마다 busy 를 확인.
    12-26: 시세 묶음이 캐시 DB 에서 읽는 방식(store)이면 별도 프로세스에서 돌린다 (backtest/replay_worker.py).
    못 쓰면 예전처럼 이 스레드의 별도 이벤트 루프에서 돌린다 (결과는 같다)."""
    import threading
    from backtest.market_replay import run_replay
    if ds is not None:
        ds.__dict__.pop("_released", None)                # 새로 시작한 계산 (내려놓은 뒤 같은 묶음을 다시 쓰는 경우)
    w = _worker_for(ds)
    if w is not None:
        from backtest.replay_worker import WorkerError
        try:
            return _replay_in_worker(w, market, ov, days, busy, on_wait, lane, ds=ds)
        except WorkerError as e:
            if _released(ds):                              # 종료 중 내려놓아 작업 프로세스가 꺼진 것: 실패가 아니다. 다시 계산하지 않는다
                raise ReplayStopped("시세 묶음을 내려놓음") from e
            w = ds.__dict__.get("_worker") or w            # 도중에 새로 띄운 작업 프로세스일 수 있다
            # 작업 프로세스가 죽었거나 그 안에서 계산이 실패함 → 여기서 다시 계산한다 (계산 자체의 오류면 같은 오류가 여기서 그대로 난다)
            from core.repeat_log import first_warn
            first_warn(log, "리플레이 작업 프로세스 실패 → 같은 프로세스에서 다시 계산 (%s)", e, key="replay-worker-run", every_s=3600)
            if not w.alive():
                ds.__dict__.pop("_worker", None)
    _low_priority()
    th = threading.current_thread()
    old_name, th.name = th.name, f"replay-{market}"       # 로그 필터가 이 스레드의 가상 매매 기록을 거른다

    async def go():
        r = await run_replay(lambda: make_settings(market, ov, lane=lane), ds, days, progress=lambda *_: _hold(busy, on_wait))
        return {x["day"]: {"ret": x["net_pct"], "trades": x.get("trades"), "slip": x.get("slip"), "syms": x.get("syms")}
                for x in r["per_day"]}
    try:
        return asyncio.run(go())
    finally:
        th.name = old_name
