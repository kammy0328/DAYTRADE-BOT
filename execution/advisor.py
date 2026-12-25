"""자산 배분 판단 (Claude): 토스 계좌 + 업비트 + 사용자가 적은 보유 현금을 합쳐, 지금 시장과 전략 성적을 보고
어디에 얼마나 둘지 제안하고, 계좌 사이에 돈을 옮겨야 하면(예: 업비트 수익 → 토스 미국 계좌) 알린다.

- 규칙표가 아니라 Claude 가 시장(지수·환율·김프·코인 흐름)과 전략별 실제 성적·검증 상태를 함께 읽고 판단한다.
- 돈을 옮기거나 주문하지는 않는다 (계좌 이동은 은행·토스 앱에서 사용자가 직접). 투자 자문이 아니다.
- 4시간마다(07~24시), 보유 현금을 바꿨을 때, 화면에서 '다시 판단'을 누를 때. 하루 비용은 보통 몇십 원.
- 같은 이동 제안은 하루에 한 번만 알린다.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("advisor")
KST = timezone(timedelta(hours=9))
EVERY_S = 4 * 3600
BUCKETS = ("국내 단타", "미국 단타", "동전주", "코인 현물", "김프 헤지", "장기 모으기", "현금")

SYSTEM = """너는 한 사람의 자동매매 프로그램 안에서 '자산 배분'을 판단하는 도우미다. 한국어로, JSON 으로만 답한다.
입력: 계좌별 잔고(토스 국내 원화·미국 달러·보유 주식, 업비트 원화·코인, 사용자가 적은 보유 현금), 전략별 실제·가상 성적,
각 전략의 검증 상태(리플레이·워크포워드 백테스트), 지금 시장(지수 등락·시장 필터·환율과 추세·김프·코인 30일 흐름).
할 일:
1. 총자산 기준으로 바구니별 목표 비중(%)을 정한다. 바구니는 입력의 '바구니' 목록에 있는 것만 쓴다 (실제 돈으로 도는 것만).
   - 시험 중인 전략(가상으로 도는 것)은 프로그램이 알아서 검증하고 실거래로 올리므로 입력에 없다. 그런 전략이나
     '가상', '페이퍼', '모의', '검증 전' 같은 말은 요약·이유·지켜볼 것 어디에도 쓰지 않는다.
   - 현금은 최소 10% 남긴다. 한 전략이 최근 손실이 크면 줄이고, 꾸준하면 조금 늘리되 한 번에 크게 바꾸지 않는다.
   - 시장 상황(예: 지수 급락·환율 급등·김프 과열)이 비중에 어떻게 반영됐는지 이유에 적는다.
2. 계좌 사이에 돈을 옮겨야 목표에 가까워지면 옮길 것을 적는다 (from → to, 원화 금액, 이유, 급한 정도).
   계좌 이름은 '토스 원화', '토스 달러(미국 주식)', '업비트 원화', '업비트 코인', '보유 현금' 중에서 쓴다.
   토스 원화 ↔ 토스 달러는 환전, 업비트 ↔ 토스는 은행 이체다. 금액은 입력 잔고를 넘지 않게 1만원 단위로.
   작은 차이(총자산의 3% 미만)는 옮기지 않는다.
3. 숫자는 입력에 있는 것만 쓰고 지어내지 않는다. 가격 예측·수익 보장은 하지 않는다.
4. 입력에 '실거래 잠금'이 켜짐으로 있으면 바구니는 장기 모으기와 현금뿐이다. 옮길 돈은 장기 모으기에 실제로 필요한 만큼만 적고
   (입력 '장기 모으기'의 '이번 달 살 돈'·'다음 매수'가 있으면 그 금액 기준), 필요 없으면 옮길 것을 비운다.
JSON 형식:
{"summary": "지금 판단 두세 문장", "targets": [{"bucket": "국내 단타", "pct": 20, "why": "한 줄"}],
 "moves": [{"from": "업비트 원화", "to": "토스 달러(미국 주식)", "krw": 300000, "urgency": "지금|이번 주|여유 있을 때", "why": "한 줄"}],
 "watch": ["지켜볼 것 한 줄"]}"""


SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "targets": {"type": "array", "items": {"type": "object", "properties": {
            "bucket": {"type": "string"}, "pct": {"type": "number"}, "why": {"type": "string"}},
            "required": ["bucket", "pct", "why"]}},
        "moves": {"type": "array", "items": {"type": "object", "properties": {
            "from": {"type": "string"}, "to": {"type": "string"}, "krw": {"type": "number"},
            "urgency": {"type": "string"}, "why": {"type": "string"}},
            "required": ["from", "to", "krw", "urgency", "why"]}},
        "watch": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "targets", "moves", "watch"],
}


# 12-09: 자산배분 판단은 실제 돈만 다룬다. 가상 매매(페이퍼·검증 중 전략)는 프로그램이 알아서 시험·승격하므로 말하지 않는다
_PAPER_WORDS = ("가상", "페이퍼", "paper", "모의", "검증 전", "검증되지", "검증을 넘", "실거래로 바뀌", "실거래 전환")


def strip_paper(text: str) -> str:
    """가상 매매 이야기가 든 문장만 뺀다."""
    import re
    parts = re.split(r"(?<=[.!?。])\s+", str(text or "").strip())
    keep = [x for x in parts if x and not any(w in x.lower() for w in _PAPER_WORDS)]
    return " ".join(keep).strip()


def _now_kst() -> datetime:
    return datetime.now(KST)



def live_buckets(engines: dict, penny=None, hub=None, trend=None) -> list[str]:
    """실제 돈으로 도는 바구니만. 가상으로 시험 중인 것은 실거래로 올라가면 저절로 들어온다.
    12-25: 실거래 잠금 중에는 단타·동전주·추세·코인이 실제로 사지 않으므로 장기 모으기와 현금만 남긴다
    (잠금 중인데 12-24 에 '국내 단타 약 25만 원 · 미국 단타용 약 8만 원을 토스에 채웁니다' 라고 45만 원 이동을 권했다)."""
    from core.live_lock import live_lock
    if live_lock().on:
        return ["장기 모으기", "현금"]
    out = []
    for m, b in (("KR", "국내 단타"), ("US", "미국 단타")):
        e = engines.get(m)
        if e is not None and getattr(e, "mode", "") == "live":
            out.append(b)
    try:
        if penny is not None and any((penny.view(m) or {}).get("mode") == "live" for m in ("KR", "US")):
            out.append("동전주")
    except Exception:  # noqa: BLE001
        pass
    try:
        if trend is not None and any(trend.book(m).get("mode") == "live" for m in ("KR", "US")):
            out.append("중기 추세")
    except Exception:  # noqa: BLE001
        pass
    try:
        if hub is not None and any(x.get("mode") == "live" for x in hub.spot.view()["coins"].values()):
            out.append("코인 현물")
    except Exception:  # noqa: BLE001
        pass
    return out + ["장기 모으기", "현금"]

class Advisor:
    def __init__(self, data_dir: Path, runner):
        self.path = Path(data_dir) / "advisor.json"
        self.r = runner
        self.st: dict = {"cash": 0.0, "cash_note": "", "last": None, "at": 0.0, "sent": {}, "facts_at": 0.0}
        self.running = False
        self.error = ""
        try:
            self.st.update(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.st, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("배분 판단 저장 실패: %s", e)

    # ------------------------------------------------------------------ 사용자 입력
    def set_cash(self, amount: float, note: str = "") -> dict:
        if not 0 <= amount <= 1e12:                           # nan 은 어떤 비교도 거짓이라 예전 식(< 0 or > 1e12)을 그냥 지나갔다
            return {"ok": False, "msg": "금액을 확인해 주세요"}
        self.st["cash"], self.st["cash_note"] = float(round(amount, -3)), str(note or "")[:40]
        self.st["at"] = 0.0                                   # 다음 점검 때 바로 다시 판단
        self._save()
        return {"ok": True, "msg": f"보유 현금 {self.st['cash']:,.0f}원으로 바꿨습니다. 배분을 다시 판단합니다"}

    # ------------------------------------------------------------------ 자료 모으기
    async def facts(self) -> dict:
        r = self.r
        engines = dict(getattr(r, "engines", {}) or {})
        from execution.asset_track import current
        cur = current(engines) or {}
        fx = cur.get("fx")
        holds = cur.get("holds") or {}
        kr_stock = sum(q * p for k, (q, p, _) in holds.items() if k.startswith("KR:"))
        us_stock = sum(q * p for k, (q, p, _) in holds.items() if k.startswith("US:"))
        toss = {"원화 현금": round(cur.get("cash_krw") or 0), "달러 현금(원화 환산)": round((cur.get("usd") or 0) * (fx or 0)),
                "국내 주식": round(kr_stock), "미국 주식(원화 환산)": round(us_stock), "합계": round(cur.get("total") or 0)}
        kr = engines.get("KR")
        sv = getattr(kr, "saver", None) if kr is not None else None
        if sv is not None:
            v = sv.view()
            toss["그중 장기 모으기 평가액"] = round(v["value"])
        upbit = None
        hub = getattr(r, "crypto", None)
        if hub is not None and getattr(hub.upbit, "ready", False):
            try:
                acc = await hub.upbit.accounts()
                px = getattr(hub.spot, "price", {}) or {}
                coins = {c: round(a["balance"] * (px.get(c) or 0)) for c, a in acc.items() if c != "KRW" and px.get(c)}
                upbit = {"원화": round((acc.get("KRW") or {}).get("balance", 0.0)), "코인 평가액": coins,
                         "합계": round((acc.get("KRW") or {}).get("balance", 0.0) + sum(coins.values()))}
            except Exception as e:  # noqa: BLE001
                upbit = {"오류": repr(e)[:80]}
        total = (cur.get("total") or 0) + ((upbit or {}).get("합계") or 0) + self.st["cash"]
        self.parts = {"toss": round(cur.get("total") or 0), "upbit": round((upbit or {}).get("합계") or 0), "cash": round(self.st["cash"])}
        out = {"시각(한국)": _now_kst().strftime("%Y-%m-%d %H:%M"), "총자산(원)": round(total), "토스": toss,
               "업비트": upbit or "키 없음 (설정 > 업비트)", "보유 현금(사용자 입력)": {"원": round(self.st["cash"]), "메모": self.st["cash_note"]},
               "환율": {"지금": fx}}
        al = getattr(r, "alloc", None)
        if al is not None:
            try:
                out["환율"].update({k: v for k, v in (al.fx_view(fx) or {}).items() if k in ("now", "avg", "pct", "lo", "hi", "note")})
            except Exception:  # noqa: BLE001
                pass
        # 전략별 성적 (대시보드 줄과 같은 숫자)
        try:
            from coin.overview import build_overview
            ui = getattr(r, "ui", None)
            ov = build_overview(ui._all_engines() if ui is not None else engines, getattr(r, "coin", None), [],
                                lanes=(hub.spot, hub.fut) if hub is not None else None)
            out["전략별 성적"] = [{"전략": x["label"], "오늘": round(x.get("today") or 0), "누적": round(x.get("cum") or 0),
                                "거래": x.get("trades"), "이긴 거래": x.get("wins"), "운용 금액": round(x.get("capital") or 0)}
                               for x in ov["rows"] if x.get("kind") == "live"]      # 실제 돈으로 도는 것만
        except Exception as e:  # noqa: BLE001
            out["전략별 성적"] = f"읽지 못함 {e!r}"[:80]
        # 검증 상태 · 시장
        mk = {}
        for m, e in engines.items():
            try:
                reg = e.regime.to_dict()
                mk[m] = {"장 상태": e.phase.label, "지수": [{k: c.get(k) for k in ("name", "chg")} for c in (reg.get("cards") or [])],
                         "시장 필터 잠금": reg.get("locked"), "이유": reg.get("reason")}
                if getattr(e, "mode", "") == "live":
                    mk[m]["오늘 전략"] = e.auto_label()
            except Exception:  # noqa: BLE001
                continue
        out["시장"] = mk
        pl = getattr(r, "penny", None)
        buckets = live_buckets(engines, pl, hub, getattr(self.r, "trend", None))
        out["바구니"] = buckets
        from core.live_lock import live_lock
        if live_lock().on:
            out["실거래 잠금"] = ("켜짐: 단타·동전주·추세·코인은 실제 매수를 하지 않는다. 지금 실제 돈이 필요한 곳은 장기 모으기뿐이다. "
                             "사용자가 직접 풀기 전에는 그 바구니들에 돈을 두거나 옮기자고 하지 않는다.")
            if isinstance(out.get("전략별 성적"), list):       # 잠긴 바구니의 지난 성적으로 비중을 정하지 않게
                out["전략별 성적"] = [x for x in out["전략별 성적"] if "모으기" in str(x.get("전략", ""))]
        if "동전주" in buckets:
            out["동전주"] = {m: {k: (pl.view(m) or {}).get(k) for k in ("capital",)} for m in ("KR", "US")
                          if (pl.view(m) or {}).get("mode") == "live"}
        if "코인 현물" in buckets:
            lanes = {}
            try:
                v = hub.spot.view()
                lanes = {c: {"전략": x["label"], "누적": round(x["total"]["net_krw"]), "지금가": x["price"]}
                         for c, x in v["coins"].items() if x.get("mode") == "live"}
            except Exception:  # noqa: BLE001
                pass
            if getattr(hub, "trend30", None):
                lanes["코인 30일 흐름(%)"] = {c: round(ch * 100, 1) for c, ch in hub.trend30.items()}
            if getattr(hub, "trend_cl", None):
                import time as _time
                # 연구(research/crypto/README 6절): 200일선 아래에선 매수 거래 평균이 0 근처, 위에선 뚜렷이 플러스
                lanes["코인 장기 추세"] = {c: hub.trend_ok(c, _time.time())[1] for c in hub.trend_cl}
            out["코인 현물"] = lanes
        if sv is not None:
            v = sv.view()
            out["장기 모으기"] = {"켜짐": v["on"], "매 거래일 금액": v["amount"], "넣은 돈": round(v["invested"]),
                              "평가액": round(v["value"]), "바구니": [f"{i['name']} {i['weight'] * 100:.0f}%" for i in v["basket"] if i["weight"] > 0]}
            mp = v.get("month") or {}
            if mp.get("text"):                        # 12-25: 실제로 계좌에서 나갈 돈 (옮길 돈은 이 금액 기준으로)
                out["장기 모으기"].update({"이번 달 살 돈": mp.get("need"), "토스 주문가능": mp.get("available"),
                                      "이번 달 더 넣을 돈": round(mp.get("deposit") or 0), "다음 매수": mp.get("next"),
                                      "계획": mp["text"]})
        return out

    # ------------------------------------------------------------------ 판단
    def due(self, now: float | None = None) -> bool:
        now = now or time.time()
        h = _now_kst().hour
        return not self.running and 7 <= h < 24 and now - float(self.st.get("at") or 0) >= EVERY_S

    async def run(self, claude, force: bool = False) -> dict:
        if self.running:
            return {"ok": False, "msg": "판단하는 중입니다"}
        if claude is None or not getattr(claude, "ready", False):
            self.error = "Claude API 키가 없어 배분 판단을 할 수 없습니다 (설정 > AI·재료)"
            return {"ok": False, "msg": self.error}
        if not force and not self.due():
            return {"ok": False, "msg": "아직 다시 판단할 때가 아닙니다"}
        self.running = True
        try:
            facts = await self.facts()
            from intel.claude_api import MODEL_SMART
            res = await claude.ask_json(SYSTEM, "지금 상태 (JSON):\n" + json.dumps(facts, ensure_ascii=False, default=str),
                                        MODEL_SMART, 3000, "advisor", schema=SCHEMA)
            if not isinstance(res, dict) or not res.get("targets"):
                self.error = getattr(claude, "last_error", "") or "판단을 읽지 못했습니다"
                self.st["at"] = time.time() - EVERY_S + 1800     # 30분 뒤 다시
                self._save()
                return {"ok": False, "msg": self.error}
            res = self._clean(res, facts, facts.get("바구니"))
            self.st["last"] = {**res, "at": time.time(), "total": facts.get("총자산(원)"), "parts": getattr(self, "parts", None)}
            self.st["at"] = time.time()
            self.error = ""
            self._save()
            return {"ok": True, "result": self.st["last"], "alerts": self._new_alerts(res)}
        finally:
            self.running = False

    @staticmethod
    def _clean(res: dict, facts: dict, buckets: list | None = None) -> dict:
        """형식 맞추기: 바구니 이름 · 비중 합 100 · 이동 금액은 1만원 단위 양수. 실제 돈 바구니만, 가상 매매 이야기는 뺌."""
        tg = []
        for t in res.get("targets") or []:
            try:
                b, p = str(t.get("bucket") or "").strip(), float(t.get("pct") or 0)
            except (TypeError, ValueError):
                continue
            if buckets and b not in buckets:
                continue
            if b and p >= 0:
                tg.append({"bucket": b, "pct": p, "why": strip_paper(str(t.get("why") or ""))[:120]})
        tot = sum(t["pct"] for t in tg) or 1.0
        for t in tg:
            t["pct"] = round(t["pct"] / tot * 100, 1)
        mv = []
        for m in res.get("moves") or []:
            try:
                krw = round(float(m.get("krw") or 0), -4)
            except (TypeError, ValueError):
                continue
            if krw <= 0 or not m.get("from") or not m.get("to"):
                continue
            mv.append({"from": str(m["from"])[:30], "to": str(m["to"])[:30], "krw": krw,
                       "urgency": str(m.get("urgency") or "여유 있을 때")[:12], "why": strip_paper(str(m.get("why") or ""))[:140]})
        watch = [strip_paper(str(w))[:120] for w in (res.get("watch") or [])]
        return {"summary": strip_paper(str(res.get("summary") or ""))[:400], "targets": tg, "moves": mv,
                "watch": [w for w in watch if w][:4]}

    def _new_alerts(self, res: dict) -> list[str]:
        """옮길 돈 알림: 같은 방향은 하루 한 번. '여유 있을 때'는 화면에만."""
        now = time.time()
        sent = {k: v for k, v in (self.st.get("sent") or {}).items() if now - v < 86400}
        out = []
        for m in res["moves"]:
            if m["urgency"].startswith("여유"):
                continue
            key = f"{m['from']}>{m['to']}"
            if key in sent:
                continue
            sent[key] = now
            out.append(f"{m['from']} → {m['to']} {m['krw']:,.0f}원 ({m['urgency']})\n{m['why']}")
        self.st["sent"] = sent
        self._save()
        return out

    def view(self) -> dict:
        last = self.st.get("last")
        if isinstance(last, dict):                 # 예전 판단(가상 매매 이야기 포함)도 화면에선 같은 기준으로
            tg = [{**t, "why": strip_paper(t.get("why", ""))} for t in last.get("targets") or []
                  if not (float(t.get("pct") or 0) == 0 and t.get("bucket") not in ("현금", "장기 모으기"))]
            last = {**last, "summary": strip_paper(last.get("summary", "")), "targets": tg,
                    "watch": [w for w in (strip_paper(x) for x in last.get("watch") or []) if w]}
        return {"cash": self.st["cash"], "cash_note": self.st["cash_note"], "last": last,
                "running": self.running, "error": self.error, "next_in": max(0, EVERY_S - (time.time() - float(self.st.get("at") or 0)))}
