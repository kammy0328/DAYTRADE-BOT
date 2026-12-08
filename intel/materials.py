"""감시 종목 재료: 뉴스·공시를 모아 Claude 가 단기 재료로서 호재·악재를 판단한다 (기록·표시만, 매매 판단에는 아직 쓰지 않음).

흐름 (엔진에서 10초마다 불리지만 안에서 간격을 지킨다)
- 국내 공시(DART): 2분마다 오늘 공시를 받아 종목별로 모음
- 대상 종목: 보유 → 매수 대기 → 필터 통과 감시 → 나머지 감시, 최대 12종목
- 종목별 뉴스·공시 확인: 보유·매수 대기 5분, 나머지 10분마다
- 새 항목이 생긴 종목만 Claude(Haiku)에 물어 판단 (같은 항목은 다시 묻지 않는다, 하루 판단 파일에 남김)
- 판단이 바뀌면 일지(journal)에 'material' 로 기록 → 몇 주 뒤 '재료 있는 돌파 vs 없는 돌파' 결과 비교의 자료
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import aiohttp

from intel.claude_api import MODEL_FAST, Claude
from intel.sources import Dart, Edgar, NaverNews

log = logging.getLogger("intel")

LABELS = ("호재", "악재", "중립", "무관")
MAX_TARGETS = 12
DART_EVERY_S = 120
SYSTEM = (
    "너는 주식 단타 보조 분석가다. 주어진 종목의 최근 뉴스·공시 제목과 요약만 보고, 오늘~며칠 안의 주가 재료로서 판단한다.\n"
    "- label: 호재(주가에 좋은 새 재료) / 악재(나쁜 재료) / 중립(영향 작거나 섞임) / 무관(종목과 상관없는 기사뿐)\n"
    "- strength: 0~3 (3 = 상한가급 대형 재료: 대형 공급계약·인수합병·임상 성공·실적 서프라이즈 등)\n"
    "- risk: 유상증자·전환사채(CB)·신주인수권(BW)·감자·거래정지·불성실공시·횡령·배임·감사의견 문제·상장폐지 사유처럼 "
    "단타에서 피해야 할 공시가 있으면 true\n"
    "- kind: 공급계약 / 실적 / 증자·CB / 지분·인수 / 임상·허가 / 정책·테마 / 규제·소송 / 기타 중 하나\n"
    "- summary: 무엇 때문인지 25자 이내 한국어, why: 판단 근거 60자 이내\n"
    "모르면 중립, 과장하지 않는다. 투자 권유가 아니라 분류다. JSON 객체 하나만 답한다:\n"
    '{"label":"","strength":0,"risk":false,"kind":"","summary":"","why":""}'
)


class Materials:
    def __init__(self, eng):
        self.e = eng
        sec, it = eng.s.secrets, eng.s.intel
        self.market = eng.market
        data_dir = Path(eng.s.db_path).parent
        self.path = data_dir / f"materials_{self.market.lower()}.json"
        self.claude = Claude(sec.anthropic_api_key, data_dir / "claude_usage.json", it.budget_usd)
        self.dart = Dart(sec.dart_api_key) if self.market == "KR" else None
        self.news = NaverNews(sec.naver_client_id, sec.naver_client_secret) if self.market == "KR" else None
        self.edgar = Edgar(it.sec_email, data_dir) if self.market != "KR" else None
        self.items: dict[str, dict] = {}      # sym -> {"items": [...], "judged": [ids], "j": 판단, "at": 마지막 확인}
        self.day = ""
        self._session: aiohttp.ClientSession | None = None
        self._dart_at = 0.0
        self._load()

    # ------------------------------------------------------------------ 상태
    @property
    def sources_ready(self) -> bool:
        return any(x is not None and x.ready for x in (self.dart, self.news, self.edgar))

    @property
    def on(self) -> bool:
        return bool(self.e.s.intel.materials) and self.sources_ready

    def status(self) -> dict:
        errs = [x.error for x in (self.dart, self.news, self.edgar) if x is not None and x.error]
        if self.claude.last_error:
            errs.append("Claude: " + self.claude.last_error)
        return {"on": self.on, "claude": self.claude.ready, "claude_error": self.claude.last_error or "", "sources": {
            "dart": bool(self.dart and self.dart.ready), "news": bool(self.news and self.news.ready),
            "sec": bool(self.edgar and self.edgar.ready)}, "errors": errs, "usage": self.claude.usage()}

    def _load(self) -> None:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if d.get("day") == self._today():
            self.day, self.items = d["day"], d.get("items", {})

    def _save(self) -> None:
        try:
            self.path.write_text(json.dumps({"day": self.day, "items": self.items}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def _today(self) -> str:
        return self.e.clock.now().date().isoformat()

    # ------------------------------------------------------------------ 대상 종목
    def targets(self) -> list[tuple[str, str, float]]:
        """(종목, 이름, 확인 간격 초): 보유·매수 대기 먼저."""
        e = self.e
        out: dict[str, tuple[str, float]] = {}
        for p in e.pf.positions.values():
            if p.symbol not in e._inverse() and p.symbol not in e._bull():
                out[p.symbol] = (p.name, 300)
        watch = list(e.scanner.watch.values())
        for w in watch:
            if not w.blocked:
                out.setdefault(w.symbol, (w.name, 300 if getattr(w, "ready", False) else 600))
        for w in watch:
            out.setdefault(w.symbol, (w.name, 600))
        return [(s, n, iv) for s, (n, iv) in list(out.items())[:MAX_TARGETS]]

    # ------------------------------------------------------------------ 한 번 돌기
    async def tick(self) -> None:
        if not self.on:
            return
        now = self.e.clock.now()
        if self._today() != self.day:
            self.day, self.items = self._today(), {}
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        if self.dart is not None and self.dart.ready and time.monotonic() - self._dart_at >= DART_EVERY_S:
            self._dart_at = time.monotonic()
            await self.dart.poll(self._session, now)
        mono = time.time()
        changed = False
        for sym, name, every in self.targets():
            rec = self.items.setdefault(sym, {"name": name, "items": [], "judged": [], "j": None, "at": 0})
            # 공시는 2분마다 모은 것에서 바로 꺼내고, 뉴스·미국 공시는 간격마다 새로 받는다
            fresh = list(self.dart.for_stock(sym)) if self.dart is not None else []
            if mono - rec["at"] >= every:
                rec["at"] = mono
                if self.news is not None and self.news.ready:
                    fresh += await self.news.search(self._session, name)
                if self.edgar is not None and self.edgar.ready:
                    fresh += await self.edgar.recent(self._session, sym, now)
            known = {x["id"] for x in rec["items"]}
            add = [x for x in fresh if x["id"] not in known]
            if add:
                rec["items"] = (add + rec["items"])[:12]
                changed = True
            new_ids = [x["id"] for x in rec["items"] if x["id"] not in rec["judged"]]
            if new_ids and self.claude.ready:
                j = await self.judge(sym, name, rec["items"])
                if j:
                    old = rec.get("j") or {}
                    rec["j"], rec["judged"] = j, [x["id"] for x in rec["items"]]
                    changed = True
                    if (old.get("label"), old.get("strength"), old.get("risk")) != (j["label"], j["strength"], j["risk"]):
                        self.e.journal.write(now, "material", s=sym, name=name, **{k: j[k] for k in ("label", "strength", "risk", "kind", "summary")},
                                             n=len(rec["items"]), titles=[x["title"] for x in rec["items"][:3]],
                                             px=self.e.last_price(sym))
                        if j["risk"] or j["strength"] >= 2:
                            self.e.log("info", f"재료 {name}: {j['label']}{'·주의' if j['risk'] else ''} ({j['summary']})", "intel")
        if changed:
            self._save()

    async def judge(self, sym: str, name: str, items: list[dict]) -> dict | None:
        w = self.e.scanner.watch.get(sym)
        chg = getattr(w, "change", None)
        payload = {"종목": name, "코드": sym, "시장": "국내" if self.market == "KR" else "미국",
                   "오늘 등락": f"{chg * 100:+.1f}%" if chg is not None else "모름",
                   "자료": [{"종류": x["src"], "시각": x.get("t", ""), "제목": x["title"], **({"요약": x["desc"]} if x.get("desc") else {})}
                          for x in items[:10]]}
        out = await self.claude.ask_json(SYSTEM, json.dumps(payload, ensure_ascii=False), MODEL_FAST, 300, "material")
        return normalize(out)

    # ------------------------------------------------------------------ 화면
    def view(self, sym: str) -> dict | None:
        rec = self.items.get(sym)
        if not rec or not rec["items"]:
            return None
        j = rec.get("j") or {}
        return {"label": j.get("label", ""), "strength": j.get("strength", 0), "risk": bool(j.get("risk")),
                "kind": j.get("kind", ""), "summary": j.get("summary", ""), "why": j.get("why", ""),
                "n": len(rec["items"]), "items": [{k: x.get(k, "") for k in ("src", "t", "title", "link")} for x in rec["items"][:5]]}

    def story(self) -> str:
        """'지금 하는 일'의 재료 줄."""
        if not self.sources_ready:
            return "재료 자료원 키가 없어 확인하지 않습니다 (설정 > AI·재료)."
        if not self.e.s.intel.materials:
            return "재료 확인이 꺼져 있습니다 (설정 > AI·재료)."
        judged = [(r["name"], r["j"]) for r in self.items.values() if r.get("j")]
        seen = sum(1 for r in self.items.values() if r["items"])
        if not judged:
            return f"감시 종목 {seen}개의 뉴스·공시를 받았습니다." + ("" if self.claude.ready else " Claude 키가 없어 제목만 보여 줍니다.")
        cnt = {k: sum(1 for _, j in judged if j["label"] == k) for k in LABELS}
        top = sorted(judged, key=lambda nj: (-int(nj[1]["risk"]), -nj[1]["strength"]))[:3]
        s = f"감시 종목 {len(judged)}개 판단: 호재 {cnt['호재']} · 악재 {cnt['악재']} · 중립 {cnt['중립'] + cnt['무관']}. "
        s += ", ".join(f"{n} {j['label']}{'(주의)' if j['risk'] else ''}: {j['summary']}" for n, j in top if j["summary"])
        u = self.claude.usage()
        return s + f". 오늘 Claude 사용 ${u['usd']:.3f}. 매매 판단에는 아직 쓰지 않고 기록만 합니다."

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        await self.claude.close()


def normalize(out) -> dict | None:
    if not isinstance(out, dict):
        return None
    label = str(out.get("label", "")).strip()
    if label not in LABELS:
        return None
    try:
        strength = max(0, min(3, int(out.get("strength", 0))))
    except (TypeError, ValueError):
        strength = 0
    return {"label": label, "strength": strength, "risk": bool(out.get("risk")),
            "kind": str(out.get("kind", ""))[:12], "summary": str(out.get("summary", ""))[:40], "why": str(out.get("why", ""))[:90]}
