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
SWEEP_MIN_KRW = 50_000
SWEEP_MIN_PCT = 0.05
VALIDATED = (3_000_000, 30_000_000)        # 백테스트 기준 구간 (원)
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

        # 1. 미국 운용 금액 부족 → 환전할지, 언제·어떻게
        if us is not None:
            f = us.fund_view()
            if f and f["short"]:
                out.append(self._judge_fx(us, f, kr_bp, fx, fxv))

        # 2. 국내 단타 수익 → 얼마나 장기로 덜어 둘지
        sv = getattr(kr, "saver", None) if kr is not None else None
        if kr_live and sv is not None:
            it = self._judge_sweep(kr, sv)
            if it:
                out.append(it)

        # 3. 국내 쉬는 돈 (장기 모으기가 꺼져 있을 때만)
        if kr_live and sv is not None and not sv.st["on"]:
            cap = kr.risk.capital
            idle = kr_bp - cap
            if kr_bp > cap * 3 and idle >= 1_000_000:
                out.append({"key": "kr_idle", "level": "info", "from": "국내 주문가능", "to": "장기 모으기",
                            "title": f"국내 쉬는 돈 {_man(idle)}",
                            "detail": f"주문가능 {_man(kr_bp)} 중 단타 운용 금액은 {_man(cap)}입니다. 쓰지 않는 돈을 매 거래일 "
                                      f"조금씩 지수·금 ETF 로 모으는 장기 모으기를 켤 수 있습니다 (기본 꺼짐).",
                            "why": ["장기 모으기는 시점을 고르지 않고 매일 같은 금액이 과거 30년 검증에서 가장 나았음"],
                            "action": {"kind": "open", "view": "hold", "label": "장기 탭 열기"}})

        # 운용 금액 조정 (운용 금액 아래 알림과 같은 판단을 여기에도: 텔레그램 하루 한 번)
        for m, e in engines.items():
            fn = getattr(e, "capital_advice", None)
            a = fn() if fn else None
            if not a or a["kind"] == "deposit":          # 입금·환전 안내는 위 환전 판단이 맡는다
                continue
            out.append({"key": f"cap_{m}_{a['kind']}", "level": "move", "from": "", "to": "",
                        "title": f"{e.prof.label} {a['title']}", "detail": a["why"], "why": [],
                        "action": {"kind": "cmd", "market": m, "cmd": "set_capital", "arg": a["to"], "label": "적용"}})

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

    def _judge_fx(self, us, f: dict, kr_bp: float, fx: float, fxv: dict | None) -> dict:
        lvl = f["levels"][0] if f["levels"] else None
        us_bp = us.account.get("buying_power") or 0.0
        need_usd = max(0.0, lvl["capital"] - us_bp) if lvl else 0.0
        ed = edge_of(us)
        why = [f"운용 금액 ${f['capital']:,.0f} → 오늘 후보 {f['n']}종목 중 {f['ok']}종목만 1주라도 살 수 있음"
               + (f", ${lvl['capital']:,.0f} 이면 {lvl['ok']}종목" if lvl else "")]
        why.append(f"미국 단타 실거래 {ed['n']}건 · {ed['grade']}" + (f" (최근 손익비 {ed['pf20']})" if ed["n"] >= 10 else " → 백테스트 19거래일 +2.2% 기준"))
        base = {"key": "us_short", "from": "국내 주문가능", "to": "미국 단타",
                "action": {"kind": "open", "market": "US", "label": "미국 탭 열기"}}
        if ed["grade"] == "약함":
            return {**base, "level": "warn", "title": "미국 환전 보류",
                    "detail": "미국 단타 최근 성적이 약해 돈을 더 넣을 근거가 부족합니다. 성적이 회복되면 다시 판단합니다.",
                    "why": why + [ed["slow"] or f"최근 손익비 {ed['pf20']} < 1"]}
        krw = need_usd * fx if fx else 0.0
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

    def _judge_sweep(self, kr, sv) -> dict | None:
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
            why.append(f"단타 최근 성적이 약함 (최근 {ed['recent']}건 손익비 {ed['pf20']}) → 더 많이 덜어 둠")
        elif ed["grade"] == "좋음" and cap < VALIDATED[0]:
            share -= 0.25
            why.append(f"운용 금액 {_man(cap)}이 작고 단타 성적이 좋음 (손익비 {ed['pf20']}) → 단타에 남겨 복리로 키움")
        if cap >= VALIDATED[1]:
            share += 0.25
            why.append("운용 금액이 검증된 규모(3,000만원)를 넘음 → 단타는 더 키우지 않음")
        share = min(0.75, max(0.25, share))
        part = gain * share
        add = max(1000, int(part / SWEEP_DAYS // 1000 * 1000))
        v = sv.view()
        cur = v["amount"] if v["on"] else 0
        new_amt = min(v["max"], cur + add)
        why.append("장기 쪽 매수 시점은 고르지 않음 (과거 검증상 매일 같은 금액이 가장 나음) → 20거래일에 고르게 나눔")
        if cap < VALIDATED[0] and share < 0.5:
            keep = gain - part
            why.append(f"남는 {keep:,.0f}원은 단타 운용 금액에 더하면 됩니다 (지금 {cap:,.0f}원)")
        return {"key": "kr_sweep", "level": "move", "from": "국내 단타 수익", "to": "장기 모으기",
                "title": f"국내 단타 수익의 {share * 100:.0f}%({_man(part)})를 장기로",
                "detail": f"{SWEEP_DAYS}거래일 동안 {v['name']} 에 나눠 넣어 단타 손실 위험에서 떼어 둡니다. "
                          f"장기 모으기 하루 금액 {cur:,}원 → {new_amt:,}원.",
                "why": why,
                "action": {"kind": "cmd", "market": "KR", "cmd": "save_config", "arg": {"on": True, "amount": new_amt},
                           "label": "하루 금액 올리기", "sweep": float(cum.get("net") or 0.0)}}

    async def auto_apply(self, engines: dict) -> list[str]:
        """사용자가 '판단에 맡기기'를 켰으면 앱 안에서 할 수 있는 것(장기 모으기 하루 금액)만 자동 적용. 환전은 하지 않는다."""
        if not self.state.get("auto_sweep"):
            return []
        done = []
        for it in list(self.items):
            ac = it.get("action") or {}
            if it["key"] != "kr_sweep" or ac.get("kind") != "cmd":
                continue
            e = engines.get(ac["market"])
            if e is None or e.mode != "live":
                continue
            r = await e.command(ac["cmd"], ac["arg"])
            if r.get("ok"):
                self.mark_swept("KR", float(ac["sweep"]))
                msg = f"자동 적용: {it['title']} (하루 {ac['arg']['amount']:,}원)"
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
