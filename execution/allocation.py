"""자금 배분 판단: 국내·미국 단타, 장기 모으기, 코인 사이에서 돈을 어떻게 둘지 프로그램이 판단한다 (5분마다).

판단에 쓰는 것
- 단타 실력: 실거래 기록(누적 수익, 최근 20건 손익비, 성적 감속), 기록이 적으면 '검증 부족'
- 규모: 운용 금액이 백테스트로 검증한 구간(300만~3,000만원) 아래인지 위인지, 1주라도 살 수 있는 후보 비율
- 환율: 오늘 원달러, 20일 평균, 1년 중 위치 (야후 일봉, 한 시간마다)
- 시장: 오늘 시장 필터(급락 잠금) 상태

과거 검증으로 정한 원칙 (research/advisor)
- 장기 모으기 '시점 고르기'는 매일 같은 금액보다 나은 적이 없다 → 금액은 시장 상황으로 바꾸지 않는다
  (KOSPI 30년·S&P500 23년·금 23년, 5년 구간 61~98개: 낙폭·200일선·급락일·VIX 규칙 모두 중앙값 -3.5%~+0.3%)
- 환율은 1년 중 싸다/비싸다로 다음 달 방향을 맞히지 못했다 (어느 구간이든 오른 비율 43~60%)
  다만 한 번에 바꾸지 않고 나눠 바꾸면 운에 따른 차이가 282bp → 162bp 로 줄었다 → '언제'보다 '나눠서'
  환율이 20일 평균보다 높을 때 평균 아래로 올 때까지 기다리면 2004~2020 년엔 평균 +0.5~0.8% 유리했지만
  2021~2026 년엔 -0.07% 로 효과가 없었다 → 참고로만 보여 주고 판단은 '나눠서'로
- 단타 수익을 얼마나 덜어 둘지: 기본 절반, 최근 성적이 약하면 더(75%), 운용 금액이 작고 성적이 좋으면 덜(25%) 덜어
  단타에서 복리로 키운다, 검증된 규모(3,000만원)를 넘으면 더 키우지 않고 덜어 둔다

돈을 직접 옮기거나 환전하지 않는다. 앱 안에서 할 수 있는 것(장기 모으기 하루 금액)만 '적용' 버튼, 사용자가 켜 두면 자동 적용.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

log = logging.getLogger("alloc")

SWEEP_DAYS = 20
PLAN_DAYS = 250                              # 쉬는 돈을 약 1년(250거래일)에 나눠 넣는다
PLAN_BUFFER_MIN, PLAN_BUFFER_PCT = 500_000, 0.10   # 비상금: 50만원 또는 주문가능의 10% 중 큰 쪽은 남긴다
PLAN_CHANGE = 0.25                           # 지금 하루 금액과 25% 넘게 다를 때만 다시 제안
PLAN_BASKET = [("069500", "KODEX 200", 1 / 3), ("360750", "TIGER 미국S&P500", 1 / 3), ("411060", "ACE KRX금현물", 1 / 3)]
SWEEP_MIN_KRW = 50_000
SWEEP_MIN_PCT = 0.05
VALIDATED = (3_000_000, 30_000_000)        # 백테스트 기준 구간 (원)
# 총액 기준 운용 금액 계획 (research/stocks/README.md "운용 금액별 리플레이")
US_MIN, US_BASE, US_MAX = 700, 3_000, 21_400     # 미국: 두 종목(종목당 약 $340) 나눠 사기 최소 · 기준 구간 · 상한 (달러)
GROW_SHARE = 0.5          # 바닥을 채우고 남는 돈 중 단타로 키우는 몫 (나머지는 비상금·장기 모으기)
KR_SHARE = 2 / 3          # 그 몫 중 국내 비중 (같은 기간 리플레이 국내 +8.1% · 미국 +2.0%)
CAP_CHANGE = 0.15         # 지금 운용 금액과 15% 넘게 다를 때만 제안
CAP_COOLDOWN_S = 3 * 86400
PLAN_STABLE_S = 30 * 60   # 장기 계획 변경 제안은 같은 금액이 30분 넘게 유지될 때만
KR_SMALL_MIN = 1_500_000  # 미국 최소를 먼저 맞출 때도 국내에 남겨 둘 최소 (소액 구간, 두 종목)
DT_MAX_SHARE = 0.6        # 단타 운용 금액 합계는 자산의 60% 까지 (나머지는 비상금·장기)
FX_URL = "https://query1.finance.yahoo.com/v8/finance/chart/KRW=X?interval=1d&range=2y"


def _man(v: float) -> str:
    v = round(v / 10_000)
    return f"{v:,}만원"


def edge_of(e) -> dict:
    """실거래 단타 실력 요약. 기록이 적으면 grade='검증 부족'."""
    rows = e.db.recent_trades(20) if e.mode == "live" else []
    cum = e.db.cumulative() if e.mode == "live" else {"net": 0.0, "trades": 0}
    gw = sum(r["net"] for r in rows if r["net"] > 0)
    gl = -sum(r["net"] for r in rows if r["net"] < 0)
    pf = (gw / gl) if gl > 0 else (9.9 if gw > 0 else 0.0)
    slow = (e.risk.to_dict() or {}).get("slow_reason") or ""
    n = int(cum.get("trades") or 0)
    if n < 10:
        grade = "검증 부족"
    elif slow or pf < 1.0:
        grade = "약함"
    elif pf >= 1.3:
        grade = "좋음"
    else:
        grade = "보통"
    return {"n": n, "net": float(cum.get("net") or 0.0), "pf20": round(pf, 2), "recent": len(rows), "slow": slow, "grade": grade}


class Allocator:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "alloc_state.json"
        try:
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.state = {}
        for k in ("dismissed", "swept", "notified"):
            self.state.setdefault(k, {})
        self.state.setdefault("auto_sweep", False)
        self.state.setdefault("log", [])
        self.items: list[dict] = []
        self.at = 0.0
        self.fx_hist: list[float] = []              # 원달러 일봉 종가 (최근 2년)
        self._fx_at = 0.0

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    # ------------------------------------------------------------------ 사용자 조작
    def dismiss(self, key: str, days: float = 3) -> dict:
        self.state["dismissed"][key] = time.time() + days * 86400
        self._save()
        self.items = [i for i in self.items if i["key"] != key]
        return {"ok": True}

    def mark_swept(self, market: str, cum: float) -> None:
        self.state["swept"][market] = cum
        self._save()

    def set_auto(self, on: bool) -> dict:
        self.state["auto_sweep"] = bool(on)
        self._save()
        return {"ok": True, "auto_sweep": self.state["auto_sweep"]}

    def _note(self, text: str) -> None:
        self.state["log"] = ([{"t": time.time(), "text": text}] + self.state["log"])[:30]
        self._save()

    # ------------------------------------------------------------------ 시장 자료
    async def refresh_market(self, session=None) -> None:
        if time.time() - self._fx_at < 3600 and self.fx_hist:
            return
        import aiohttp
        own = session is None
        s = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), headers={"User-Agent": "Mozilla/5.0"})
        try:
            async with s.get(FX_URL) as r:
                d = await r.json(content_type=None)
            q = d["chart"]["result"][0]["indicators"]["quote"][0]["close"]
            vals = [float(x) for x in q if x and 700 < x < 2500]
            if len(vals) >= 30:
                self.fx_hist, self._fx_at = vals, time.time()
        except Exception as e:  # noqa: BLE001
            log.debug("환율 일봉 실패: %r", e)
        finally:
            if own:
                await s.close()

    def fx_view(self, live: float | None) -> dict | None:
        h = self.fx_hist
        if len(h) < 30:
            return None
        now = float(live or h[-1])
        last = h[-250:]
        ma20 = sum(h[-20:]) / 20
        return {"now": now, "ma20": ma20, "gap": now - ma20, "pct1y": sum(1 for x in last if x < now) / len(last),
                "lo1y": min(last), "hi1y": max(last)}

    # ------------------------------------------------------------------ 판단
    def check(self, engines: dict, coin=None, futs=()) -> list[dict]:
        out: list[dict] = []
        kr, us = engines.get("KR"), engines.get("US")
        kr_bp = (kr.account.get("buying_power") or 0.0) if kr is not None else 0.0
        kr_live = kr is not None and kr.mode == "live"
        fx_live = (us.fx_krw if us is not None else None) or None
        fxv = self.fx_view(fx_live)
        fx = (fxv or {}).get("now") or fx_live or 0.0

        # 0. 총 보유 금액 기준 운용 금액 계획 → 각 엔진의 운용 금액 알림(cap_plan)으로 내려 보낸다
        self._us_need_krw = 0.0
        plan = self._judge_capital(kr, us, kr_bp, fx)
        self.cap_plan = plan
        for e in engines.values():
            e.cap_plan = (plan or {}).get(e.market)
            e.cap_target = ((plan or {}).get("targets") or {}).get(e.market)

        # 1. 미국 운용 금액 부족 → 환전할지, 언제·어떻게
        if us is not None:
            f = us.fund_view()
            target = ((plan or {}).get("targets") or {}).get("US")
            us_bp = us.account.get("buying_power") or 0.0
            need = bool(target and target > us_bp * 1.05)
            covered = bool(target and target <= us_bp * 1.02)   # 계획 목표만큼 달러가 이미 있으면 환전 안내는 끝 (운용 금액 올리기만 남음)
            if (f and f["short"] or need) and not covered:
                # 장 시작 전·후보가 적을 때는 fund_view 가 없다 → 계획 목표만으로 판단 (예전엔 이때 환전 제안이 빠졌다)
                f = f or {"capital": float(us.risk.capital) if hasattr(us, "risk") else float(us.s.risk.capital),
                          "n": 0, "ok": 0, "levels": [], "short": True}
                out.append(self._judge_fx(us, f, kr_bp, fx, fxv, target))

        # 2. 장기 모으기 계획: 무엇을 얼마나 살지 프로그램이 정하고, 사용자는 수락·거절만
        sv = getattr(kr, "saver", None) if kr is not None else None
        if kr_live and sv is not None:
            it = self._judge_plan(kr, sv, kr_bp)
            if it:
                out.append(it)

        # 운용 금액 조정 (운용 금액 아래 알림과 같은 판단을 여기에도: 텔레그램 하루 한 번)
        for m, e in engines.items():
            fn = getattr(e, "capital_advice", None)
            a = fn() if fn else None
            if not a or a["kind"] == "deposit":          # 입금·환전 안내는 위 환전 판단이 맡는다
                continue
            out.append({"key": f"cap_{m}_{a['kind']}", "level": "move", "from": "", "to": "",
                        "title": f"{e.prof.label} {a['title']}", "detail": a["why"], "why": [],
                        "action": ({"kind": "cmd", "market": m, "cmd": "set_capital", "arg": a["to"], "label": "적용"}
                                   if a.get("to") is not None else None)})

        # 4. 성적 부진 경고
        for m, e in engines.items():
            ed = edge_of(e)
            if e.mode == "live" and ed["slow"]:
                out.append({"key": f"slow_{m}", "level": "warn", "from": "", "to": "",
                            "title": f"{e.prof.label} 단타 성적 부진",
                            "detail": f"{ed['slow']}. 회복될 때까지 이 시장 운용 금액은 늘리지 않습니다.",
                            "why": [f"최근 {ed['recent']}건 손익비 {ed['pf20']}"], "action": None})

        # 5. 코인 페이퍼 (정보만)
        trades = net = 0.0
        for c in [coin, *futs]:
            if c is None:
                continue
            tt = c.snapshot().get("total") or {}
            trades += tt.get("n", 0)
            net += tt.get("net_krw", 0.0)
        if trades >= 5 and net > 0:
            out.append({"key": "coin_info", "level": "info", "from": "", "to": "",
                        "title": f"코인 페이퍼 누적 +{_man(net)} ({int(trades)}건)",
                        "detail": "코인은 아직 가상 매매만 합니다. 실거래가 연결되기 전까지는 자금을 옮길 대상이 아닙니다.",
                        "why": [], "action": None})

        now = time.time()
        dm = self.state["dismissed"]
        for k in [k for k, until in dm.items() if until < now]:
            dm.pop(k, None)
        self.items = [i for i in out if i["key"] not in dm]
        self.at = now
        return self.items

    def _judge_capital(self, kr, us, kr_bp: float, fx: float) -> dict | None:
        """내 자산(국내·미국 현금 + 계좌의 모든 보유 종목 평가액)으로 시장별 운용 금액을 정한다. 국내 실거래일 때만.
        1) 비상금(50만원 또는 자산의 10%)을 남기고  2) 국내를 검증 구간 바닥(300만원)까지
        3) 미국은 $700(두 종목 나눠 사기 최소)이 될 때만 $3,000 까지  4) 그 위로 남는 돈은 절반만 단타로 키우고
        (국내 2/3 · 미국 1/3, 검증 상한까지) 나머지는 장기 모으기에 둔다  5) 단타 합계는 자산의 60% 를 넘지 않는다.
        각 시장 목표는 그 시장에서 바로 쓸 수 있는 돈(현금 + 봇 보유)을 넘지 않게 자른다 (주식으로 묶인 돈은 팔지 않는다).
        최근 성적이 약한 시장은 늘리지 않는다. 올리는 제안만 한다 (줄이기는 주문가능보다 클 때 엔진이 따로 알린다).
        돈을 옮기거나 환전하지 않는다. 결과는 각 시장 운용 금액 아래 알림으로만 보인다."""
        if kr is None or kr.mode != "live" or not kr_bp:
            return None
        us_on = us is not None and us.mode == "live" and fx > 0
        kr_av = kr._avail_capital(kr_bp)
        ka = kr.account
        kr_stock = max(float(ka.get("stock_value") or 0.0), kr_av - kr_bp)    # 봇 보유는 둘 중 한 번만 센다
        kr_assets = kr_bp + kr_stock
        us_assets_usd = us_av = 0.0
        if us is not None and fx > 0:
            ua = us.account
            us_bp = float(ua.get("buying_power") or 0.0)
            us_av = us._avail_capital(us_bp) if us_on else us_bp
            us_assets_usd = us_bp + max(float(ua.get("stock_value") or 0.0), us_av - us_bp)
        total = kr_assets + us_assets_usd * fx
        buffer = max(PLAN_BUFFER_MIN, total * PLAN_BUFFER_PCT)
        usable = max(0.0, total - buffer)
        parts = [f"국내 현금 {_man(kr_bp)}"]
        if kr_stock >= 10_000:
            sub = [f"{n} {_man(float(ka.get(k) or 0))}" for n, k in (("장기", "stock_saver"), ("직접", "stock_other"), ("단타", "stock_bot"))
                   if float(ka.get(k) or 0) >= 10_000]
            parts.append(f"국내 주식 {_man(kr_stock)}" + (f" ({' · '.join(sub)})" if sub else ""))
        if us_assets_usd >= 1:
            parts.append(f"미국 ${us_assets_usd:,.0f}")
        why = [f"내 자산 {_man(total)} ({' · '.join(parts)}) − 비상금 {_man(buffer)}"]
        def ladder(u: float, grow_share: float) -> tuple[float, float, float]:
            k = min(u, VALIDATED[0])
            r, us_ = u - k, 0.0
            if us_on and r >= US_MIN * fx:
                us_ = min(r, US_BASE * fx)
                r -= us_
            elif us_on and u >= US_MIN * fx + KR_SMALL_MIN:
                # 미국을 실거래로 켜 둔 상태에서 두 바닥을 다 못 채우면: 국내를 조금 덜 채우고 미국 최소부터 맞춘다
                us_, k, r = US_MIN * fx, u - US_MIN * fx, 0.0
            g = r * grow_share
            ks = KR_SHARE if us_ > 0 else 1.0
            k = min(k + g * ks, VALIDATED[1])
            if us_ > 0:
                us_ = min(us_ + g * (1 - ks), US_MAX * fx)
            return k, us_, r
        budget = min(usable, total * DT_MAX_SHARE)
        kr_t, us_t, rest = ladder(usable, GROW_SHARE)
        if kr_t + us_t > budget:
            kr_t, us_t, rest = ladder(budget, 1.0)
            why.append(f"단타 합계는 자산의 {DT_MAX_SHARE * 100:.0f}%까지")
        elif rest > 0:
            why.append(f"바닥을 채우고 남는 {_man(rest)} 중 절반만 단타로 키우고 나머지는 장기 모으기 몫")
        if us_on and us_t == 0:
            why.append(f"미국은 ${US_MIN:,}부터 두 종목에 나눠 살 수 있어, 그 전에는 국내를 먼저 채웁니다 (미국 페이퍼 권장)")
        need_us = max(0.0, us_t - us_av * fx)            # 미국 목표를 채우려면 국내 현금에서 환전할 몫
        kr_room = max(0.0, kr_av - need_us)
        if kr_t > kr_room:
            why.append(f"국내 바로 쓸 수 있는 돈이 {_man(kr_room)}이라 그만큼만 (주식으로 묶인 돈은 팔지 않음"
                       + (", 미국 환전 몫 제외)" if need_us else ")"))
            kr_t = kr_room
        # 실제로 쓰일 합계: 줄이자고 하지 않으므로 지금 운용 금액이 목표보다 크면 그대로 남는다
        kr_eff = max(kr_t, float(kr.s.risk.capital))
        us_eff = max(us_t, float(us.s.risk.capital) * fx) if us_on else 0.0
        why.append(f"단타 합계 {_man(kr_eff + us_eff)} = 자산의 {(kr_eff + us_eff) / total * 100:.0f}%" if total else "")
        why = [w for w in why if w]
        out = {"total": total, "buffer": buffer, "why": why, "targets": {}}
        now = time.time()
        for e, tgt_krw in ((kr, kr_t), (us, us_t)):
            if e is None or (e is us and not us_on):
                continue
            to = e._round_cap(tgt_krw if e is kr else tgt_krw / fx)
            cur = float(e.s.risk.capital)
            ed = edge_of(e)
            if ed["grade"] == "약함" or ed["slow"]:
                continue                       # 성적이 약한 시장은 늘리지 않는다
            if to <= cur:
                # 줄이는 제안은 하지 않는다 (운용 금액이 주문가능보다 크면 엔진의 '맞추기' 알림이 따로 뜬다)
                out["targets"][e.market] = cur
                continue
            out["targets"][e.market] = to
            changed = float(e.db.kv_get(f"cap_changed_at:{e.market}", 0, shared=True) or 0)
            step = max(cur * CAP_CHANGE, 300_000 if e is kr else 200)
            if e.s.risk.capital_max:
                # '최대'(주문가능 전부) 설정: 운용 금액을 올릴 필요는 없고, 돈이 모자라면 채우라는 알림만
                avail = kr_av if e is kr else us_av
                # 미국은 국내 현금을 환전해 채우는 것이라 총자산이 그대로 → 목표도 그대로 (차이만큼이 정답)
                need = (to - avail) * (fx if e is us else 1.0) if to > avail * 1.02 else 0.0
                if need >= 10_000:                     # 1만원 미만 차이는 알리지 않는다
                    money = (lambda v: f"{v:,.0f}원") if e is kr else (lambda v: f"${v:,.0f}")
                    out[e.market] = {"kind": "plan", "to": None,
                                     "title": f"{'미국' if e is us else '국내'} 계좌에 약 {_man(need)} 채우기 (내 자산 기준 목표 {money(to)})",
                                     "why": " · ".join(why) + (f". 운용 금액이 '최대'라 달러가 들어오면 그대로 {money(to)}로 운용합니다"
                                                               + (" (전체 탭 환전 판단)" if e is us else ""))}
                continue
            if to - cur < step or now - changed < CAP_COOLDOWN_S:
                continue
            money = (lambda v: f"{v:,.0f}원") if e is kr else (lambda v: f"${v:,.0f}")
            avail = kr_av if e is kr else us_av
            res = {"kind": "plan", "to": to, "title": f"운용 금액을 {money(to)}로 올리기 (내 자산 기준)",
                   "why": " · ".join(why) + f". 지금 {money(cur)}"}
            if to > avail * 1.02:
                need = (to - avail) * (fx if e is us else 1.0)
                res["to"] = None
                res["why"] += (f". 미국 주문가능이 ${avail:,.0f}이라 약 {_man(need)}을 달러로 바꾼 뒤 적용할 수 있습니다 (전체 탭 환전 판단)"
                               if e is us else f". 주문가능이 {money(avail)}이라 입금 후 적용할 수 있습니다")
            out[e.market] = res
        return out

    def _judge_fx(self, us, f: dict, kr_bp: float, fx: float, fxv: dict | None, target: float | None = None) -> dict:
        lvl = f["levels"][0] if f["levels"] else None
        if target:                       # 총액 계획이 정한 미국 목표가 있으면 그 금액까지 채우는 환전으로
            lvl = {"capital": target, "ok": next((lv["ok"] for lv in reversed(f["levels"]) if lv["capital"] <= target), f["ok"])}
        us_bp = us.account.get("buying_power") or 0.0
        need_usd = max(0.0, lvl["capital"] - us_bp) if lvl else 0.0
        ed = edge_of(us)
        if f.get("n"):
            why = [f"운용 금액 ${f['capital']:,.0f} → 오늘 후보 {f['n']}종목 중 {f['ok']}종목만 1주라도 살 수 있음"
                   + (f", ${lvl['capital']:,.0f} 이면 {lvl['ok']}종목" if lvl else "")]
        else:
            why = [f"미국 주문가능 ${us.account.get('buying_power') or 0:,.0f} → 내 자산 기준 목표 ${lvl['capital']:,.0f}"
                   + " (두 종목에 나눠 사려면 $700 부터)" if lvl else "미국 운용 금액이 작습니다"]
        why.append(f"미국 단타 실거래 {ed['n']}건 · {ed['grade']}" + (f" (최근 손익비 {ed['pf20']})" if ed["n"] >= 10 else " → 백테스트 19거래일 +2.2% 기준"))
        base = {"key": "us_short", "from": "국내 주문가능", "to": "미국 단타",
                "action": {"kind": "open", "market": "US", "label": "미국 탭 열기"}}
        if ed["grade"] == "약함":
            return {**base, "level": "warn", "title": "미국 환전 보류",
                    "detail": "미국 단타 최근 성적이 약해 돈을 더 넣을 근거가 부족합니다. 성적이 회복되면 다시 판단합니다.",
                    "why": why + [ed["slow"] or f"최근 손익비 {ed['pf20']} < 1"]}
        krw = need_usd * fx if fx else 0.0
        self._us_need_krw = max(self._us_need_krw, krw)                 # 장기 계획에서 이 돈은 빼 둔다 (같은 돈을 두 번 쓰지 않게)
        if not lvl or not fx or kr_bp < krw * 1.2:
            return {**base, "level": "move", "from": "입금", "title": "미국 운용 금액이 작습니다",
                    "detail": "국내 주문가능도 넉넉하지 않습니다. 토스 앱에서 달러를 채운 뒤 미국 탭 운용 금액을 올리세요.", "why": why}
        share = krw / kr_bp if kr_bp else 1.0
        # 환전 방법: 금액이 크거나(국내 주문가능의 30% 이상) 환율이 20일 평균보다 높으면 나눠서
        days = 1
        if fxv:
            gap = fxv["gap"]
            why.append(f"오늘 {fxv['now']:,.1f}원 · 20일 평균 {fxv['ma20']:,.1f}원 ({'+' if gap >= 0 else ''}{gap:,.1f}원) · "
                       f"1년 중 아래에서 {fxv['pct1y'] * 100:.0f}% 위치 ({fxv['lo1y']:,.0f}~{fxv['hi1y']:,.0f}원)")
            if gap > 0:
                days = 5
        if share >= 0.3:
            days = max(days, 5)
            why.append(f"국내 주문가능의 {share * 100:.0f}%를 바꾸는 큰 금액")
        why.append("환율 방향은 과거 23년 동안 맞힐 수 없었음 → 시점 대신 나눠 바꿔 운의 차이를 줄임 (흩어짐 282bp → 162bp)")
        if days == 1:
            title = f"지금 환전: 약 {_man(krw)} (${need_usd:,.0f})"
            how = "오늘 한 번에 바꿔도 됩니다 (환율이 20일 평균 아래이고 금액이 크지 않음)."
        else:
            per = krw / days
            title = f"환전 {days}거래일 나눠서: 하루 약 {_man(per)}"
            how = f"{days}거래일 동안 하루 약 {per:,.0f}원씩 나눠 바꾸세요."
        return {**base, "level": "move", "title": title,
                "detail": f"국내 주문가능 {_man(kr_bp)} 중 약 {_man(krw)}(${need_usd:,.0f})을 토스 앱에서 달러로 바꾼 뒤 미국 탭 운용 금액을 "
                          f"${lvl['capital']:,.0f} 로 올리세요. {how}", "why": why}

    def _sweep(self, kr) -> dict | None:
        """덜어 두지 않은 국내 단타 수익 중 장기로 옮길 몫 (기본 절반, 성적·규모로 25~75%)."""
        cum = kr.db.cumulative()
        base = float(self.state["swept"].get("KR", 0.0))
        gain = float(cum.get("net") or 0.0) - base
        cap = kr.risk.capital
        if cum.get("trades", 0) < 5 or gain < max(SWEEP_MIN_KRW, cap * SWEEP_MIN_PCT):
            return None
        ed = edge_of(kr)
        share, why = 0.5, [f"덜어 두지 않은 국내 단타 수익 {gain:,.0f}원 (운용 금액의 {gain / cap * 100:.1f}%)"]
        if ed["grade"] == "약함":
            share += 0.25
            why.append(f"단타 최근 성적이 약함 (최근 {ed['recent']}건 손익비 {ed['pf20']}) → 수익을 더 많이 덜어 둠")
        elif ed["grade"] == "좋음" and cap < VALIDATED[0]:
            share -= 0.25
            why.append(f"운용 금액 {_man(cap)}이 작고 단타 성적이 좋음 (손익비 {ed['pf20']}) → 수익 대부분은 단타에 남겨 키움")
        if cap >= VALIDATED[1]:
            share += 0.25
            why.append("운용 금액이 검증된 규모(3,000만원)를 넘음 → 단타는 더 키우지 않음")
        share = min(0.75, max(0.25, share))
        part = gain * share
        return {"gain": gain, "share": share, "part": part, "add": part / SWEEP_DAYS, "why": why, "cum": float(cum.get("net") or 0.0)}

    def _judge_plan(self, kr, sv, kr_bp: float) -> dict | None:
        """장기 모으기 계획 = 바구니(지수·금 세 종목 똑같이) + 하루 금액(쉬는 돈을 1년에 나눔 + 단타 수익 덜어 둘 몫)."""
        if sv.st.get("auto") or kr.s.risk.capital_max:
            # 12-09 버그: 운용 금액 '자동'(주문가능 따라감)이면 단타 = 주문가능 전부로 계산돼 '쉬는 돈 없음 → 모으기 끄기'를
            # 제안했다. 자동일 때는 현금 10% 를 따로 남기고 장기 모으기 하루 금액도 자동으로 정하므로 이 제안을 내지 않는다
            self.state.pop("plan_pending", None)
            return None
        cap = float(kr.s.risk.capital)
        buffer = max(PLAN_BUFFER_MIN, kr_bp * PLAN_BUFFER_PCT)
        idle = kr_bp - cap - buffer - getattr(self, "_us_need_krw", 0.0)
        sw = self._sweep(kr)
        base = max(0.0, idle) / PLAN_DAYS
        amount = int(min(sv.view()["max"], (base + (sw["add"] if sw else 0.0))) // 1000 * 1000)
        v = sv.view()
        cur_amt = v["amount"] if v["on"] else 0
        cur_w = {i["symbol"]: i["weight"] for i in v["basket"] if i["weight"] > 0} if v["on"] else {}
        new_w = {s: w for s, _, w in PLAN_BASKET}
        same_mix = set(cur_w) == set(new_w) and all(abs(cur_w[s] - new_w[s]) < 0.05 for s in new_w)
        if amount < 1000:
            if not v["on"]:
                return None
            # 쉬는 돈이 없는데 모으기가 켜져 있으면: 단타 자금을 깎지 않도록 줄이기·끄기를 제안 (30분 넘게 그럴 때만)
            pend = self.state.get("plan_pending") or {}
            if pend.get("amount") != 0:
                self.state["plan_pending"] = {"amount": 0, "since": time.time()}
                return None
            if time.time() - pend.get("since", time.time()) < PLAN_STABLE_S:
                return None
            title, arg = "장기 모으기 끄기 (쉬는 돈 없음)", {"on": False, "plan": "plan:off"}
            detail = (f"주문가능 {_man(kr_bp)}에서 단타 운용 {_man(cap)}과 비상금 {_man(buffer)}을 빼면 남는 돈이 없습니다. "
                      f"계속 사면 단타에 쓸 돈이 줄어듭니다.")
            why = [f"주문가능 {_man(kr_bp)} − 단타 {_man(cap)} − 비상금 {_man(buffer)} = {_man(idle)}"]
        else:
            if v["on"] and same_mix and abs(amount - cur_amt) <= max(cur_amt * PLAN_CHANGE, 2000):
                self.state.pop("plan_pending", None)
                return None                                          # 지금 계획과 거의 같음 → 제안 없음
            if v["on"]:
                # 이미 수락한 계획을 바꾸는 제안은 신중하게: 오늘 수락했으면 내일까지 기다리고,
                # 같은 금액이 30분 넘게 유지돼야 띄운다 (입금·환전 도중의 잔고로 9,000→6,000→9,000 처럼 오가지 않게)
                if str(v.get("plan_from", "")).endswith(time.strftime("%Y-%m-%d")):
                    return None
                pend = self.state.get("plan_pending") or {}
                if not pend or abs(amount - pend.get("amount", 0)) > max(pend.get("amount", 0) * 0.15, 1000):
                    self.state["plan_pending"] = {"amount": amount, "since": time.time()}
                    return None
                if time.time() - pend.get("since", time.time()) < PLAN_STABLE_S:
                    return None
            dec = self.state.get("declined_plan") or {}
            if dec.get("until", 0) > time.time() and abs(amount - dec.get("amount", 0)) <= dec.get("amount", 0) * 0.5:
                return None                                          # 거절한 계획과 비슷하면 30일 동안 다시 묻지 않음
            mix = " · ".join(f"{n} {w * 100:.0f}%" for _, n, w in PLAN_BASKET)
            title = (f"장기 모으기 시작: 매 거래일 {amount:,}원" if not v["on"]
                     else f"장기 모으기 하루 {cur_amt:,}원 → {amount:,}원" + ("" if same_mix else " · 종목 나누기"))
            detail = f"{mix}. 10시 이후 종목마다 1주가 될 때 사서 그대로 둡니다 (팔지 않음, 단타 손익과 따로)."
            why = []
            if idle > 0:
                why.append(f"쉬는 돈 {_man(idle)} = 주문가능 {_man(kr_bp)} − 단타 운용 {_man(cap)} − 비상금 {_man(buffer)}"
                           + (f" − 미국 환전 몫 {_man(self._us_need_krw)}" if getattr(self, "_us_need_krw", 0) else ""))
                why.append(f"쉬는 돈은 {PLAN_DAYS}거래일(약 1년)에 나눠 넣음 → 하루 {int(base):,}원. 한 번에 넣으면 과거 평균은 더 높았지만 "
                           "넣은 직후 하락하면 손실이 커서 나눠 넣음")
            if sw:
                why += sw["why"] + [f"수익의 {sw['share'] * 100:.0f}%({sw['part']:,.0f}원)를 {SWEEP_DAYS}거래일에 나눠 더함 → 하루 +{int(sw['add']):,}원"]
            why.append("세 종목 똑같이: 2003~2026 5년 구간 61개 모두 5년 뒤 이익, 도중 최대 하락(중앙값) -4.2% "
                       "(국내만이면 -30.5%, 5년 뒤 손실 구간 14%)")
            why.append("사는 시점은 고르지 않음: 낙폭·200일선·급락일·VIX 로 고르는 규칙은 30년 검증에서 매일 같은 금액을 이기지 못함")
            arg = {"on": True, "amount": amount, "basket": [{"symbol": s, "name": n, "weight": w} for s, n, w in PLAN_BASKET],
                   "plan": f"plan:{time.strftime('%Y-%m-%d')}"}
        action = {"kind": "cmd", "market": "KR", "cmd": "save_config", "arg": arg, "label": "수락", "decline": True}
        if sw and arg.get("on"):
            action["sweep"] = sw["cum"]
        return {"key": "hold_plan", "level": "move", "from": "국내 주문가능", "to": "장기 모으기", "title": title,
                "detail": detail, "why": why, "plan": {"amount": arg.get("amount", 0), "on": arg.get("on", False)}, "action": action}

    def decline(self, key: str) -> dict:
        it = next((i for i in self.items if i["key"] == key), None)
        if key == "hold_plan" and it:
            self.state["declined_plan"] = {"amount": (it.get("plan") or {}).get("amount", 0), "until": time.time() + 30 * 86400}
            self._save()
        return self.dismiss(key, 30)

    async def auto_apply(self, engines: dict) -> list[str]:
        """사용자가 '판단에 맡기기'를 켰으면 앱 안에서 할 수 있는 것(장기 모으기 하루 금액)만 자동 적용. 환전은 하지 않는다."""
        if not self.state.get("auto_sweep"):
            return []
        done = []
        for it in list(self.items):
            ac = it.get("action") or {}
            if it["key"] != "hold_plan" or ac.get("kind") != "cmd":
                continue
            e = engines.get(ac["market"])
            if e is None or e.mode != "live":
                continue
            r = await e.command(ac["cmd"], ac["arg"])
            if r.get("ok"):
                if ac.get("sweep") is not None:
                    self.mark_swept("KR", float(ac["sweep"]))
                msg = f"자동 수락: {it['title']}"
                self._note(msg)
                e.log("info", msg, "alloc")
                self.items = [i for i in self.items if i["key"] != it["key"]]
                done.append(msg)
        return done

    def new_for_today(self, day: str) -> list[dict]:
        """오늘 아직 알리지 않은 '옮기기·경고' 판단 (텔레그램은 판단마다 하루 한 번만)."""
        n = self.state["notified"]
        fresh = [i for i in self.items if i["level"] in ("move", "warn") and n.get(i["key"]) != day]
        for i in fresh:
            n[i["key"]] = day
        if fresh:
            self._save()
        return fresh

    def view(self) -> dict:
        return {"items": self.items, "at": self.at, "auto_sweep": bool(self.state.get("auto_sweep")),
                "log": self.state.get("log", [])[:5]}
