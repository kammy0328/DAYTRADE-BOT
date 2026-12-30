"""워크포워드 자동 재선택.

매 거래일 장 시작 전, 직전 lookback 일 동안 후보 설정들의 리플레이 성적을 비교해 그날 쓸 설정을 고른다.
직전 성적이 기준(min_score)을 넘는 설정이 하나도 없으면 그날은 신규 진입을 쉰다(관망).

이 방식의 진짜 성적 = '그날 고른 설정이 그날 낸 손익'을 이어 붙인 곡선 (선택에 그날 데이터를 쓰지 않음).
고정 설정의 전체 기간 성적은 사후 선택이라 참고용일 뿐이다.

사용 (토스 API 키 필요, 사용자 PC에서)
  python -m backtest.walkforward --market kr --days 25 --lookback 7
  → data/active_params_kr.json 생성. 봇은 시작할 때 이 파일을 읽어 그날 설정을 적용한다.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.settings import DATA_DIR, Settings, load_settings  # noqa: E402

# 자동 판단 후보 (시장 기본값 위에 덮어쓰는 값). 매일 장 마감 뒤 최근 10거래일 성적으로 하나를 고른다
_SCALP_TIGHT = {
    "strategy.vol_mult": 2.0, "strategy.max_entries_per_symbol": 3, "strategy.min_atr_cost_mult": 2.0,
    "risk.exit_mode": "classic", "risk.stop_mode": "fixed", "risk.stop_loss_pct": 0.004, "risk.min_stop_pct": 0.003,
    "risk.min_stop_atr": 0.0, "risk.take_profit_pct": 0.006, "risk.partial_take_ratio": 1.0,
    "risk.breakeven_after_pct": 0.004, "risk.trail_activate_pct": 0.005, "risk.trail_pct": 0.003,
    "risk.time_cut_min": 3.0, "risk.time_cut_min_progress": 0.002,
}
_SCALP_WIDE = {**_SCALP_TIGHT, "risk.stop_loss_pct": 0.005, "risk.min_stop_pct": 0.004, "risk.take_profit_pct": 0.010,
               "risk.breakeven_after_pct": 0.006, "risk.trail_activate_pct": 0.008, "risk.trail_pct": 0.004,
               "risk.time_cut_min": 5.0}
_B2S = {"scanner.min_rvol": 2.0, "risk.exit_mode": "staged"}      # 12-09 국내 1등 (AI 후보 '거래량2배+단계청산'과 같은 값)

_BASE_CANDIDATES: dict[str, dict] = {
    "mom_base": {},                                               # 시장 기본값 (국내: 재진입 금지+비용 필터, 미국: 단계별 청산)
    "mom_classic": {"risk.exit_mode": "classic", "risk.min_stop_atr": 0.0,     # 예전 기본값
                    "strategy.max_entries_per_symbol": 2, "strategy.min_atr_cost_mult": 0.0},
    "pb_default": {"strategy.name": "pullback"},                 # 눌림 재돌파 (보강지시서, 검증 반영 프리셋)
    # ORB(시초 구간 돌파)는 리플레이에서 국내 -6.4%, 미국 -5.0% 로 크게 잃어 후보에서 뺌 (전략 코드는 남김)
    "scalp_tight": _SCALP_TIGHT,                                 # 스캘핑: +0.6% 익절 / -0.4% 손절 / 3분
    "scalp_wide": _SCALP_WIDE,                                   # 스캘핑: +1.0% 익절 / -0.5% 손절 / 5분
}


_PB_AM = {"strategy.name": "pullback", "strategy.trading_windows": [["09:35", "10:45"]]}   # 미국 12-09 1등 (pb_morning)
_INV60 = {**_B2S, "strategy.max_vwap_extension": 0.02, "regime.inverse_weight": 0.6}   # 국내 12-10 1등 (ext2_invw60)


def candidates(market: str, lane: str = "") -> dict[str, dict]:
    if lane == "penny":
        from config.penny import penny_candidates
        return penny_candidates(market)
    morning = [["09:05", "10:15"]] if market == "KR" else [["09:35", "10:45"]]
    extra = ({"mom_staged": {"risk.exit_mode": "staged", "risk.min_stop_atr": 1.0},
              # 국내 20거래일 리플레이: 감시 등락률 상한 12% → 20% 면 +8.07% → +9.91%, 앞·뒤 절반 모두 나음, 낙폭 1.25 → 0.91%
              # (29% 까지 + 급등 제한 해제 + VWAP 3% 는 +5.94% 로 나빠짐 → 넣지 않음)
              "mom_wide": {"scanner.change_max": 0.20},
              # 인버스를 지수가 -1% 이상 내린 날만: 20거래일 +6.63% (지금 +8.07%) 이지만 손익비 3.4·낙폭 0.93% 로 덜 흔들림.
              # 오르는 장이 이어져 인버스 휩쏘가 쌓이면 이쪽이 이길 수 있어 후보로 둔다
              "inv_strict": {"regime.inverse_min_drop": 0.01},
              # 상승장 지수 ETF(KODEX 200) 보유: 지수 모두 +0.5% 이상·20이평 위 3봉·15분 유지되면 사서 ATR×4 스톱까지 보유.
              # 20거래일 +8.07% → +9.06%, 앞·뒤 절반 모두 나음 (강세가 꺾일 때 바로 팔면 +8.47%). 기본값 기준(1%p 초과)엔
              # 조금 못 미쳐 후보로만 둔다
              "mom_bull": {"regime.bull_symbols": ["069500"], "regime.bull_exit_on_weak": False},
              # 12-08 실제: 인버스를 트레일링 스톱으로 판 지 4초 만에 다시 사서 30초 뒤 시장 회복으로 정리. 판 뒤 15분 쉬는 것과 비교
              "inv_cool15": {"regime.inverse_cooldown_min": 15},
              # 12-09: 인버스를 잠금 15분 뒤 단기 꼭대기(VWAP +0.4%)에서 삼 → VWAP +0.1% 안으로 눌릴 때만 / 인버스 아예 안 씀
              "inv_vwap": {"regime.inverse_max_vwap_ext": 0.001},
              "rvol2_staged_inv_vwap": {"scanner.min_rvol": 2.0, "risk.exit_mode": "staged", "regime.inverse_max_vwap_ext": 0.001},
              "inv_off": {"regime.inverse_symbols": []},
              # 12-09 실거래 인버스 3번 모두 손실(-5,614 · -288 · -13,965) → 지금 1등 전략에서 인버스만 뺀 것과 직접 비교
              "rvol2_staged_inv_off": {"scanner.min_rvol": 2.0, "risk.exit_mode": "staged", "regime.inverse_symbols": []},
              # 인버스를 1시간 넘게 들었는데 ±0.3% 안이면 정리 / 인버스 비중을 일반 종목(40%)보다 낮게·높게
              "inv_tc60": {"regime.inverse_max_hold_min": 60},
              "inv_w20": {"regime.inverse_weight": 0.2},
              "inv_w60": {"regime.inverse_weight": 0.6}} if market == "KR"
             else {"mom_classic_exit": {"risk.exit_mode": "classic", "risk.min_stop_atr": 0.0},
                   # 미국 19거래일: 11:30 이후 진입을 빼면 +2.16% → +2.31%, 거래 25 → 14회, 승률 64 → 86% (국내는 오히려 나쁨)
                   "mom_morning": {"strategy.entry_window_end": "11:30"},
                   # 12-09 '미국 단타 수익 더 높게': 지금 1등(눌림 재돌파 오전) 36일 중 23일이 거래 0건 · +2.67%.
                   # 토스 수수료가 왕복 0.2% 라 '더 자주' 와 '한 번에 더 크게' 두 방향으로 겨룬다 (모두 눌림 재돌파 오전 위에)
                   "pb_am_w": {**_PB_AM, "strategy.trading_windows": [["09:35", "12:00"]]},     # 오전 창을 12시까지
                   "pb_am2": {**_PB_AM, "strategy.trading_windows": [["09:35", "10:45"], ["14:30", "15:30"]]},  # 오전 + 마감 1시간
                   "pb_am_rvol2": {**_PB_AM, "scanner.min_rvol": 2.0},                  # 거래량 조건 3배 → 2배
                   "pb_am_amt10": {**_PB_AM, "scanner.min_trading_amount": 10_000_000},  # 거래대금 3천만 → 1천만 달러 (후보 종목 늘림)
                   "pb_am_wide": {**_PB_AM, "scanner.change_max": 0.20},                # 감시 등락률 상한 12% → 20%
                   "pb_am_tp2r": {**_PB_AM, "risk.first_tp_r": 2.0},                   # 1차 목표를 손절폭 2배로 (한 번에 더 크게)
                   "pb_am_runner": {**_PB_AM, "risk.first_tp_sell_ratio": 0.3},        # 1차 목표에서 30% 만 팔고 나머지는 추세
                   "pb_am_pos1": {**_PB_AM, "risk.max_positions": 1, "risk.max_weight": 0.8},   # 한 종목에 몰기
                   # 인버스 (사용자 요청으로 켬): 나스닥 인버스 PSQ / 지수가 -1% 넘게 내린 날만 / 잠금 30분 뒤에
                   "pb_am_inv_sh": {**_PB_AM, "regime.inverse_symbols": ["SH"]},
                   "pb_am_psq": {**_PB_AM, "regime.inverse_symbols": ["PSQ"]},
                   "pb_am_inv_strict": {**_PB_AM, "regime.inverse_symbols": ["SH"], "regime.inverse_min_drop": 0.01},
                   "pb_am_inv_wait30": {**_PB_AM, "regime.inverse_symbols": ["SH"], "regime.inverse_wait_min": 30},
                   # 12-10 실거래: SH 트레일링 스톱(+0.15% 지만 수수료로 -$0.09) 6초 뒤 같은 값에 다시 삼 → 왕복 0.2% 를 또 냄
                   "pb_am_inv_cool15": {**_PB_AM, "regime.inverse_symbols": ["SH"], "regime.inverse_cooldown_min": 15},
                   # 12-10: 미국 36일 표에서 경제 일정 규칙(하루 종일 절반)이 기본 전략을 +0.60%p 깎았다 (일정 있는 5일).
                   # '발표 직후 30분만 쉼' 은 규칙 끈 것과 같은 성적 → 지금 1등에 붙여 겨룬다 (국내는 규칙이 +0.22%p 도와 그대로)
                   "pb_am_ev_skip": {**_PB_AM, "risk.event_mode": "open_skip"}})
    from backtest import ai_candidates, explore, missed_candidates
    return {**_BASE_CANDIDATES, **extra,
            "pb_morning": {"strategy.name": "pullback", "strategy.trading_windows": morning},
            # 경제 일정 규칙(수량 절반·FOMC 전 정리)을 끈 기본 전략: 일정 있는 날만 결과가 달라져 규칙 검증용
            "ev_off": {"risk.event_rules": False},
            # 같은 일정에 규칙만 다르게: 발표 직후 30분만 쉼 / 발표 직후 60분만 절반
            "ev_open_skip": {"risk.event_mode": "open_skip"},
            "ev_open_half": {"risk.event_mode": "open_half"},
            # 변동성 큰 날: 지수 1분 변동성(최근 30분)이 기준을 넘는 동안 수량 절반
            "vol_half": {"risk.vol_scale": True, "risk.vol_cap": 0.0010},
            "vol_half_tight": {"risk.vol_scale": True, "risk.vol_cap": 0.0007},
            # 거래가 너무 적을 때: 거래량 조건(평소 대비 3배)을 2배로 낮춘 것. 11/30~12/07 1주일만 보고 3배로 올렸으니
            # 더 긴 기간에서 다시 겨루게 한다 (자동 판단 신뢰도 80%를 넘을 때만 바뀜)
            "rvol2": {"scanner.min_rvol": 2.0},
            "rvol2_pb": {"strategy.name": "pullback", "scanner.min_rvol": 2.0},
            # 12-09 국내: 지수가 -1.5% 근처를 오가며 시장 필터가 09:00~09:21 사이 20번 넘게 잠김·해제.
            # 한 번 잠기면 3분은 유지 → 리플레이로 지금 1등(거래량 2배 + 단계별 청산)과 기본에 각각 붙여 겨룬다
            "lock3": {"regime.min_lock_s": 180},
            # 12-09 '수익 더 늘릴 방법': 지금 1등(거래량 2배 + 단계별 청산)의 파는 법·시간·종목 수만 바꿔 겨룬다.
            # 오늘 실제 두 거래 모두 +1% 안팎에서 1분 만에 트레일링으로 팔렸고, 판 뒤 더 올랐다 (카페24 23,650 → 23,700+)
            "b2s_trail_wide": {**_B2S, "risk.trailing_min_drop_pct": 0.012, "risk.trailing_atr_multiplier": 2.0},
            "b2s_tp2r": {**_B2S, "risk.first_tp_r": 2.0},                       # 1차 목표를 손절폭의 2배로
            "b2s_runner": {**_B2S, "risk.first_tp_sell_ratio": 0.3},           # 1차 목표에서 30% 만 팔고 나머지는 추세
            # 12-09: 예전 'b2s_am'·'b2s_pm' 은 시간대 설정이 눌림 재돌파에서만 먹어 지금 1등과 똑같이 계산됐다 → 이름을 바꿔 다시 계산
            # 리플레이 종목 목록 치우침 검증: 같은 전략을 그날 상위 250개로 (장중 순위는 그 시각까지의 거래대금)
            "u250_base": {"scanner.replay_top": 250},
            "u250_b2s": {**_B2S, "scanner.replay_top": 250},
            "b2s_am_w": {**_B2S, "strategy.trading_windows": [["09:05", "11:30"]] if market == "KR" else [["09:35", "12:00"]]},
            "b2s_pos3": {**_B2S, "risk.max_positions": 3, "risk.max_weight": 0.3},
            # 12-09 '아직 안 해 본 매매법': 코드에는 있지만 겨뤄 본 적 없는 방식들 (모두 지금 1등 위에)
            "b2s_both": {**_B2S, "strategy.mode": "both"},                     # 고점 돌파 + VWAP 회복 매수 둘 다
            "b2s_reclaim": {**_B2S, "strategy.mode": "vwap_reclaim"},           # VWAP 아래로 눌렸다 다시 올라설 때만
            "b2s_lb10": {**_B2S, "strategy.breakout_lookback": 10},            # 직전 10봉 고점 돌파 (지금 5봉)
            "b2s_lb3": {**_B2S, "strategy.breakout_lookback": 3},              # 직전 3봉 고점 돌파
            "b2s_ext2": {**_B2S, "strategy.max_vwap_extension": 0.02},         # VWAP 이격 +2% 까지 (국내 지금 +1.5%, 미국 +3%)
            "b2s_pm_w": {**_B2S, "strategy.trading_windows": [["13:00", "15:00"]] if market == "KR" else [["13:00", "15:30"]]},
            # 12-10 '수익 더': 국내 45일 수익 대부분이 하락장 인버스에서 나옴 (인버스 끄면 +14.21% → +6.02%, 기본 +9.45% → +1.09%).
            # 지금 1등(VWAP 이격 2%)에 인버스 비중을 키운 것 · 이격 3% · 장이 돌아설 때 대비한 상승장 지수 ETF 를 겨룬다
            "ext2_invw60": {**_B2S, "strategy.max_vwap_extension": 0.02, "regime.inverse_weight": 0.6},
            "ext2_invw80": {**_B2S, "strategy.max_vwap_extension": 0.02, "regime.inverse_weight": 0.8},
            "ext3": {**_B2S, "strategy.max_vwap_extension": 0.03},
            "ext2_bull": {**_B2S, "strategy.max_vwap_extension": 0.02,
                          "regime.bull_symbols": ["069500"] if market == "KR" else ["SPY"], "regime.bull_exit_on_weak": False},
            # 12-10 인버스 한도·코스닥 인버스 (국내, 내일부터 쓰는 '인버스 비중 60%' 위에서)
            **({"ext2_invr75": {**_INV60, "regime.inverse_risk": 0.0075},
                "ext2_kqinv": {**_INV60, "regime.inverse_symbols": ["114800", "251340"], "regime.inverse_pick": "weakest"},
                "ext2_kqinv_r75": {**_INV60, "regime.inverse_symbols": ["114800", "251340"],
                                   "regime.inverse_pick": "weakest", "regime.inverse_risk": 0.0075}}
               if market == "KR" else {}),
            # 12-10 실거래: 인버스를 트레일링 스톱(1,234)으로 판 지 2초 만에 1,235 에 다시 사서 6분 뒤 시장 회복으로 정리.
            # 예전 inv_cool15 는 기본 전략 위라 지금 1등(VWAP 2%)과 직접 비교가 안 됨 → 지금 1등 위에서 겨룬다 (국내만)
            **({"ext2_cool15": {**_B2S, "strategy.max_vwap_extension": 0.02, "regime.inverse_cooldown_min": 15},
                "ext2_strict": {**_B2S, "strategy.max_vwap_extension": 0.02, "regime.inverse_min_drop": 0.01}}
               if market == "KR" else {}),
            # 12-10 '급등주 미리 찾아 들어가기': 시초 갭으로 시작한 종목 · 전일 급등주 다음 날 (리플레이로 겨룸, 이길 때만 바뀜)
            # 시초 구간 돌파(ORB)는 12-07 전 종목 대상으로 국내 -6.4%·미국 -5.0% 였다 → 갭 종목만 + 단계 청산으로 다시 본다
            **_surge(market),
            **_gapcap(market),
            **_flow(market),
            # 12-09 질문 '보유 개수 제한·손실/이익 한도가 맞나' → 같은 38일로 겨뤄 본다 (이길 때만 자동으로 바뀜)
            "pos1": {"risk.max_positions": 1, "risk.max_weight": 0.8},          # 한 번에 1종목, 비중 크게
            "pos3": {"risk.max_positions": 3, "risk.max_weight": 0.3},          # 3종목까지, 종목당 30%
            "plock2": {"risk.daily_profit_lock_pct": 0.02},                    # 하루 +2% 벌면 그날 신규 매수 멈춤
            "loss15": {"risk.daily_loss_limit": 0.015},                        # 하루 손실 한도 -2.5% → -1.5%
            "rvol2_staged_lock3": {"scanner.min_rvol": 2.0, "risk.exit_mode": "staged", "regime.min_lock_s": 180},
            **missed_candidates.active(market),          # 막힌 신호가 자꾸 올랐던 조건만 한 단계 낮춘 후보
            **ai_candidates.active(market),            # Claude 가 제안한 후보 (최대 2개, 똑같이 리플레이로 검증)
            **explore.active(market)}                  # 조합 탐색에서 올린 조합 (최대 3개, 앞으로 검증을 통과해야 고름)


def _flow(market: str) -> dict:
    """12-14 '거래대금·단기 수급 몰린 종목' (사용자가 제주항공으로 크게 번 날). 지금 국내 1등 위에서:
    감시 등락률 상한 12% → 20%, 상한가 근접 차단 22% → 25%, 3분 +5% 급등 차단 → +8%, 최근 5분 거래대금 하한.
    리플레이로 겨뤄 운을 빼고도 이길 때만 자동으로 바뀐다 (국내만, 미국은 거래대금 단위가 달라 따로)."""
    if market != "KR":
        return {}
    wide = {**_INV60, "regime.inverse_risk": 0.0075, "scanner.change_max": 0.20, "scanner.overheat_block": 0.25,
            "scanner.spike_block_pct": 0.08}
    lead = {**_INV60, "regime.inverse_risk": 0.0075}
    return {"flow_wide": wide,
            # 12-14 사용자가 제주항공을 고른 기준: 거래대금+갭 돌파 · 전일 강세+기관 5일 순매수 · 체결강도
            # (체결강도는 리플레이에 틱이 없어 겨룰 수 없음 → 실거래 일지로 따로 본다)
            "flow_prev10": {**wide, "strategy.prev_day_min_change": 0.10},
            "flow_gap3_prev5": {**wide, "strategy.min_gap_pct": 0.03, "strategy.prev_day_min_change": 0.05},
            "flow_inst5": {**wide, "strategy.inst_buy5": True},
            "lead_inst5": {**lead, "strategy.inst_buy5": True},
            "flow_amt20": {**wide, "scanner.min_amt5m": 2_000_000_000},
            "flow_amt50": {**wide, "scanner.min_amt5m": 5_000_000_000},
            "flow_amt20_r5": {**wide, "scanner.min_amt5m": 2_000_000_000, "strategy.max_turnover_rank": 5}}


def _surge(market: str) -> dict:
    """급등주 후보 (12-10). 지금 시장별 1등 위에 조건을 얹은 것 + 시초 구간 돌파 변형."""
    lead = {**_B2S, "strategy.max_vwap_extension": 0.02} if market == "KR" else dict(_PB_AM)
    orb_staged = {"strategy.name": "orb", "risk.exit_mode": "staged"}   # 손절은 ORB(시초 저가·일봉 ATR), 청산만 단계별
    return {
        "gap3_orb": {"strategy.name": "orb", "strategy.min_gap_pct": 0.03},                 # 갭 3%+ · 시초 5분 고가 돌파 · 장 마감까지
        "gap3_orb_st": {**orb_staged, "strategy.min_gap_pct": 0.03},                       # 같은 진입 · 단계별 청산
        "gap3_lead": {**lead, "strategy.min_gap_pct": 0.03},                               # 지금 1등을 갭 3%+ 종목에서만
        # 급등주는 장중 등락률이 감시 상한(국내 12%)을 넘기 쉬워 빠진다 → 상한 20% 로 넓힌 변형도 같이
        "gap3_lead_wide": {**lead, "strategy.min_gap_pct": 0.03, "scanner.change_max": 0.20},
        "prev10_lead": {**lead, "strategy.prev_day_min_change": 0.10},                     # 지금 1등을 전일 +10% 종목에서만
        "prev10_pb": {"strategy.name": "pullback", "strategy.prev_day_min_change": 0.10},  # 전일 급등주 다음 날 눌림 재돌파
    }


def _gapcap(market: str) -> dict:
    """시초 갭이 큰 종목을 빼는 후보 (12-30). 국내 일봉 10년(거래대금 상위 300종목): 시가에 사서 종가에 팔면 갭 +2~3% 는 -0.34%,
    +3~5% 는 -0.57%, +5~10% 는 -1.09% 로 갭이 클수록 더 떨어졌고 거의 모든 해가 그랬다. 그런데 후보에는 '갭이 큰 종목만'만 있었다.
    미국은 갭과 장중 수익이 거의 상관없어 넣지 않는다 (research/stocks/README.md)."""
    if market != "KR":
        return {}
    pm = {**_B2S, "strategy.trading_windows": [["13:00", "15:00"]]}
    return {"gapcap2": {"strategy.max_gap_pct": 0.02},                   # 기본 전략 · 갭 +2% 이하만
            "gapcap2_b2s": {**_B2S, "strategy.max_gap_pct": 0.02},
            "gapcap2_pm": {**pm, "strategy.max_gap_pct": 0.02},          # 지금 1등(오후만)에 얹은 것
            "gapcap0_pm": {**pm, "strategy.max_gap_pct": 0.0}}           # 보합·하락 출발만


def make_settings(market: str, overrides: dict, base: Settings | None = None, lane: str = "") -> Settings:
    s = base or Settings()
    if base is None:
        s.market = market
        s.apply_market_defaults()
        if lane:
            from config.penny import apply_lane          # 실제 엔진(load_settings)과 같은 순서: 시장 → 탭 → 후보
            apply_lane(s, lane)
    s.mode = "paper"
    s.risk.catastrophe_stop = False
    s.notify.telegram_enabled = False
    if "strategy.name" in overrides:
        s.strategy.name = overrides["strategy.name"]
        s.apply_strategy_preset()
    apply_params(s, overrides)
    return s


def apply_params(s: Settings, params: dict) -> None:
    for key, value in params.items():
        sec, attr = key.split(".")
        obj = getattr(s, sec)
        cur = getattr(obj, attr)
        if isinstance(cur, bool):
            value = bool(value)
        elif isinstance(cur, int) and not isinstance(value, list):
            value = int(value)
        elif isinstance(cur, float):
            value = float(value)
        setattr(obj, attr, value)


@dataclass
class WFDay:
    day: str
    pick: str | None          # None = 관망
    score: float
    ret: float                # 그날 실제 수익률 (선택한 설정의 그날 성적)


def walk_forward(matrix: dict[str, dict[str, float]], days: list[str], lookback: int = 7,
                 metric: str = "sum", min_score: float = 0.0, min_days: int | None = None) -> list[WFDay]:
    """matrix[config][day] = 그날 순수익률(운용자금 대비). 날짜는 오름차순 문자열."""
    min_days = min_days or lookback
    out: list[WFDay] = []
    for i, d in enumerate(days):
        hist = days[max(0, i - lookback):i]
        if len(hist) < min_days:
            continue
        best, best_score = None, float("-inf")
        for name, row in matrix.items():
            vals = [row.get(h, 0.0) for h in hist]
            score = _score(vals, metric)
            if score > best_score:
                best, best_score = name, score
        if best is None or best_score <= min_score:
            out.append(WFDay(d, None, best_score, 0.0))
        else:
            out.append(WFDay(d, best, best_score, matrix[best].get(d, 0.0)))
    return out


def _score(vals: list[float], metric: str) -> float:
    if not vals:
        return float("-inf")
    if metric == "sum":
        return sum(vals)
    if metric == "sharpe":
        m = sum(vals) / len(vals)
        var = sum((v - m) ** 2 for v in vals) / max(1, len(vals) - 1)
        return m / (var ** 0.5) if var > 0 else (m * 100)
    if metric == "worst_ok":            # 합계가 플러스이면서 최악의 날이 너무 나쁘지 않은 것 우대
        return sum(vals) + 0.5 * min(vals)
    raise ValueError(metric)


def summarize(wf: list[WFDay]) -> dict:
    rets = [x.ret for x in wf]
    eq, peak, mdd = 1.0, 1.0, 0.0
    curve = []
    for r in rets:
        eq *= 1 + r
        peak = max(peak, eq)
        mdd = max(mdd, 1 - eq / peak)
        curve.append(eq)
    traded = [x for x in wf if x.pick]
    return {"days": len(wf), "traded_days": len(traded), "total": eq - 1, "mdd": mdd,
            "pos_days": sum(1 for r in rets if r > 0), "neg_days": sum(1 for r in rets if r < 0), "curve": curve}


async def build_matrix(ds, market: str, days: list[date], candidates: dict[str, dict], progress=print) -> dict:
    from backtest.market_replay import run_replay
    matrix: dict[str, dict[str, float]] = {}
    for name, ov in candidates.items():
        r = await run_replay(lambda: make_settings(market, ov), ds, days, progress=lambda *_: None)
        matrix[name] = {d["day"]: d["net_pct"] for d in r["per_day"]}
        progress(f"{name}: {r['net_pct']*100:+.2f}% ({r['trades']}회)")
    return matrix


def write_active(market: str, pick: str | None, score: float, lookback: int, for_day: str, lane: str = "",
                 extra: dict | None = None) -> Path:
    path = DATA_DIR / f"active_params_{market.lower()}{'_' + lane if lane else ''}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    from backtest.auto_tune import mver
    body = {"market": market, "for_day": for_day, "generated_at": datetime.now().isoformat(timespec="seconds"),
            "matrix_v": mver(market),           # 어떤 비교 방식으로 정했는지 (방식이 바뀌면 다시 계산)
            "lookback_days": lookback, "pick": pick, "score": score,
            "trade": pick is not None, "params": candidates(market, lane).get(pick, {}) if pick else {}, **(extra or {})}
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


async def main_async(args) -> None:
    from backtest.toss_dataset import build_from_toss
    market = args.market.upper()
    base = load_settings("paper", market=market)
    ds = await build_from_toss(base, market, args.days, progress=print)
    days = ds.days()
    matrix = await build_matrix(ds, market, days, candidates(market))
    keys = [d.isoformat() for d in days]
    wf = walk_forward(matrix, keys, args.lookback, args.metric)
    summ = summarize(wf)
    print(f"\n워크포워드 성적 ({summ['days']}일, 거래한 날 {summ['traded_days']}일): "
          f"{summ['total']*100:+.2f}%  최대낙폭 {summ['mdd']*100:.2f}%")
    # 다음 거래일용 선택 (오늘까지의 마지막 lookback 일)
    nxt = walk_forward(matrix, keys + ["next"], args.lookback, args.metric)[-1]
    path = write_active(market, nxt.pick, nxt.score, args.lookback, "next")
    print(f"다음 거래일 설정: {nxt.pick or '관망(최근 성적이 모두 기준 미달)'} → {path}")


def main() -> None:
    ap = argparse.ArgumentParser(description="워크포워드 자동 재선택")
    ap.add_argument("--market", choices=["kr", "us"], default="kr")
    ap.add_argument("--days", type=int, default=25, help="받을 과거 거래일 수")
    ap.add_argument("--lookback", type=int, default=10)
    ap.add_argument("--metric", choices=["sum", "sharpe", "worst_ok"], default="sharpe")
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
