"""조합 탐색 (12-09 '경우의 수를 찾을 수 있을 만큼 찾아'): 장이 끝난 뒤 PC 가 쉬는 동안 매매법 조합을 하나씩
리플레이로 시험해 기본보다 나은 조합을 찾는다. 찾은 조합도 바로 쓰지 않고 '앞으로 검증'을 통과해야 자동 판단 후보가 된다.

바꿔 보는 것 (space): 감시 조건(거래량·등락률·거래대금), 진입 방식(고점 돌파·돌파+VWAP 회복·VWAP 회복·눌림 재돌파·
시초 돌파), 진입 세부(몇 봉 고점·신호봉 거래량·VWAP 이격·양봉 몸통·종목당 횟수·변동폭 필터·눌림 세부), 시간대,
손절 방식·폭, 파는 법(목표·트레일링·타임컷·단계별 청산·EMA9/VWAP 이탈·최대 보유 시간), 종목 수·하루 손실 한도,
시장 필터·인버스.

순서: ① 지금 쓰는 전략에서 값 하나씩만 바꾼 것 전부 (어느 값이 중요한지 · 감도)
      ② 무작위 조합  ③ 잘 나온 조합 주변 (값 1~2개 바꿈)
빨리 거르기: 최근 10거래일을 먼저 돌려 기본보다 못하면 멈춘다 (자동 판단도 최근 10일이 기본보다 못하면 고르지 않으므로
      결론이 같다). 대부분의 조합이 여기서 걸러져 같은 시간에 3~4배 많이 시험한다.
올리기: 전체 기간에서 자동 판단 교체 조건(합계 기본+1%p·앞뒤 절반·최근 10일·신뢰도 80%·자체 이익 신뢰도)을 넘고,
      값 하나만 한 칸 옮긴 이웃 조합들의 60% 이상·중간값도 기본 이상일 때 (한 점만 튀는 '운 좋은 값'이 아니라 평지).
앞으로 검증: 올린 날 뒤로 새 거래일이 5일 이상 쌓이고 그동안 합계가 기본 이상이어야 실제로 고를 수 있다.
      20일이 지나도 기본보다 못하면 내린다. 수백 개를 시험하면 몇 개는 운으로 좋아 보이므로, 고른 뒤 처음 보는 날짜에서
      다시 확인하는 것이 가장 정직한 검증이다.
새 날짜 줄 (12-29): 올릴 자리(3개)가 없어 기다리는 조합도 매일 새 거래일을 계산해 둔다. PC 기록: 12-11 에 올린 세 조합이 12-28 까지
      자리를 차지했는데 시장마다 셋 중 둘 이상이 기본보다 못했고, 뒤에서 국내 16개 · 미국 68개가 검증도 못 받고 기다렸다.
      → 자리가 나면 '과거 우위'가 아니라 새 날짜 성적이 가장 나은 것을 올리고, 올린 지 10일이 됐는데 기본보다 못한 조합은 줄에 더 나은
      것이 있으면 자리를 내준다. 새 날짜 성적으로 골라 올린 것이므로, 올린 뒤에 또 새 거래일 5일을 처음부터 통과해야 쓸 수 있다.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import statistics
import time
from datetime import datetime

import config.settings as _cs
from backtest.replay_worker import ReplayStopped

log = logging.getLogger("explore")

EXPLORE_V = 1
STAGE1 = 10            # 먼저 돌리는 최근 거래일 (= auto_tune.RECENT_DAYS)
MAX_PROMOTED = 3       # 한 시장에 동시에 올려 둘 조합 (매일 새 날짜를 계산하므로 너무 많으면 PC 부담)
FWD_MIN = 5            # 올린 뒤 새 거래일이 이만큼 쌓이고, 그동안 기본 이상이어야 고를 수 있음
FWD_DROP = 20          # 올린 뒤 이만큼 지나도 그동안 기본보다 못하면 내림
FWD_EARLY = 10         # 올린 뒤 이만큼 지났는데 기본보다 못하고, 새 날짜 줄에 통과한 조합이 있으면 자리를 내준다
POOL_MAX = 120         # 새 날짜 줄에 두는 조합 (시장별). 하루 계산 한 번이 4~6초라 120개면 하루 10분 안팎
POOL_MIN_TRADES = 3    # 줄에서 '통과'로 보려면 새 날짜에 이만큼은 거래했어야 (아예 안 사서 안 잃은 것은 우위가 아님)
TWIN_CORR = 0.98       # 날짜별 성적이 이만큼 같이 움직이면 사실상 같은 조합 → 자리 하나만
SEEN_DAYS = 45         # 기록에서 밀려난 조합도 이 기간 안에는 다시 시험하지 않는다
NB_MAX = 6             # 이웃(값 하나만 한 칸 옮긴 조합) 확인 수
NB_MIN = 4
NB_SHARE = 0.6
RUN_MAX = 30           # 한 번에 시험하는 조합 (그 뒤 다른 계산에 자리 양보, 10분 뒤 이어서)
DAY_MAX = 150          # 하루 최대 (시장별)
KEEP = 800             # 기록 보관 조합 수 (오래된 탈락부터 지움)
MIN_FREE_GB = 3.0      # PC 남은 메모리가 이보다 적으면 쉼 (영상 작업 등과 겹칠 때)
MAX_MEM_LOAD = 85      # 메모리 사용률(%)이 이보다 높으면 쉼
READY_FREE_GB = 0.8    # 본 계산의 시세 묶음을 이어 쓸 때: 남은 메모리가 이보다 적으면 쉼 (PC 가 디스크로 밀려나기 직전)


class Stop(Exception):
    """탐색을 멈춰야 할 때 (장 시작·다른 계산 대기·메모리 부족). 하던 조합은 버리고 다음에 다시."""


# ---------------------------------------------------------------------------------------------- 파일
def _dir():
    return _cs.DATA_DIR


def path_for(market: str):
    return _dir() / f"wf_explore_{market.lower()}.json"


def _empty(market: str) -> dict:
    return {"v": EXPLORE_V, "mv": 0, "pen": 0, "market": market, "combos": {}, "promoted": {}, "queue": [],
            "events": [], "anchor": "", "status": "", "retest": [], "seen": {}}


def load(market: str) -> dict:
    try:
        b = json.loads(path_for(market).read_text(encoding="utf-8"))
        if isinstance(b, dict) and b.get("v") == EXPLORE_V:
            base = _empty(market)
            base.update(b)
            return base
    except (OSError, ValueError):
        pass
    return _empty(market)


_PEEK: dict[str, tuple[float, dict]] = {}


def peek(market: str) -> dict:
    """읽기 전용 (이름표·후보 목록처럼 자주 부르는 곳). 파일이 바뀌었을 때만 다시 읽는다. 고치지 말 것."""
    p = path_for(market)
    try:
        mt = p.stat().st_mtime
    except OSError:
        return _empty(market)
    hit = _PEEK.get(str(p))
    if hit and hit[0] == mt:
        return hit[1]
    b = load(market)
    _PEEK[str(p)] = (mt, b)
    return b


def rows(market: str, pen: int, mv: int) -> dict[str, tuple[dict, dict]]:
    """올린 조합의 탐색 때 성적 (본 성적표에 없으면 그대로 옮겨 다시 계산하지 않게). 체결 보정·계산 방식이 같을 때만."""
    b = peek(market)
    if b.get("pen", 0) != pen or b.get("mv") != mv:
        return {}
    return {k: (_full_row(b["combos"][k]), {**b["combos"][k].get("tr", {}), **b["combos"][k].get("ftr", {})})
            for k in b.get("promoted", {}) if k in b.get("combos", {})}


def _full_row(c: dict) -> dict:
    """탐색 때 계산한 날 + 새 날짜 줄에서 계산한 날."""
    return {**c.get("row", {}), **c.get("frow", {})}


def inject(tuner) -> list[str]:
    """본 성적표(wf_matrix)에 올린 조합의 줄이 없으면 탐색 때 계산한 것을 넣는다 (같은 체결 보정·계산 방식일 때만)."""
    from backtest.auto_tune import mver
    body = tuner._read()
    b = load(tuner.market)
    if (not body or body.get("v") != mver(tuner.market) or b.get("mv") != body.get("v")
            or b.get("pen", 0) != body.get("penalty", 0)):
        return []
    mat, det = body.get("matrix", {}), body.get("detail", {})
    added = []
    for k in b.get("promoted", {}):
        c = b["combos"].get(k)
        if c is None or k in mat or not c.get("row"):
            continue
        row, tr = _full_row(c), {**c.get("tr", {}), **c.get("ftr", {})}
        mat[k] = row
        det[k] = {d: {"trades": tr.get(d, 0), "slip": None} for d in row}
        added.append(k)
    if added:
        tuner.save(mat, det, body.get("penalty", 0))
    return added


def save(market: str, body: dict) -> None:
    c = body.get("combos", {})
    if len(c) > KEEP:
        # 10일에서 걸러진 것 → 전체 기간에서 못한 것 순으로 지운다 (올린 조합·이웃 확인 중·새 날짜 줄·지금 감도 표는 남김).
        # 12-29 PC 기록: 미국이 800개에 닿은 뒤 '오래된 것부터' 지우자, 12-11 에 맨 처음 시험한 감도 조합이 '안 해 본 것'이 되어
        # 12-28~29 에 32개를 다시 시험했다 (감도는 늘 맨 앞 순서라, 기록에 있으면 다시 나올 수 없다)
        # → 지운 조합의 이름과 때를 'seen' 에 남겨 SEEN_DAYS 동안 다시 고르지 않는다
        keep = set(body.get("promoted", {})) | {k for k, v in c.items() if v.get("st") in ("nb", "wait")}
        keep |= {x for v in c.values() if v.get("st") == "nb" for x in v.get("nbs") or []}
        keep |= {k for k, v in c.items() if v.get("anchor") and v.get("anchor") == body.get("anchor")}

        def order(k: str) -> tuple:
            v = c[k]
            early = v.get("st") in ("r10", "error", "dup")
            return (0 if early else 1, v.get("t", 0) if early else (v.get("gap") if v.get("gap") is not None else -9.0))
        seen = body.setdefault("seen", {})
        for k in sorted((k for k in c if k not in keep), key=order)[:len(c) - KEEP]:
            seen[k] = int(c.pop(k).get("t", 0) or 0)
        cut = time.time() - SEEN_DAYS * 86400
        body["seen"] = {k: t for k, t in seen.items() if t >= cut}
    p = path_for(market)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def _event(body: dict, text: str) -> None:
    body.setdefault("events", []).append({"t": int(time.time()), "text": text})
    body["events"] = body["events"][-40:]
    log.info("조합 탐색 %s: %s", body.get("market", ""), text)


# ---------------------------------------------------------------------------------------------- 탐색 공간
def _pct(v: float) -> str:
    return f"{v * 100:g}%"


def _windows(market: str) -> list[tuple[str, list]]:
    if market == "KR":
        return [("종일", []), ("오전만", [["09:05", "11:30"]]), ("개장 1시간", [["09:05", "10:15"]]),
                ("오후만", [["13:00", "15:00"]]), ("점심 뺌", [["09:05", "11:30"], ["13:00", "15:00"]])]
    return [("종일", []), ("오전만", [["09:35", "12:00"]]), ("개장 1시간", [["09:35", "10:45"]]),
            ("오후만", [["13:00", "15:30"]]), ("점심 뺌", [["09:35", "12:00"], ["13:30", "15:30"]])]


MOM, PB, ORB = ("mom",), ("pb",), ("orb",)
ALL = MOM + PB + ORB


def _f(fid: str, name: str, levels: list, fams=ALL, when=None, kind: str = "cat") -> dict:
    """levels: [(짧은 설명, {설정키: 값})]. kind=num 이면 순서가 있어 '한 칸 옆'이 이웃."""
    return {"id": fid, "name": name, "levels": levels, "fams": fams, "when": when, "kind": kind}


def _num(fid: str, name: str, key: str, values: list, fmt, fams=ALL, when=None, default=None) -> dict:
    vals = sorted(set(list(values) + ([default] if default is not None else [])))
    return _f(fid, name, [(fmt(v), {key: v}) for v in vals], fams, when, "num")


def _classic(s) -> bool:
    return s.risk.exit_mode == "classic"


def _staged(s) -> bool:
    return s.risk.exit_mode == "staged"


def _regime_on(s) -> bool:
    return bool(s.regime.enabled)


_SPACE: dict[str, list] = {}


def space(market: str) -> list[dict]:
    if market in _SPACE:
        return _SPACE[market]
    from backtest.walkforward import make_settings
    d = make_settings(market, {})
    kr = market == "KR"
    amt = float(d.scanner.min_trading_amount)
    money = (lambda v: f"거래대금 {v / 1e8:g}억+") if kr else (lambda v: f"거래대금 ${v / 1e6:g}M+")
    F = [
        _f("fam", "진입 방식", [("고점 돌파", {"strategy.name": "momentum_breakout", "strategy.mode": "breakout"}),
                              ("돌파+VWAP 회복", {"strategy.name": "momentum_breakout", "strategy.mode": "both"}),
                              ("VWAP 회복", {"strategy.name": "momentum_breakout", "strategy.mode": "vwap_reclaim"}),
                              ("눌림 재돌파", {"strategy.name": "pullback"}),
                              ("시초 돌파", {"strategy.name": "orb"})]),
        # 감시 조건
        _num("rvol", "거래량(평소 대비)", "scanner.min_rvol", [1.5, 2.0, 2.5, 3.0, 4.0], lambda v: f"거래량 {v:g}배",
             default=d.scanner.min_rvol),
        _num("chmin", "등락률 하한", "scanner.change_min", [0.01, 0.02, 0.03, 0.05], lambda v: f"등락 {_pct(v)}부터",
             default=d.scanner.change_min),
        _num("chmax", "등락률 상한", "scanner.change_max", [0.12, 0.16, 0.20, 0.29], lambda v: f"등락 {_pct(v)}까지",
             default=d.scanner.change_max),
        _num("amt", "거래대금 하한", "scanner.min_trading_amount",
             [amt * 0.4, amt, amt * 2, amt * 4] if kr else [amt * 0.5, amt, amt * 2, amt * 4],
             money, default=amt),
        *([_num("gcap", "시초 갭 상한", "strategy.max_gap_pct", [0.0, 0.01, 0.02, 0.04, 1.0],
                lambda v: "갭 제한 없음" if v >= 1 else "보합·하락 출발만" if v <= 0 else f"갭 +{_pct(v)} 이하", MOM + PB, default=1.0)] if kr else []),
        # 돌파형 진입 세부
        _num("lb", "몇 봉 고점", "strategy.breakout_lookback", [3, 5, 8, 10, 15], lambda v: f"{v}봉 고점",
             MOM, default=d.strategy.breakout_lookback),
        _num("vm", "신호봉 거래량", "strategy.vol_mult", [1.5, 2.0, 3.0, 4.0, 6.0], lambda v: f"신호봉 {v:g}배",
             MOM, default=d.strategy.vol_mult),
        _num("ext", "VWAP 이격 상한", "strategy.max_vwap_extension", [0.01, 0.015, 0.02, 0.03, 0.05],
             lambda v: f"VWAP +{_pct(v)}까지", MOM + PB, default=d.strategy.max_vwap_extension),
        _num("body", "양봉 몸통", "strategy.min_body_ratio", [0.3, 0.5, 0.7], lambda v: f"몸통 {v:g}",
             MOM, default=d.strategy.min_body_ratio),
        _num("ent", "종목당 매수 횟수", "strategy.max_entries_per_symbol", [1, 2, 3], lambda v: f"종목당 {v}번",
             MOM + PB, default=d.strategy.max_entries_per_symbol),
        _num("cost", "변동폭/비용", "strategy.min_atr_cost_mult", [0.0, 1.5, 2.0, 3.0],
             lambda v: "변동폭 필터 끔" if not v else f"변동폭 비용 {v:g}배", MOM, default=d.strategy.min_atr_cost_mult),
        # 눌림 재돌파 세부
        _num("ref", "1차 돌파 기준", "strategy.ref_high_lookback", [10, 15, 30], lambda v: f"1차 {v}봉", PB),
        _num("pbm", "최대 눌림", "strategy.max_pullback_pct", [0.01, 0.015, 0.025], lambda v: f"눌림 {_pct(v)}까지", PB),
        _num("touch", "VWAP·EMA 근접", "strategy.pullback_touch_pct", [0.002, 0.004, 0.008],
             lambda v: f"근접 {_pct(v)}", PB),
        _num("pto", "패턴 유효", "strategy.pattern_timeout_min", [10.0, 20.0, 40.0], lambda v: f"패턴 {v:g}분", PB),
        _num("spk", "재돌파 거래량", "strategy.volume_spike_ratio", [1.2, 1.5, 2.0], lambda v: f"재돌파 {v:g}배", PB),
        _f("ema", "EMA 정배열", [("정배열 필요", {"strategy.require_ema_trend": True}),
                               ("정배열 무관", {"strategy.require_ema_trend": False})], PB),
        _f("rank", "거래대금 순위", [("상위 5", {"strategy.max_turnover_rank": 5}), ("상위 10", {"strategy.max_turnover_rank": 10}),
                                  ("순위 무관", {"strategy.max_turnover_rank": 0})], PB),
        # 시초 돌파 세부
        _num("orbm", "시초 구간", "strategy.orb_minutes", [5, 15, 30], lambda v: f"시초 {v}분", ORB),
        _num("orba", "시초 손절", "risk.orb_atr_frac", [0.05, 0.1, 0.2], lambda v: f"손절 일봉ATR×{v:g}", ORB),
        # 시간대
        _f("win", "시간대", [(k, {"strategy.trading_windows": v}) for k, v in _windows(market)], MOM + PB),
        # 손절
        _f("stopm", "손절 방식", [("손절 고정·스윙", {"risk.stop_mode": "fixed_or_swing"}), ("손절 ATR", {"risk.stop_mode": "atr"}),
                               ("손절 스윙저점", {"risk.stop_mode": "swing"}), ("손절 고정%", {"risk.stop_mode": "fixed"})], MOM + PB),
        _num("sl", "손절 폭", "risk.stop_loss_pct", [0.008, 0.012, 0.018], lambda v: f"손절 {_pct(v)}", MOM + PB,
             default=d.risk.stop_loss_pct),
        _num("msa", "최소 손절", "risk.min_stop_atr", [0.0, 1.0, 1.5],
             lambda v: "최소 손절 없음" if not v else f"최소 손절 ATR×{v:g}", MOM + PB, default=d.risk.min_stop_atr),
        # 파는 법
        _f("exit", "파는 법", [("목표·트레일링", {"risk.exit_mode": "classic"}), ("단계별 청산", {"risk.exit_mode": "staged"})],
           MOM + PB),
        _num("tp", "목표 수익", "risk.take_profit_pct", [0.015, 0.02, 0.03, 0.05], lambda v: f"목표 +{_pct(v)}", MOM + PB,
             _classic, default=d.risk.take_profit_pct),
        _num("ptr", "목표 때 파는 비율", "risk.partial_take_ratio", [0.3, 0.5, 1.0], lambda v: f"목표 때 {v:.0%} 매도",
             MOM + PB, _classic, default=d.risk.partial_take_ratio),
        _num("ta", "트레일링 시작", "risk.trail_activate_pct", [0.006, 0.01, 0.015], lambda v: f"트레일 +{_pct(v)}부터",
             MOM + PB, _classic, default=d.risk.trail_activate_pct),
        _num("tr", "트레일링 폭", "risk.trail_pct", [0.005, 0.008, 0.012, 0.016], lambda v: f"트레일 {_pct(v)}",
             MOM + PB, _classic, default=d.risk.trail_pct),
        _num("tc", "타임컷", "risk.time_cut_min", [3.0, 4.0, 8.0, 15.0], lambda v: f"타임컷 {v:g}분", MOM + PB, _classic,
             default=d.risk.time_cut_min),
        _num("ftr", "1차 목표", "risk.first_tp_r", [0.0, 1.0, 1.5, 2.0],
             lambda v: "1차 목표 +1.5%" if not v else f"1차 목표 {v:g}R", MOM + PB, _staged, default=d.risk.first_tp_r),
        _num("fts", "1차 때 파는 비율", "risk.first_tp_sell_ratio", [0.3, 0.5, 0.7], lambda v: f"1차 때 {v:.0%} 매도",
             MOM + PB, _staged, default=d.risk.first_tp_sell_ratio),
        _num("tmd", "트레일 최소 폭", "risk.trailing_min_drop_pct", [0.005, 0.008, 0.012, 0.016],
             lambda v: f"트레일 최소 {_pct(v)}", MOM + PB, _staged, default=d.risk.trailing_min_drop_pct),
        _num("tam", "트레일 ATR", "risk.trailing_atr_multiplier", [1.0, 1.5, 2.0, 3.0], lambda v: f"트레일 ATR×{v:g}",
             MOM + PB, _staged, default=d.risk.trailing_atr_multiplier),
        _num("itc", "초기 타임컷", "risk.initial_time_cut_sec", [120.0, 240.0, 480.0, 99999.0],
             lambda v: "초기 타임컷 없음" if v >= 99999 else f"초기 타임컷 {v / 60:g}분", MOM + PB, _staged,
             default=d.risk.initial_time_cut_sec),
        _f("ema9x", "EMA9 이탈 청산", [("EMA9 이탈 무시", {"risk.exit_on_ema9": False}),
                                    ("EMA9 이탈 청산", {"risk.exit_on_ema9": True})], MOM + PB, _staged),
        _f("vwx", "VWAP 이탈 청산", [("VWAP 이탈 무시", {"risk.exit_below_vwap": False}),
                                  ("VWAP 이탈 청산", {"risk.exit_below_vwap": True})], MOM + PB),
        _num("mh", "최대 보유", "risk.max_hold_min", [0, 20, 45, 90],
             lambda v: "보유 시간 제한 없음" if not v else f"최대 {v}분 보유", MOM + PB),
        # 자금
        _f("pos", "동시 보유", [("1종목 80%", {"risk.max_positions": 1, "risk.max_weight": 0.8}),
                              ("2종목 40%", {"risk.max_positions": 2, "risk.max_weight": 0.4}),
                              ("3종목 30%", {"risk.max_positions": 3, "risk.max_weight": 0.3})], kind="num"),
        _num("dll", "하루 손실 한도", "risk.daily_loss_limit", [0.015, 0.025, 0.04], lambda v: f"손실 한도 -{_pct(v)}",
             default=d.risk.daily_loss_limit),
        # 시장 필터
        _f("rg", "시장 필터", [("시장 필터 켬", {"regime.enabled": True}), ("시장 필터 끔", {"regime.enabled": False})]),
        _num("idl", "지수 급락 잠금", "regime.index_drop_lock", [-0.025, -0.015, -0.01], lambda v: f"지수 {_pct(v)} 잠금",
             when=_regime_on, default=d.regime.index_drop_lock),
        _num("bmb", "20이평 아래 봉", "regime.below_ma_bars", [3, 6, 10], lambda v: f"20이평 아래 {v}봉 잠금",
             when=_regime_on, default=d.regime.below_ma_bars),
        _num("mls", "잠금 유지", "regime.min_lock_s", [0, 180, 600], lambda v: "잠금 바로 풀림" if not v else f"잠금 {v // 60}분 유지",
             when=_regime_on),
    ]
    if kr:
        F.append(_f("inv", "하락장 인버스", [("인버스 씀", {"regime.inverse_symbols": list(d.regime.inverse_symbols)}),
                                         ("인버스 안 씀", {"regime.inverse_symbols": []})], when=_regime_on))
    _SPACE[market] = F
    return F


# ---------------------------------------------------------------------------------------------- 조합 다루기
def _settings(market: str, ov: dict):
    from backtest.walkforward import make_settings
    return make_settings(market, ov)


def _fam(s) -> str:
    return {"pullback": "pb", "orb": "orb"}.get(s.strategy.name, "mom")


def _same(a, b) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        try:
            return abs(float(a) - float(b)) < 1e-9
        except (TypeError, ValueError):
            return False
    if isinstance(a, (list, tuple)) or isinstance(b, (list, tuple)):
        return json.dumps(a) == json.dumps(b)
    return a == b


def _get(s, key: str):
    sec, attr = key.split(".")
    return getattr(getattr(s, sec), attr)


def level_of(s, f: dict) -> int | None:
    for i, (_lb, ov) in enumerate(f["levels"]):
        if all(_same(_get(s, k), v) for k, v in ov.items()):
            return i
    return None


def relevant(s, f: dict) -> bool:
    return _fam(s) in f["fams"] and (f["when"] is None or bool(f["when"](s)))


def canon(market: str, ov: dict) -> tuple[str, dict]:
    """같은 설정이면 같은 이름: 그 진입 방식의 기본값과 같은 값은 지우고 정렬해 해시."""
    fam = ov.get("strategy.name")
    ref = _settings(market, {"strategy.name": fam} if fam else {})
    out = {}
    for k, v in sorted(ov.items()):
        if k == "strategy.name" and fam == "momentum_breakout":
            continue
        if k != "strategy.name" and _same(_get(ref, k), v):
            continue
        out[k] = round(v, 6) if isinstance(v, float) else v
    raw = json.dumps(out, sort_keys=True, ensure_ascii=False)
    return "ex_" + hashlib.sha1(f"{market}|{raw}".encode()).hexdigest()[:8], out


def _family_base(market: str, ov: dict):
    """비교 기준: 그 진입 방식의 기본 설정 (눌림 재돌파면 눌림 재돌파 기본값과 비교)."""
    fam = ov.get("strategy.name")
    return _settings(market, {"strategy.name": fam} if fam else {})


def describe(market: str, ov: dict) -> str:
    """그 진입 방식의 기본값과 다른 것만 짧게: '거래량 2배 · 단계별 청산 · 오전만'."""
    s = _settings(market, ov)
    d = _family_base(market, ov)
    parts = []
    for f in space(market):
        if not relevant(s, f):
            continue
        i = level_of(s, f)
        if i is None:
            continue
        j = level_of(d, f)                 # 기본에서 안 쓰는 값(예: 일반 청산의 단계별 청산 값)도 기본값과 비교
        if f["id"] == "fam":
            if i != 0:
                parts.append(f["levels"][i][0])
            continue
        if i != j:
            parts.append(f["levels"][i][0])
    return " · ".join(parts) or "기본과 같음"


def neighbors(market: str, ov: dict) -> list[dict]:
    """값 하나만 한 칸 옮긴 조합 (순서가 있는 값만). 이 조합이 기본과 다른 값부터."""
    s = _settings(market, ov)
    d = _family_base(market, ov)
    changed, rest = [], []
    for f in space(market):
        if f["kind"] != "num" or not relevant(s, f):
            continue
        i = level_of(s, f)
        if i is None:
            continue
        side = [j for j in (i - 1, i + 1) if 0 <= j < len(f["levels"])]
        lst = changed if level_of(d, f) != i else rest
        lst += [{**ov, **f["levels"][j][1]} for j in side]
    out, seen = [], {canon(market, ov)[0]}
    for c in changed + rest:
        k = canon(market, c)[0]
        if k not in seen:
            seen.add(k)
            out.append(c)
        if len(out) >= NB_MAX:
            break
    return out


def _random_combo(market: str, rng: random.Random) -> dict:
    fam = rng.choices(["mom", "pb", "orb"], weights=[0.6, 0.3, 0.1])[0]
    fs = space(market)
    ff = fs[0]
    if fam == "mom":
        ov = dict(rng.choice(ff["levels"][:3])[1])
    else:
        ov = dict(ff["levels"][3 if fam == "pb" else 4][1])
    for f in fs[1:]:
        s = _settings(market, ov)
        if not relevant(s, f) or rng.random() > 0.3:
            continue
        cur = level_of(s, f)
        opts = [i for i in range(len(f["levels"])) if i != cur]
        if opts:
            ov.update(f["levels"][rng.choice(opts)][1])
    return ov


def _mutate(market: str, ov: dict, rng: random.Random) -> dict:
    out = dict(ov)
    for _ in range(rng.choice([1, 1, 2])):
        s = _settings(market, out)
        fs = [f for f in space(market)[1:] if relevant(s, f)]
        if not fs:
            break
        f = rng.choice(fs)
        cur = level_of(s, f)
        if f["kind"] == "num" and cur is not None and rng.random() < 0.7:
            opts = [j for j in (cur - 1, cur + 1) if 0 <= j < len(f["levels"])]
        else:
            opts = [i for i in range(len(f["levels"])) if i != cur]
        if opts:
            out.update(f["levels"][rng.choice(opts)][1])
    return out


def anchor(market: str) -> tuple[str, dict]:
    """감도(값 하나씩 바꿔 보기)의 출발점: 지금 쓰는 전략 (관망이면 기본)."""
    from backtest.walkforward import candidates
    try:
        pick = json.loads((_dir() / f"active_params_{market.lower()}.json").read_text(encoding="utf-8")).get("pick")
    except (OSError, ValueError):
        pick = None
    cands = candidates(market)
    if pick and pick in cands:
        return pick, dict(cands[pick])
    return "mom_base", {}


def _sweep(market: str, ov: dict) -> list[dict]:
    s = _settings(market, ov)
    out = []
    for f in space(market):
        if not relevant(s, f):
            continue
        cur = level_of(s, f)
        for i, (_lb, lov) in enumerate(f["levels"]):
            if i != cur:
                out.append({**ov, **lov})
    return out


def coverage(market: str, combos: dict) -> dict[str, list[int]]:
    """값별로 몇 번 시험됐나 (그 값이 실제로 쓰인 조합만 셈). 안 해 본 값을 먼저 고르는 데 씀."""
    fs = space(market)
    cov = {f["id"]: [0] * len(f["levels"]) for f in fs}
    for c in combos.values():
        if c.get("st") == "error":
            continue
        try:
            st = _settings(market, c.get("ov", {}))
        except Exception:  # noqa: BLE001 — 옛 설정 키가 섞여 있어도 나머지는 셈
            continue
        for f in fs:
            if relevant(st, f):
                i = level_of(st, f)
                if i is not None:
                    cov[f["id"]][i] += 1
    return cov


def _family_starts(market: str) -> list[tuple[str, dict]]:
    """진입 방식마다 그 방식의 기본 설정 (지금 쓰는 전략과 다른 방식도 한 번씩 감도를 봄)."""
    return [(lb, dict(ov)) for lb, ov in space(market)[0]["levels"]]


def _novel_combo(market: str, rng: random.Random, cov: dict[str, list[int]]) -> dict | None:
    """가장 덜 시험된 값 하나를 고정하고 (그 값이 쓰이는 진입 방식에서) 나머지는 무작위로."""
    fs = space(market)
    pairs = [(n, f, i) for f in fs for i, n in enumerate(cov.get(f["id"], []))]
    if not pairs:
        return None
    low = min(n for n, _f2, _i in pairs)
    _n, f, i = rng.choice([p for p in pairs if p[0] == low])
    fam_lv = space(market)[0]["levels"]
    if f["id"] == "fam":
        ov = dict(fam_lv[i][1])
    else:
        idx = {"mom": [0, 1, 2], "pb": [3], "orb": [4]}
        ov = dict(fam_lv[rng.choice([j for fm in f["fams"] for j in idx[fm]])][1])
        if f["when"] is not None and not f["when"](_settings(market, ov)):
            for g in fs[1:]:                       # 조건 값(예: 단계별 청산)이 켜져야 쓰이는 값 → 그 조건부터 켬
                if g is f:
                    continue
                for _lb, lov in g["levels"]:
                    if f["when"](_settings(market, {**ov, **lov})):
                        ov.update(lov)
                        break
                if f["when"](_settings(market, ov)):
                    break
        ov.update(f["levels"][i][1])
    for g in fs[1:]:
        if g is f:
            continue
        st = _settings(market, ov)
        if not relevant(st, g) or rng.random() > 0.2:
            continue
        cur = level_of(st, g)
        opts = [j for j in range(len(g["levels"])) if j != cur]
        if opts:
            ov.update(g["levels"][rng.choice(opts)][1])
    return ov


def next_combo(market: str, body: dict, known: set[str], seed: int | None = None) -> tuple[dict, str, str] | None:
    """다음에 시험할 조합: (설정, 출처, 부모). 이웃 확인 → 다시 확인(계산 방식이 바뀐 뒤) → 감도 → 무작위·주변 순."""
    combos = body["combos"]
    known = known | set(body.get("seen", {}))          # 기록에서 밀려났지만 얼마 전에 시험한 것
    while body.get("queue"):
        q = body["queue"][0]
        k = canon(market, q["ov"])[0]
        if (k in known and k not in body.get("seen", {})) or (k in combos and combos[k].get("st") != "r10"):
            body["queue"].pop(0)                  # 이미 전체 기간 성적이 있음
            continue
        return q["ov"], "nb", q.get("parent", "")   # 처음이거나 최근 10일에서 걸러졌던 것 → 전체 기간으로
    while body.get("retest"):                     # 예전 계산 방식에서 통과했던 조합부터
        q = body["retest"][0]
        k = canon(market, q["ov"])[0]
        if k in known or k in combos:
            body["retest"].pop(0)
            continue
        return q["ov"], "retest", ""
    name, aov = anchor(market)
    for c in _sweep(market, aov):
        k = canon(market, c)[0]
        if k not in combos and k not in known:
            return c, f"sweep:{name}", name
    rng = random.Random(seed if seed is not None else time.time_ns())
    fams = _family_starts(market)                 # 12-09: 다른 진입 방식(눌림·시초 돌파·VWAP 회복…)도 기본값 주변을 한 번씩
    for lb, fov in fams:                          # 방식별 기본 설정 자체가 먼저
        k = canon(market, fov)[0]
        if k not in combos and k not in known:
            return fov, f"fam:{lb}", ""
    if rng.random() < 0.5:                        # 나머지 절반은 아래 '안 해 본 값'·주변 탐색과 번갈아
        left = []
        for lb, fov in fams:
            todo = [c for c in _sweep(market, fov) if (k := canon(market, c)[0]) not in combos and k not in known]
            if todo:
                left.append((len(todo), lb, todo[0]))
        if left:                                  # 남은 게 가장 많은 방식부터 → 방식마다 고르게 진행
            _n, lb, c = max(left, key=lambda x: x[0])
            return c, f"fam:{lb}", ""
    tops = top(market, body, n=8)
    cov = coverage(market, combos)
    for _ in range(200):
        r = rng.random()
        if tops and r < 0.4:
            par = rng.choice(tops)
            c, src, parent = _mutate(market, combos[par]["ov"], rng), "mutate", par
        elif r < 0.75:                             # 안 해 본 값 먼저 (값마다 시험 횟수가 고르게)
            c, src, parent = _novel_combo(market, rng, cov), "novel", ""
            if c is None:
                continue
        else:
            c, src, parent = _random_combo(market, rng), "random", ""
        k = canon(market, c)[0]
        if k not in combos and k not in known:
            return c, src, parent
    return None


# ---------------------------------------------------------------------------------------------- 성적
def _sum(row: dict, keys) -> float:
    return sum(row.get(d, 0.0) for d in keys)


def insample(row: dict, base: dict, keys: list[str]) -> dict:
    """자동 판단 교체 조건과 같은 잣대 (기본 대비)."""
    from backtest.auto_tune import CONF_MIN, CONF_MIN_DAYS, RECENT_DAYS, SWITCH_MARGIN, AutoTuner
    h = len(keys) // 2
    full = all(d in row for d in keys)
    s, b = _sum(row, keys), _sum(base, keys)
    h1, h2 = _sum(row, keys[:h]), _sum(row, keys[h:])
    b1, b2 = _sum(base, keys[:h]), _sum(base, keys[h:])
    r, br = _sum(row, keys[-RECENT_DAYS:]), _sum(base, keys[-RECENT_DAYS:])
    mat = {"mom_base": base, "x": row}
    conf, nd = AutoTuner.confidence(mat, "x", keys) if full else (0.0, 0)
    sc, na = AutoTuner.self_confidence(mat, "x", keys) if full else (0.0, 0)
    ok = (full and s > 0 and s >= b + SWITCH_MARGIN and h1 >= b1 and h2 >= b2 and r >= br - 1e-12
          and conf >= CONF_MIN and nd >= CONF_MIN_DAYS and sc >= CONF_MIN and na >= CONF_MIN_DAYS)
    return {"ok": ok, "full": full, "sum": s, "base": b, "h1": h1, "h2": h2, "b1": b1, "b2": b2, "r": r, "br": br,
            "conf": conf, "nd": nd, "sc": sc, "na": na}


def top(market: str, body: dict, n: int = 5) -> list[str]:
    """전체 기간을 다 돌린 조합 중 기본 대비 가장 나은 것 (같은 날짜끼리)."""
    rows = [(k, c) for k, c in body["combos"].items() if c.get("st") not in ("r10", "run", "error") and c.get("gap") is not None]
    rows.sort(key=lambda kc: -kc[1]["gap"])
    return [k for k, c in rows[:n] if c["gap"] > 0]


# ---------------------------------------------------------------------------------------------- 올린 조합
def active(market: str) -> dict[str, dict]:
    """자동 판단 후보에 넣을 '올린 조합' (앞으로 검증 중인 것 포함 · 고를 수 있는지는 forward 가 정함)."""
    try:
        b = peek(market)
    except Exception:  # noqa: BLE001
        return {}
    return {k: dict(v["ov"]) for k, v in b.get("promoted", {}).items() if isinstance(v.get("ov"), dict)}


def labels(market: str) -> dict[str, str]:
    b = peek(market)
    out = {k: f"탐색: {v.get('label') or k}" for k, v in b.get("combos", {}).items() if v.get("label")}
    out.update({k: f"탐색: {v.get('label') or k}" for k, v in b.get("promoted", {}).items()})
    return out


def forward(market: str, k: str, mat: dict, keys: list[str]) -> dict:
    """올린 날 뒤 새 거래일 성적 vs 기본. ok 면 자동 판단이 고를 수 있다."""
    info = peek(market).get("promoted", {}).get(k)
    if not info:
        return {"ok": False, "n": 0, "since": "", "sum": 0.0, "base": 0.0}
    since = info.get("since", "")
    fwd = [d for d in keys if d > since and d in mat.get(k, {})]
    fs = _sum(mat.get(k, {}), fwd)
    bs = _sum(mat.get("mom_base", {}), fwd)
    return {"ok": len(fwd) >= FWD_MIN and fs >= bs - 1e-12, "n": len(fwd), "since": since, "sum": fs, "base": bs}


def _since(c: dict) -> str:
    """이 조합을 고르는 데 쓴 마지막 날짜. 그 뒤의 날이 '처음 보는 날짜'다."""
    return c.get("last") or max(c.get("row") or {"": 0})


def pool_forward(c: dict, base: dict, keys: list[str]) -> dict:
    """새 날짜 줄에 있는 조합의 '처음 보는 날짜' 성적 vs 같은 날 기본."""
    row, since = c.get("frow", {}), _since(c)
    days = [d for d in keys if d > since]
    got = [d for d in days if d in row]
    fs, bs = _sum(row, got), _sum(base, got)
    tr = sum(c.get("ftr", {}).get(d, 0) for d in got)
    return {"n": len(got), "sum": fs, "base": bs, "trades": tr, "since": since,
            "ok": len(got) == len(days) and len(got) >= FWD_MIN and tr >= POOL_MIN_TRADES and fs > bs}


def pool_todo(body: dict, keys: list[str]) -> list[tuple[str, list[str]]]:
    """새 날짜 줄에서 아직 계산하지 않은 (조합, 날짜들). 과거 우위가 큰 것부터."""
    out = []
    for k, c in body["combos"].items():
        if c.get("st") == "wait":
            todo = [d for d in keys if d > _since(c) and d not in c.get("frow", {})]
            if todo:
                out.append((k, todo))
    out.sort(key=lambda x: -(body["combos"][x[0]].get("gap") or 0))
    return out


def wants(market: str) -> bool:
    """오늘 탐색할 것이 남았나: 하루 몫이 남았거나, 새 날짜 줄에 조합이 있거나 (줄은 하루 몫과 상관없이 매일 계산)."""
    b = load(market)
    return done_today(market, b) < DAY_MAX or any(c.get("st") == "wait" for c in b["combos"].values())


def _corr(a: dict, b: dict) -> float:
    ds = [d for d in a if d in b]
    if len(ds) < 8:
        return 0.0
    x, y = [a[d] for d in ds], [b[d] for d in ds]
    mx, my = sum(x) / len(x), sum(y) / len(y)
    vx, vy = sum((v - mx) ** 2 for v in x), sum((v - my) ** 2 for v in y)
    if vx <= 0 or vy <= 0:
        return 1.0 if vx == vy == 0 else 0.0
    return sum((p - mx) * (q - my) for p, q in zip(x, y)) / (vx * vy) ** 0.5


def _twin_of(body: dict, k: str, others) -> str | None:
    """날짜별 성적이 사실상 같은 조합 (값만 다르고 매매는 같음: 예 '손실 한도 -1.5%'가 한 번도 걸리지 않은 경우)."""
    row = _full_row(body["combos"][k])
    for o in others:
        c = body["combos"].get(o)
        if o != k and c is not None and _corr(row, _full_row(c)) >= TWIN_CORR:
            return o
    return None


def maintain(market: str, mat: dict, keys: list[str]) -> list[str]:
    """매일 자동 판단 뒤: 앞으로 검증에 실패한 조합은 내리고, 빈자리에 기다리던 조합을 올린다."""
    body = load(market)
    if not body.get("promoted") and not any(c.get("st") == "wait" for c in body["combos"].values()):
        return []
    out = _rotate(market, body, mat, keys)
    save(market, body)
    return out


def _rotate(market: str, body: dict, mat: dict, keys: list[str]) -> list[str]:
    """올린 조합 점검 → 자리 비우기 → 새 날짜 줄에서 올리기. 바뀐 일(알림 문구)을 돌려준다."""
    out = []
    base = mat.get("mom_base", {})
    combos = body["combos"]
    ready = {k: f for k, c in combos.items() if c.get("st") == "wait" and (f := pool_forward(c, base, keys))["ok"]}
    for k in list(body.get("promoted", {})):
        info = body["promoted"][k]
        since = info.get("since", "")
        fwd = [d for d in keys if d > since and d in mat.get(k, {})]
        f = {"n": len(fwd), "sum": _sum(mat.get(k, {}), fwd), "base": _sum(base, fwd)}
        f["ok"] = f["n"] >= FWD_MIN and f["sum"] >= f["base"] - 1e-12
        info["fwd"] = dict(f)
        early = f["n"] >= FWD_EARLY and f["sum"] < f["base"] and bool(ready)
        if early or (f["n"] >= FWD_DROP and f["sum"] < f["base"]):
            body["promoted"].pop(k)
            if k in combos:
                combos[k]["st"] = "fwdfail"
            msg = (f"'{info.get('label')}' 내림: 올린 뒤 {f['n']}거래일 {f['sum'] * 100:+.2f}% < 기본 {f['base'] * 100:+.2f}% "
                   "(처음 보는 날짜에서 못 이김)")
            _event(body, msg)
            out.append(msg)
        elif f["ok"] and not info.get("eligible_at"):
            info["eligible_at"] = keys[-1] if keys else ""
            msg = (f"'{info.get('label')}' 앞으로 검증 통과: 올린 뒤 {f['n']}거래일 {f['sum'] * 100:+.2f}% ≥ 기본 "
                   f"{f['base'] * 100:+.2f}% → 자동 판단이 고를 수 있음")
            _event(body, msg)
            out.append(msg)
    for k, c in combos.items():                       # 줄에서도 20거래일 동안 기본을 못 이긴 것은 뺀다
        if c.get("st") == "wait":
            f = pool_forward(c, base, keys)
            c["fwd"] = {x: f[x] for x in ("n", "sum", "base", "trades", "ok")}
            if f["n"] >= FWD_DROP and f["sum"] <= f["base"]:
                c["st"] = "fwdfail"
    over = [k for k, c in combos.items() if c.get("st") == "wait"]
    if len(over) > POOL_MAX:                           # 너무 길어지면 새 날짜 성적(없으면 과거 우위)이 못한 것부터 뺀다
        def worth(k: str) -> tuple:
            f = combos[k].get("fwd") or {}
            return (0, f["sum"] - f["base"]) if f.get("n", 0) >= FWD_MIN else (1, combos[k].get("gap") or 0.0)
        for k in sorted(over, key=worth)[:len(over) - POOL_MAX]:
            combos[k]["st"] = "done"
    _fill_slots(market, body, keys, base)
    return out


def _edge(f: dict) -> float:
    """새 날짜 하루 평균 우위. 날이 적을수록 0 쪽으로 당긴다 (며칠 운으로 1등이 되지 않게)."""
    return (f["sum"] - f["base"]) / (f["n"] + 10)


def _fill_slots(market: str, body: dict, keys: list[str], base: dict) -> None:
    """빈자리: 새 날짜 줄에서 통과한 것 중 가장 나은 것. 통과한 것이 없으면 아직 판정 전인 것 중 과거 우위 1등
    (이미 새 날짜에서 진 것은 올리지 않는다). 사실상 같은 조합은 한 자리만."""
    combos = body["combos"]
    st = {k: pool_forward(c, base, keys) for k, c in combos.items() if c.get("st") == "wait"}
    ready = sorted((k for k, f in st.items() if f["ok"]), key=lambda k: -_edge(st[k]))
    fresh = sorted((k for k, f in st.items() if f["n"] < FWD_MIN), key=lambda k: -(combos[k].get("gap") or 0))
    for k in ready + fresh:
        if len(body.get("promoted", {})) >= MAX_PROMOTED:
            return
        if _twin_of(body, k, body.get("promoted", {})) is None:
            _promote(market, body, k, keys, st[k] if st[k]["ok"] else None)


def _promote(market: str, body: dict, k: str, keys: list[str], pool: dict | None = None) -> None:
    c = body["combos"][k]
    c["st"] = "promoted"
    info = {"ov": c["ov"], "label": c.get("label", ""), "since": keys[-1] if keys else "", "at": int(time.time()),
            "gap": c.get("gap")}
    if pool:
        info["pool"] = {x: pool[x] for x in ("n", "sum", "base", "trades")}
    body.setdefault("promoted", {})[k] = info
    why = (f"기다리는 동안 새 {pool['n']}거래일 {pool['sum'] * 100:+.2f}% > 기본 {pool['base'] * 100:+.2f}%" if pool
           else f"기본보다 {(c.get('gap') or 0) * 100:+.2f}%p, 이웃 조합도 대부분 기본 이상")
    _event(body, f"'{c.get('label')}' 올림: {why} → 앞으로 {FWD_MIN}거래일 새 날짜에서 확인")


def _carry(market: str, old: dict) -> dict:
    """계산 방식·체결 보정이 바뀌어 기록을 새로 시작할 때 가져갈 것: 올린 조합(새 방식으로 본 계산이 다시 계산)과,
    통과해서 기다리던 조합(다시 확인할 목록). '처음 보는 날짜'의 시작은 그대로 둔다 (고를 때 쓴 날은 바뀌지 않으므로)."""
    new = _empty(market)
    for k, v in old.get("promoted", {}).items():
        if isinstance(v.get("ov"), dict):
            new["promoted"][k] = {x: v[x] for x in ("ov", "label", "since", "at", "gap", "pool") if x in v}
            new["combos"][k] = {"ov": v["ov"], "label": v.get("label", ""), "src": "carry", "parent": "", "t": int(v.get("at") or 0),
                                "row": {}, "tr": {}, "st": "promoted", "last": v.get("since", "")}
    wait = sorted((c for c in old.get("combos", {}).values() if c.get("st") == "wait" and c.get("row")),
                  key=lambda c: -(c.get("gap") or 0))
    rows: list[dict] = []
    for c in wait:
        if any(c["row"] == r for r in rows):           # 값만 다르고 매매가 똑같던 것은 하나만
            continue
        rows.append(c["row"])
        new["retest"].append({"ov": c["ov"], "last": _since(c)})
    return new


# ---------------------------------------------------------------------------------------------- 보기
_PROG: dict = {}


def progress(market: str, b: dict) -> dict:
    """탐색 진행률: 값마다 한 번이라도 시험했나 (값 M/N), 진입 방식별 '값 하나씩 바꿔 보기' 진행.
    화면이 몇 초마다 부르므로 조합 수·마지막 시각이 같으면 다시 세지 않는다."""
    combos = b.get("combos", {})
    sig = (market, len(combos), max((c.get("t", 0) for c in combos.values()), default=0))
    if _PROG.get(market, (None,))[0] == sig:
        return _PROG[market][1]
    cov = coverage(market, combos)
    total = sum(len(v) for v in cov.values())
    tried = sum(1 for v in cov.values() for n in v if n > 0)
    names = {f["id"]: f["name"] for f in space(market)}
    left = [names[fid] for fid, v in cov.items() if min(v, default=1) == 0][:6]
    fams = []
    for lb, fov in _family_starts(market):
        same = lambda c, fov=fov: all(c.get(k) == v for k, v in fov.items())   # noqa: E731 — 진입 방식을 바꾼 것은 그 방식 몫이 아님
        items = [fov] + [c for c in _sweep(market, fov) if same(c)]
        keys = {canon(market, c)[0] for c in items}
        fams.append({"label": lb, "done": sum(1 for k in keys if k in combos), "total": len(keys)})
    out = {"values": tried, "values_total": total, "untried": left, "fams": fams}
    _PROG[market] = (sig, out)
    return out


def _lookback_view(market: str) -> dict | None:
    from config.settings import DATA_DIR
    try:
        st = json.loads((DATA_DIR / f"lookback_{market.lower()}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    lb, since = int(st.get("lb", 60)), st.get("since", "")
    ds = [d for d in sorted(st.get("fwd", {})) if since and d >= since]
    mine = sum(st["fwd"][d].get(str(lb), 0.0) for d in ds)
    base = sum(st["fwd"][d].get("60", 0.0) for d in ds)
    return {"lb": lb, "fwd_n": len(ds) if lb != 60 else 0, "mine": mine, "base": base,
            "blocked": sorted(st.get("blocked", {})), "note": st.get("note", "")}


def view(market: str) -> dict:
    b = load(market)
    combos = b["combos"]
    today = datetime.now().strftime("%Y-%m-%d")
    n_today = sum(1 for c in combos.values() if datetime.fromtimestamp(c.get("t", 0)).strftime("%Y-%m-%d") == today)
    full = [c for c in combos.values() if c.get("st") not in ("r10", "run", "error") and c.get("row")]
    passed = [c for c in combos.values() if c.get("st") in ("nb", "wait", "promoted", "spike", "fwdfail", "dup")]
    best = []
    for k in top(market, b, n=5):
        c = combos[k]
        best.append({"key": k, "label": c.get("label", ""), "gap": c.get("gap"), "sum": c.get("sum"), "st": c.get("st"),
                     "conf": c.get("conf")})
    prom = []
    for k, v in b.get("promoted", {}).items():
        fw = v.get("fwd") or {}
        prom.append({"key": k, "label": v.get("label", ""), "since": v.get("since", ""), "gap": v.get("gap"),
                     "fwd_n": fw.get("n", 0), "fwd_sum": fw.get("sum", 0.0), "fwd_base": fw.get("base", 0.0),
                     "ok": bool(fw.get("ok")), "need": FWD_MIN})
    line = [c.get("fwd") or {} for c in combos.values() if c.get("st") == "wait"]
    judged = [f for f in line if f.get("n", 0) >= FWD_MIN]
    pool = {"n": len(line), "judged": len(judged), "ok": sum(1 for f in judged if f.get("ok")), "need": FWD_MIN,
            "retest": len(b.get("retest", []))}
    return {"n": len(combos), "today": n_today, "full": len(full), "passed": len(passed),
            "rejected10": sum(1 for c in combos.values() if c.get("st") == "r10"),
            "errors": sum(1 for c in combos.values() if c.get("st") == "error"), "top": best, "promoted": prom, "pool": pool,
            "sens": sensitivity(market, b), "status": b.get("status", ""), "anchor": b.get("anchor", ""),
            "events": b.get("events", [])[-6:][::-1], "progress": progress(market, b), "lookback": _lookback_view(market)}


def sensitivity(market: str, body: dict) -> list[dict]:
    """감도: 지금 전략에서 값 하나만 바꿨을 때 최근 10거래일 성적이 어떻게 변했나 (기준 전략 대비, 많이 변한 순)."""
    out = []
    a = body.get("anchor_row") or {}
    if not a:
        return out
    for k, c in body["combos"].items():
        if not str(c.get("src", "")).startswith("sweep:") or c.get("anchor") != body.get("anchor"):
            continue
        keys = sorted(c.get("row", {}))[-STAGE1:]
        if len(keys) < STAGE1 or not all(d in a for d in keys):
            continue
        out.append({"label": c.get("label", ""), "d10": _sum(c["row"], keys) - _sum(a, keys)})
    out.sort(key=lambda x: -abs(x["d10"]))
    return out[:8]


# ---------------------------------------------------------------------------------------------- 실행
_WANT: dict[str, float] = {}   # 시장별로 탐색하려고 한 마지막 시각 (번갈아 하기)
_LAST: dict[str, str] = {}     # 마지막으로 시세 묶음을 만들어 탐색한 시장


def mem_ok(loaded: bool | str = False) -> bool:
    """윈도우: 남은 메모리 3GB 이상·사용률 85% 이하일 때만 (영상 작업 중엔 쉼).
    loaded: 시세 묶음을 이미 만든 뒤 → 그 묶음이 차지한 만큼 사용률이 오르므로 남은 메모리 1.5GB·사용률 95% 까지 봐 준다
    (12-09: 국내는 묶음이 커서 만들자마자 85% 를 넘겨 한 조합도 못 끝내고 조용히 멈췄다)."""
    import sys
    if sys.platform != "win32":
        return True
    try:
        import ctypes

        class MS(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = MS()
        m.dwLength = ctypes.sizeof(MS)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return True
        if loaded == "ready":                  # 본 계산이 이미 만든 묶음을 빌려 씀 → 새로 잡는 메모리가 거의 없음
            return m.ullAvailPhys / 1e9 >= READY_FREE_GB
        if loaded:
            return m.ullAvailPhys / 1e9 >= 1.5 and m.dwMemoryLoad <= 95
        return m.ullAvailPhys / 1e9 >= MIN_FREE_GB and m.dwMemoryLoad <= MAX_MEM_LOAD
    except Exception:  # noqa: BLE001
        return True


def done_today(market: str, body: dict | None = None) -> int:
    b = body or load(market)
    today = datetime.now().strftime("%Y-%m-%d")
    return sum(1 for c in b["combos"].values() if datetime.fromtimestamp(c.get("t", 0)).strftime("%Y-%m-%d") == today)


async def session(tuner, should_stop, replay=None, ds_ready=None) -> str:
    """한 번의 탐색 (잠금을 잡고 시세 묶음을 만든 뒤 조합을 하나씩). 멈출 조건이면 하던 조합만 버리고 끝낸다.
    should_stop(): True 면 멈춤 (장 시작·본 계산 대기·다른 시장 장중·메모리 부족). replay: 테스트용 리플레이 함수."""
    from backtest.auto_tune import DEFAULT, LOOKBACK, MIN_DAYS, _HOLDER, _PENDING, _replay_blocking, heavy_lock, mver
    market = tuner.market
    replay = replay or _replay_blocking
    body = load(market)
    pen = tuner.penalty_ticks()
    if body.get("mv") != mver(market) or body.get("pen", 0) != pen:
        keep_ev = body.get("events", [])
        fresh = _carry(market, body)
        if body.get("combos"):
            keep_ev.append({"t": int(time.time()), "text": "리플레이 계산 방식·체결 보정이 바뀌어 탐색 기록을 새로 시작"
                                                           f" (올린 조합 {len(fresh['promoted'])}개는 이어서, 통과했던 {len(fresh['retest'])}개는 다시 확인)"})
        body = fresh
        body["events"] = keep_ev[-40:]
        body["mv"], body["pen"] = mver(market), pen
    mat = tuner.load()
    keys = sorted({d for row in mat.values() for d in row})[-LOOKBACK:]
    base = mat.get(DEFAULT, {})
    if len(keys) < MIN_DAYS or not all(d in base for d in keys):
        body["status"] = "자동 판단 성적이 20거래일 쌓이면 시작합니다"
        save(market, body)
        return body["status"]
    if done_today(market, body) >= DAY_MAX and not pool_todo(body, keys):
        body["status"] = f"오늘 몫 {DAY_MAX}개를 다 시험했습니다 (내일 장 마감 뒤 이어서)"
        save(market, body)
        return body["status"]

    loaded = {"ds": "ready" if ds_ready is not None else False}
    why = {"t": ""}

    def stop_now() -> bool:
        if _PENDING or should_stop():
            return True
        if not mem_ok(loaded["ds"]):
            why["t"] = "메모리가 모자라 쉽니다 (영상 작업 등이 끝나면 이어서)"
            return True
        return False

    def stopper() -> bool:                    # 리플레이 스레드가 하루 끝날 때마다 부름 → 멈출 때면 예외로 빠져나옴
        if stop_now():
            raise Stop()
        return False

    now = time.time()
    _WANT[market] = now
    rivals = [m for m, t in _WANT.items() if m != market and now - t < 1500]
    if _LAST.get("m") == market and rivals and ds_ready is None:
        return ""                              # 12-09: 미국이 10분마다 잠금을 다시 잡아 국내가 한 번도 못 돌았다 → 번갈아
    if stop_now():
        return ""                              # 아무것도 안 함 (예전 상태 문구를 다시 로그에 남기지 않게)
    from backtest.walkforward import candidates
    known = {canon(market, ov)[0] for ov in candidates(market).values()}
    aname, _aov = anchor(market)
    if body.get("anchor") != aname:
        body["anchor"] = aname
    body["anchor_row"] = {d: v for d, v in mat.get(aname, base).items() if d in set(keys)}
    lock = heavy_lock()
    ds = None
    n = 0
    got = False
    try:
        if ds_ready is not None:               # 12-10: 본 계산이 방금 만든 묶음(잠금도 본 계산이 쥐고 있음)을 그대로 씀
            ds = ds_ready
        else:
            await lock.acquire()
            got = True
            _HOLDER.update(key=tuner.key, what="조합 탐색", since=time.time())
            if stop_now():                     # 잠금을 기다리는 동안 본 계산 요청·장 시작이 생겼으면 시세 묶음도 만들지 않음
                return ""
            tuner.status = "조합 탐색: 시세 묶음 준비 중"
            ds = await tuner._dataset(len(keys) + 2, include_today=tuner.session_done())
            loaded["ds"] = True
        _LAST["m"] = market
        dsd = {d.isoformat(): d for d in ds.days()}
        keys = [k for k in keys if k in dsd]
        if len(keys) < MIN_DAYS:
            body["status"] = "시세 묶음에 날짜가 모자라 다음에 다시 합니다"
            return body["status"]
        n_pool = await _pool_update(tuner, market, body, base, keys, ds, dsd, pen, replay, stop_now, stopper)
        if n_pool:
            _rotate_and_inject(tuner, market, body, mat, keys)
        while n < RUN_MAX and done_today(market, body) < DAY_MAX:
            if stop_now():
                break
            nxt = next_combo(market, body, known)
            if nxt is None:
                body["status"] = "더 시험할 조합이 없습니다"
                break
            ov, src, parent = nxt
            k, cov = canon(market, ov)
            lab = describe(market, ov)
            tuner.status = f"조합 탐색 {n + 1}/{RUN_MAX} · {lab}"
            body["status"] = tuner.status
            full = src in ("nb", "retest")
            ov2 = {**ov, "risk.fill_penalty_ticks": pen} if pen else dict(ov)
            stages = [keys] if full else [keys[-STAGE1:], keys[:-STAGE1]]
            row, tr = {}, {}
            st = "full"
            try:
                for i, part in enumerate(stages):
                    if not part:
                        continue
                    per = await asyncio.to_thread(replay, market, ov2, ds, [dsd[d] for d in part], busy=stopper)
                    for d, v in per.items():
                        row[d] = v["ret"] if isinstance(v, dict) else v
                        tr[d] = (v.get("trades") or 0) if isinstance(v, dict) else 0
                    if i == 0 and not full and _sum(row, part) < _sum(base, part) - 1e-12:
                        st = "r10"
                        break
            except (Stop, ReplayStopped):             # 종료로 시세 묶음을 내려놓음: 오류로 적지 않고 멈춤
                break
            except Exception as e:  # noqa: BLE001 — 이 조합만 '오류'로 적고 다음 조합으로 (같은 조합에서 매번 멈추지 않게)
                log.warning("조합 탐색 %s 리플레이 오류 (%s)", lab, e, exc_info=True)
                body["combos"][k] = {"ov": cov, "label": lab, "src": src, "parent": parent, "t": int(time.time()),
                                     "row": {}, "tr": {}, "st": "error", "err": repr(e)[:200]}
                if full and parent:
                    body["queue"] = [q for q in body["queue"] if canon(market, q["ov"])[0] != k]
                if src == "retest":
                    body["retest"] = body["retest"][1:]
                save(market, body)
                n += 1
                continue
            if full and parent:
                body["queue"] = [q for q in body["queue"] if canon(market, q["ov"])[0] != k]
            old = body["combos"].get(k) or {}
            c = {"ov": cov, "label": lab, "src": old.get("src", src), "parent": old.get("parent", parent),
                 "anchor": old.get("anchor", aname if src.startswith("sweep:") else ""),
                 "t": int(time.time()), "row": row, "tr": tr, "st": st}
            if src == "nb":
                c["nb_of"] = parent
            if src == "retest":
                _judge_retest(body, c, base, keys)
            elif st == "full":
                ins = insample(row, base, keys)
                c.update({"sum": ins["sum"], "gap": ins["sum"] - ins["base"], "conf": ins["conf"], "sc": ins["sc"],
                          "h1": ins["h1"] - ins["b1"], "h2": ins["h2"] - ins["b2"], "r10": ins["r"] - ins["br"]})
                if src == "nb":
                    c["st"] = "nbdone"
                elif ins["ok"]:
                    c["st"] = "nb"                # 이웃 확인 중
                    nbs = neighbors(market, cov)
                    body["queue"] += [{"ov": x, "parent": k} for x in nbs]
                    c["nbs"] = [canon(market, x)[0] for x in nbs]
                    _event(body, f"'{lab}' 기본보다 {c['gap'] * 100:+.2f}%p · 이웃 {len(nbs)}개로 평지인지 확인")
                else:
                    c["st"] = "done"
            body["combos"][k] = c
            before = set(body.get("promoted", {}))
            _check_parents(market, body, keys, base)
            save(market, body)
            if set(body.get("promoted", {})) - before:
                inject(tuner)                       # 본 성적표에 바로 넣어 내일부터는 새 날짜만 계산
            n += 1
        if not n and not n_pool:
            if why["t"]:
                body["status"] = why["t"]
                return why["t"]
            return ""
        body["status"] = (f"조합 탐색: 이번에 {n}개 시험 (오늘 {done_today(market, body)}개 · 모두 {len(body['combos'])}개)"
                          + _pool_text(body, n_pool))
        return body["status"]
    finally:
        if ds_ready is None:                       # 이 탐색이 직접 만든 묶음이면 여기서 내려놓는다 (빌린 묶음은 빌려준 쪽이)
            from backtest.auto_tune import release_dataset
            release_dataset(ds)
        del ds
        if got:
            _HOLDER.update(key="", what="", since=0.0)
            lock.release()
        save(market, body)


async def _pool_update(tuner, market, body, base, keys, ds, dsd, pen, replay, stop_now, stopper) -> int:
    """새 날짜 줄: 기다리는 조합마다 아직 안 본 새 거래일만 계산한다. 계산한 조합 수를 돌려준다."""
    todo = pool_todo(body, keys)
    n = 0
    for i, (k, days) in enumerate(todo):
        if stop_now():
            break
        c = body["combos"][k]
        tuner.status = f"조합 탐색 · 새 날짜 검증 {i + 1}/{len(todo)} · {c.get('label', '')}"
        ov = {**c["ov"], "risk.fill_penalty_ticks": pen} if pen else dict(c["ov"])
        try:
            per = await asyncio.to_thread(replay, market, ov, ds, [dsd[d] for d in days], busy=stopper)
        except (Stop, ReplayStopped):
            break
        except Exception as e:  # noqa: BLE001 — 이 조합만 빼고 다음으로
            log.warning("조합 탐색 새 날짜 검증 오류 (%s): %s", c.get("label"), e, exc_info=True)
            c["st"], c["err"] = "error", repr(e)[:200]
            continue
        frow, ftr = c.setdefault("frow", {}), c.setdefault("ftr", {})
        for d, v in per.items():
            frow[d] = v["ret"] if isinstance(v, dict) else v
            ftr[d] = (v.get("trades") or 0) if isinstance(v, dict) else 0
        n += 1
        save(market, body)
    return n


def _rotate_and_inject(tuner, market: str, body: dict, mat: dict, keys: list[str]) -> None:
    before = set(body.get("promoted", {}))
    _rotate(market, body, mat, keys)
    save(market, body)
    if set(body.get("promoted", {})) - before:
        inject(tuner)


def _pool_text(body: dict, n_pool: int = 0) -> str:
    fs = [c.get("fwd") or {} for c in body["combos"].values() if c.get("st") == "wait"]
    if not fs:
        return ""
    judged = [f for f in fs if f.get("n", 0) >= FWD_MIN]
    return (f" · 새 날짜 줄 {len(fs)}개" + (f" (이번에 {n_pool}개 계산)" if n_pool else "")
            + (f", {FWD_MIN}일 넘게 본 {len(judged)}개 중 {sum(1 for f in judged if f.get('ok'))}개가 기본보다 나음" if judged else ""))


def _judge_retest(body: dict, c: dict, base: dict, keys: list[str]) -> None:
    """예전 계산 방식에서 통과했던 조합을 새 방식으로 다시: 고를 때 쓴 날까지만으로 교체 조건을 다시 보고, 그 뒤 날은 '새 날짜'로 둔다.
    (그 뒤 날까지 넣고 통과시키면 처음 보는 날짜가 없어진다.) 이웃 확인은 건너뛴다: 새 날짜 성적이 대신 거른다."""
    last = (body["retest"].pop(0) if body.get("retest") else {}).get("last", "")
    old = [d for d in keys if d <= last] if last else list(keys)
    ins = insample(c["row"], base, old)
    c.update({"last": last or (keys[-1] if keys else ""), "sum": ins["sum"], "gap": ins["sum"] - ins["base"],
              "conf": ins["conf"], "sc": ins["sc"]})
    c["frow"] = {d: c["row"].pop(d) for d in keys if d > c["last"] and d in c["row"]}
    c["ftr"] = {d: c["tr"].pop(d, 0) for d in c["frow"]}
    c["st"] = "wait" if ins["ok"] else "done"


def _check_parents(market: str, body: dict, keys: list[str], base: dict) -> None:
    """이웃 확인이 끝난 조합: 평지면 올림(자리 없으면 대기), 한 점만 튀면 '봉우리'로 남김."""
    combos = body["combos"]
    b = _sum(base, keys)
    for k, c in list(combos.items()):
        if c.get("st") != "nb":
            continue
        nbs = c.get("nbs") or []
        done = [combos[x] for x in nbs if x in combos]
        pending = [x for x in nbs if x not in combos]
        if pending and any(canon(market, q["ov"])[0] in pending for q in body.get("queue", [])):
            continue                                   # 아직 확인 중
        sums = [x.get("sum") for x in done if x.get("sum") is not None]
        if len(sums) < min(NB_MIN, len(nbs)):
            c["st"] = "done"
            continue
        share = sum(1 for v in sums if v >= b) / len(sums) if sums else 0.0
        med = statistics.median(sums) if sums else -1.0
        c["nb_share"], c["nb_med"] = share, med - b
        if share >= NB_SHARE and med >= b:
            c["last"] = keys[-1] if keys else ""
            row = c.get("row", {})
            same = next((o for o, x in combos.items() if o != k and x.get("st") in ("wait", "promoted") and x.get("row") == row), None)
            if same is not None:                       # 값만 다르고 매매가 똑같은 조합: 줄에 두 번 세우지 않는다
                c["st"], c["dup_of"] = "dup", same
            elif len(body.get("promoted", {})) < MAX_PROMOTED and _twin_of(body, k, body.get("promoted", {})) is None:
                _promote(market, body, k, keys)
            else:
                c["st"] = "wait"
                _event(body, f"'{c.get('label')}' 통과 → 새 날짜 줄에서 매일 검증 (올린 조합은 최대 {MAX_PROMOTED}개)")
        else:
            c["st"] = "spike"
            _event(body, f"'{c.get('label')}' 이웃 조합 중 기본 이상 {share:.0%} · 한 점만 좋은 값이라 올리지 않음")
