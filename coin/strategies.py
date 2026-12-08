"""코인 현물·선물 탭의 전략 (백테스트와 실시간이 같은 코드를 쓴다).

검증 (2023-01 ~ 2026-11, research/crypto/lanes.py · lanes_wf.py):
- 쏠림 역추세: 바이낸스 선물 개인 계좌 롱/숏 비율이 최근 N일 중 상위 q 면 매도, 하위 q 면 매수, H시간 보유, 8% 손절.
  선물(롱·숏)은 BTC·ETH 모두 설정 12가지 전부 이익. 현물(롱만)은 BTC 만 워크포워드 두 해 모두 이익.
- 변동성 돌파: 일봉 시가 + k×전일 범위를 넘으면 매수, 다음 날 시가 매도 (현물 롱만). ETH 만 워크포워드 두 해 모두 이익.
- 추세 추종·전략 종류까지 지난 성적으로 고르기는 다음 해에 손실 → 쓰지 않는다 (종류는 고정, 설정만 고른다).
- 200일선 필터(전날 종가가 200일 평균 위일 때만 매수)는 시험만 하고 쓰지 않는다 (research/crypto/README 6절, 2026-12-09):
  하락 추세 매수는 평균이 0 근처라 손실 해의 낙폭은 크게 줄였지만, 지금 두 해 검증을 통과한 설정(BTC 쏠림·ETH 돌파)은
  오히려 덜 벌었다 (ETH 돌파 지난 1년 +20.2% → -9.6%). 200일선 위·아래는 화면과 자산 배분 판단의 참고로만 보여 준다.

순수 파이썬 (앱에 numpy·pandas 가 없다). 시간봉 3.5만 개 × 설정 12개가 몇 초 안에 끝난다.
"""
from __future__ import annotations

import bisect
import itertools
import math
from dataclasses import dataclass

SPOT_COST = 0.0015            # 업비트 왕복: 수수료 0.05%×2 + 체결 손해
FUT_COST = 0.0012             # 바이낸스 선물 왕복: 시장가 0.05%×2 + 호가 차이
STOP = 0.08

POS_GRID = [dict(win_d=w, q=q, hold_h=h, stop=STOP) for w, q, h in itertools.product((90, 180), (0.025, 0.05), (24, 48, 96))]
VB_GRID = [dict(k=k, ma=ma) for k, ma in itertools.product((0.4, 0.5, 0.6), (0, 5, 20))]
FAMILIES = {"spot": ("pos", "vb"), "fut": ("pos",)}
LABEL = {"pos": "쏠림 역추세", "vb": "변동성 돌파"}

# 처음 켰을 때(조정 계산 전) 쓰는 값: 연구 결과에서 워크포워드를 통과한 것
DEFAULTS = {
    ("spot", "BTC"): ("pos", dict(win_d=180, q=0.025, hold_h=48, stop=STOP)),
    ("spot", "ETH"): ("vb", dict(k=0.5, ma=20)),
    ("fut", "BTC"): ("pos", dict(win_d=180, q=0.025, hold_h=48, stop=STOP)),
    ("fut", "ETH"): ("pos", dict(win_d=180, q=0.025, hold_h=48, stop=STOP)),
}
MAX_MDD = 0.25                # 이보다 크게 빠진 설정은 실제 매매 후보에서 뺀다
SPOT_TREND_D = 200            # 추세 참고: 전날 종가가 이 일수 평균 위인가 (매매 규칙에는 안 씀, 위 설명)
TUNE_V = 1                    # 계산 방식 버전: 저장된 결과와 다르면 켜자마자 다시 계산 (규칙을 바꿀 때 올린다)
DAY = 86400


def param_label(family: str, p: dict) -> str:
    if family == "pos":
        return f"{LABEL['pos']} · {p['win_d']}일 중 {'상·하위'} {p['q'] * 100:g}% · {p['hold_h']}시간 보유 · 손절 {p['stop'] * 100:g}%"
    return f"{LABEL['vb']} · k {p['k']:g}" + (f" · {p['ma']}일선 위만" if p.get("ma") else "")


# ---------------------------------------------------------------------- 쏠림 역추세
def _q(sorted_vals: list[float], p: float) -> float:
    n = len(sorted_vals)
    x = (n - 1) * p
    i = int(x)
    return sorted_vals[i] if i + 1 >= n else sorted_vals[i] + (sorted_vals[i + 1] - sorted_vals[i]) * (x - i)


def pos_signals(ratios: list[float | None], win_h: int, q: float) -> list[int]:
    """시간마다: 그 시간까지(포함) 최근 win_h 시간 비율의 상위 q 이상이면 -1, 하위 q 이하면 +1.
    pandas rolling(win_h, min_periods=win_h//2).quantile 과 같은 값 (값이 없는 시간은 창에서 빠짐)."""
    out = [0] * len(ratios)
    win: list[float] = []
    buf: list[float | None] = []
    for i, v in enumerate(ratios):
        buf.append(v)
        if v is not None and v == v:
            bisect.insort(win, v)
        if len(buf) > win_h:
            old = buf[len(buf) - win_h - 1]
            if old is not None and old == old:
                del win[bisect.bisect_left(win, old)]
        if v is None or v != v or len(win) < win_h // 2:
            continue
        hi, lo = _q(win, 1 - q), _q(win, q)
        out[i] = -1 if v >= hi else 1 if v <= lo else 0
    return out


def hold_trades(t: list[int], o: list[float], h: list[float], l: list[float], sig: list[int], hold_h: int, stop: float,
                long_only: bool, cost: float, fund: list[float] | None = None) -> list[tuple[int, float, str, int]]:
    """신호가 난 시간 다음 시가에 진입, hold_h 시간 보유 (봉 안에서 손절가에 닿으면 손절가로 청산).
    돌려주는 값: (진입 시각, 수익률, 이유, 방향). fund = 시간당 펀딩비 (보유 방향이 내는 쪽이면 비용)."""
    out = []
    i, n = 0, len(o)
    while i < n - 2:
        sd = sig[i]
        if sd == 0 or (long_only and sd < 0):
            i += 1
            continue
        e = o[i + 1]
        j_end = min(i + 1 + hold_h, n - 1)
        px, why, j = None, "시간", j_end
        stp = e * (1 - stop) if sd > 0 else e * (1 + stop)
        for jj in range(i + 1, j_end):
            if (sd > 0 and l[jj] <= stp) or (sd < 0 and h[jj] >= stp):
                px, why, j = stp, "손절", jj
                break
        if px is None:
            px = o[j_end]
        r = (px / e - 1) * sd - cost
        if fund is not None:
            r -= sd * sum(fund[i + 1:j + 1])
        out.append((t[i + 1], r, why, sd))
        i = j
    return out


# ---------------------------------------------------------------------- 변동성 돌파
def daily_from_hourly(t: list[int], o: list[float], h: list[float], l: list[float], c: list[float]) -> list[tuple]:
    """UTC 자정(= 한국 09:00, 업비트 일봉 경계) 기준 일봉: (날 시작 시각, 시가, 고가, 저가, 종가)."""
    out: list[list] = []
    for i, ts in enumerate(t):
        d0 = ts // 86400 * 86400
        if not out or out[-1][0] != d0:
            out.append([d0, o[i], h[i], l[i], c[i]])
        else:
            b = out[-1]
            b[2], b[3], b[4] = max(b[2], h[i]), min(b[3], l[i]), c[i]
    return [tuple(b) for b in out]


def vb_target(days: list[tuple], k: float, ma: int) -> tuple[float | None, bool]:
    """오늘(마지막 일봉) 목표가와 필터 통과 여부. days 의 마지막이 오늘(진행 중)."""
    if len(days) < 2:
        return None, False
    y, td = days[-2], days[-1]
    tgt = td[1] + k * (y[2] - y[3])
    ok = True
    if ma:
        closes = [d[4] for d in days[-ma - 1:-1]]
        ok = len(closes) == ma and td[1] > sum(closes) / ma
    return tgt, ok


def vb_trades(days: list[tuple], k: float, ma: int, cost: float) -> list[tuple[int, float, str, int]]:
    out = []
    for i in range(max(1, ma + 1), len(days) - 1):
        tgt, ok = vb_target(days[:i + 1], k, ma)
        if tgt is None or not ok or days[i][2] < tgt:
            continue
        out.append((days[i][0], days[i + 1][1] / tgt - 1 - cost, "다음 날 시가", 1))
    return out


def trend_days(days: list[tuple], n: int = SPOT_TREND_D) -> dict[int, bool]:
    """일봉 → {그날 시작 시각: 전날 종가가 전날까지 n일 종가 평균보다 높은가}. n일이 안 찬 날은 없음(= 사지 않음)."""
    out: dict[int, bool] = {}
    cl = [d[4] for d in days]
    if len(cl) <= n:
        return out
    run = sum(cl[:n])
    for i in range(n, len(days)):
        if i > n:
            run += cl[i - 1] - cl[i - 1 - n]
        out[days[i][0]] = cl[i - 1] > run / n
    return out


def trend_now(closes: list[float], n: int = SPOT_TREND_D) -> tuple[bool | None, float, float]:
    """지난 날 종가들(오늘 제외, 오래된 것부터) → (오늘 사도 되는가, 전날 종가, n일 평균). n일이 안 되면 (None, ..)."""
    if len(closes) < n:
        return None, closes[-1] if closes else 0.0, 0.0
    ma = sum(closes[-n:]) / n
    return closes[-1] > ma, closes[-1], ma


def long_gate(sig: list[int], t: list[int], up: dict[int, bool]) -> list[int]:
    """매수 신호를 추세 위인 날에만 남긴다 (매도 신호는 그대로)."""
    return [s if s <= 0 or up.get(t[i] // DAY * DAY, False) else 0 for i, s in enumerate(sig)]


def trades_for(lane: str, fam: str, p: dict, t, o, h, l, c, ratios, fund_h, cost: float | None = None,
               days: list[tuple] | None = None, sig: list[int] | None = None, gate: dict | None = None) -> list[tuple]:
    """한 설정의 백테스트 거래 (조정 계산·진단·연구가 같은 코드를 쓰게).
    gate = trend_days 결과를 주면 그 날만 매수 (연구용, 실제 매매 규칙에는 안 씀)."""
    spot = lane == "spot"
    cost = (SPOT_COST if spot else FUT_COST) if cost is None else cost
    if fam == "pos":
        if sig is None:
            sig = pos_signals(ratios, 24 * p["win_d"], p["q"])
        if gate is not None:
            sig = long_gate(sig, t, gate)
        return hold_trades(t, o, h, l, sig, p["hold_h"], p["stop"], spot, cost, None if spot else fund_h)
    days = days or daily_from_hourly(t, o, h, l, c)
    tr = vb_trades(days, p["k"], p["ma"], cost)
    return [x for x in tr if gate.get(x[0], False)] if gate is not None else tr


# ---------------------------------------------------------------------- 평가
@dataclass
class Perf:
    n: int
    net: float        # 복리 수익률
    mdd: float        # 최대 낙폭 (0~1)
    win: float

    @property
    def score(self) -> float:
        return self.net / (0.05 + self.mdd) if self.n else -1e9


def perf(trades: list[tuple], a: int, b: int) -> Perf:
    eq = peak = 1.0
    mdd, n, w = 0.0, 0, 0
    for ts, r, *_ in trades:
        if a <= ts < b:
            n += 1
            w += r > 0
            eq *= 1 + r
            peak = max(peak, eq)
            mdd = max(mdd, 1 - eq / peak)
    return Perf(n, eq - 1, mdd, w / n if n else 0.0)


def walk_forward(by_param: dict[str, list[tuple]], now: int) -> dict:
    """설정별 거래 목록 → 최근 두 해(365일씩)를 그 전 2년 성적으로 고른 설정으로 평가 + 지금 쓸 설정.
    eligible = 두 해 모두 이익이고 낙폭 25% 미만 (실제 매매 후보)."""
    Y = 365 * 86400
    oos = []
    for k in (2, 1):
        a, b = now - k * Y, now - (k - 1) * Y
        best = max(by_param, key=lambda p: perf(by_param[p], a - 2 * Y, a).score)
        pf = perf(by_param[best], a, b)
        oos.append({"from": a, "to": b, "param": best, "net": pf.net, "mdd": pf.mdd, "n": pf.n, "win": pf.win})
    pick = max(by_param, key=lambda p: perf(by_param[p], now - 2 * Y, now).score)
    full = perf(by_param[pick], 0, now + 1)
    eligible = all(x["net"] > 0 and x["mdd"] < MAX_MDD and x["n"] >= 3 for x in oos)
    return {"pick": pick, "oos": oos, "eligible": eligible,
            "full": {"net": full.net, "mdd": full.mdd, "n": full.n, "win": full.win},
            "recent": perf(by_param[pick], now - Y, now + 1).__dict__}


def evaluate(lane: str, coin: str, t, o, h, l, c, ratios, fund_h, now: int, extra_cost: float = 0.0) -> dict:
    """한 코인·탭의 모든 전략 종류를 평가하고 실제 매매에 쓸 것을 고른다 (종류마다 설정만 워크포워드로).
    extra_cost: 진단에서 실제 체결이 백테스트보다 나빴으면 비용을 그만큼 더 잡고 계산한다."""
    import json
    fams = {}
    long_only = lane == "spot"
    cost = (SPOT_COST if lane == "spot" else FUT_COST) + extra_cost
    days = daily_from_hourly(t, o, h, l, c) if long_only else None
    for fam in FAMILIES[lane]:
        by = {}
        if fam == "pos":
            cache: dict[tuple, list[int]] = {}
            for p in POS_GRID:
                key = (p["win_d"], p["q"])
                if key not in cache:
                    cache[key] = pos_signals(ratios, 24 * p["win_d"], p["q"])
                by[json.dumps(p, sort_keys=True)] = trades_for(lane, fam, p, t, o, h, l, c, ratios, fund_h, cost, sig=cache[key])
        else:
            for p in VB_GRID:
                by[json.dumps(p, sort_keys=True)] = trades_for(lane, fam, p, t, o, h, l, c, ratios, fund_h, cost, days=days)
        if not any(by.values()):
            continue
        wf = walk_forward(by, now)
        fams[fam] = {**wf, "label": LABEL[fam], "pick_label": param_label(fam, json.loads(wf["pick"]))}
    ok = {f: v for f, v in fams.items() if v["eligible"]}
    best = max(ok, key=lambda f: sum(x["net"] for x in ok[f]["oos"])) if ok else None
    # 후보가 없어도 가상 매매는 두 해 합이 가장 나은 것으로 계속 (기록을 쌓아 다음 계산에 쓰게) — 실거래는 안 함
    paper = best or (max(fams, key=lambda f: sum(x["net"] for x in fams[f]["oos"])) if fams else None)
    return {"coin": coin, "lane": lane, "families": fams, "use": best,
            "params": json.loads(fams[best]["pick"]) if best else None,
            "paper": paper, "paper_params": json.loads(fams[paper]["pick"]) if paper else None, "at": now, "extra_cost": extra_cost}


def hourly_funding(t: list[int], fund_rates: dict[int, float]) -> list[float]:
    """8시간마다 정산하는 펀딩비를 시간당으로 펴서 (직전 값 유지)."""
    out, cur = [], 0.0001
    keys = sorted(fund_rates)
    j = 0
    for ts in t:
        while j < len(keys) and keys[j] <= ts:
            cur = fund_rates[keys[j]]
            j += 1
        out.append(cur / 8.0)
    return out


def safe(v: float) -> float | None:
    return None if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))) else v
