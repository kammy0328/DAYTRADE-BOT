"""화면 '봇에게 묻기': 지금 봇 상태를 모아 Claude 에게 넘기고, 사용자가 묻는 말(왜 안 사나, 오늘 어땠나 등)에 답한다.

- 넘기는 것은 화면에 보이는 상태뿐: 장 상태, 전략, 시장 필터, 감시 종목과 막힌 이유, 보유, 오늘 거래, 오늘 신호, 자산 요약,
  동전주 탭, 장기 모으기, 코인(김프 · 현물 · 선물). 사용자가 보고 있는 화면은 자세히, 나머지는 요약으로.
  키·암호·계좌번호·IP 는 넣지 않는다 (상태 안에 원래 없음, 그래도 한 번 더 걸러 낸다).
- 주문·설정 변경은 하지 않는다. 답만 한다.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from intel.claude_api import MODEL_SMART

SYSTEM = """너는 사용자의 토스증권 단타 자동매매 프로그램 안에 있는 도우미다. 사용자가 봇에 대해 묻는 말에 한국어로 답한다.
- 아래 '지금 상태' JSON 만 근거로 답한다. 상태에 없는 것은 모른다고 말하고, 화면 어디를 보면 되는지 알려 준다.
- '지금 보고 있는 화면'(예: KR, US_P, KR_N 동전주, HOLD 장기 투자, COIN 김프, CSPOT 코인 현물, DASH 대시보드)에 맞춰 답한다.
  상태에는 국내·미국 단타, 동전주 탭, 장기 투자(모으기), 코인(김프 헤지 · 코인 현물 · 코인 선물), 전체 자산이 들어 있다.
- '왜 안 사나' 같은 질문에는 막힌 이유를 구체적으로 짚는다: 장 상태(개장 전·초반 관망·매매 중), 시장 필터 잠금과 그 이유,
  감시 종목이 걸린 조건(거래량 부족=RVOL 이 기준보다 낮음, 등락률 범위 밖, 호가 차이 등), 자동 매매 정지 여부, 운용 금액, 경제 일정 규칙.
- 숫자는 상태에 있는 그대로 쓴다. 지어내지 않는다.
- 짧게: 휴대폰 화면 한 화면 안. 핵심 먼저, 필요하면 '•' 목록. 마크다운 제목·표는 쓰지 않는다. 줄표(–, —)는 쓰지 않는다.
- 사라·팔라 같은 투자 권유나 수익 예측은 하지 않는다. 설정을 바꾸고 싶어 하면 어떤 설정이 무엇을 바꾸는지만 설명하고,
  자동 판단(리플레이 검증)과 후보 페이퍼로 먼저 확인하는 방법을 알려 준다.
- 너는 주문을 내거나 설정을 바꿀 수 없다."""

MAX_CTX = 24_000
MAX_TOKENS = 2_000                # 한국어는 토큰을 많이 써서 900 이면 잘렸다
_SECRET = re.compile(r"(api[_-]?key|secret|token|password|vault|chat_id|account_seq|accountNo)", re.I)


def _strip(o):
    """혹시 섞일 수 있는 민감한 키 이름은 통째로 뺀다."""
    if isinstance(o, dict):
        return {k: _strip(v) for k, v in o.items() if not _SECRET.search(str(k))}
    if isinstance(o, list):
        return [_strip(x) for x in o]
    return o


def _signals_today(journal: Path, n: int = 12) -> list[dict]:
    out = []
    try:
        with journal.open(encoding="utf-8") as f:
            for line in f:
                if '"k": "signal"' not in line and '"k": "entry"' not in line and '"k": "skip"' not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                out.append({k: r.get(k) for k in ("t", "k", "s", "name", "px", "why", "block") if r.get(k) is not None})
    except OSError:
        return []
    return out[-n:]


def engine_state(e, data_dir: Path) -> dict:
    s = e.snapshot(light=True)
    sit = s.get("sit") or {}
    watch = [{k: w.get(k) for k in ("symbol", "name", "price", "change", "rvol", "block", "wait") if w.get(k) not in (None, "")}
             for w in (s.get("watch") or [])[:15]]
    r = s.get("risk") or {}
    from execution.insights import day_blocks
    day = e.day.isoformat()
    jf = data_dir / "journal" / f"{e.market.lower()}_{'live' if e.mode == 'live' else 'paper'}_{day}.jsonl"
    return {
        "시장": s.get("market_label"), "모드": s.get("mode"), "장 상태": s.get("phase_label"), "현지 시각": (s.get("now") or "")[:16],
        "다음 개장": (s.get("next_open") or "")[:16],
        "자동 매매": "실거래 잠금 (실제 매수 없음, 가상 매매만. 설정 > 실거래 잠금에서 사용자가 직접 켜고 끔)" if r.get("live_lock")
        else "정지" if r.get("manual_pause") else "켜짐",
        "오늘 전략": (s.get("auto") or {}).get("label"), "전략 계산 상태": (s.get("auto") or {}).get("status"),
        "신규 진입 마감(현지)": s.get("entry_until"),
        "매수 조건 기준": {"거래량 배수(RVOL) 최소": e.s.scanner.min_rvol,
                       "당일 등락률 범위": [e.s.scanner.change_min, e.s.scanner.change_max],
                       "추격 금지 등락률": e.s.scanner.overheat_block,
                       "시장 필터: 5분봉 20이평 아래 연속 봉수": e.s.regime.below_ma_bars,
                       "시장 필터: 지수 급락 잠금": e.s.regime.index_drop_lock,
                       "호가 차이 최대": e.s.execution.max_spread_pct},
        "운용 금액": r.get("capital"), "주문가능": (s.get("account") or {}).get("buying_power"),
        "위험 관리": {k: r.get(k) for k in ("slow_reason", "safe_mode", "auto_hold", "event_reason", "vol_reason",
                                         "daily_pnl", "max_positions", "kill") if r.get(k) not in (None, "", False, 0)},
        "시장 필터": {"잠금": (s.get("regime") or {}).get("locked"), "이유": (s.get("regime") or {}).get("reason"),
                  "지수": [{k: i.get(k) for k in ("symbol", "change", "below")} for i in (s.get("regime") or {}).get("indices", [])]},
        "지금 상황 요약": sit.get("head"), "설명": sit.get("story"),
        "매수 대기": sit.get("ready"), "관망": sit.get("wait"), "제외(이유별)": sit.get("out"),
        "감시 종목": watch, "보유": s.get("positions"), "걸린 주문": s.get("orders"),
        "오늘 거래": [{k: t.get(k) for k in ("symbol", "name", "entry_time", "exit_time", "net", "reason")}
                  for t in map(dict, e.db.trades_for_day(day)[-10:])],
        "오늘 신호(최근)": _signals_today(jf),
        "오늘 집계": day_blocks(jf),
        "경제 일정": s.get("events"), "자동 제외 종목": s.get("autoblock"),
        "상태 메시지": s.get("status"),
    }


def _brief(e) -> dict:
    """다른 화면의 엔진은 짧게: 장 상태 · 자동 매매 · 전략 · 오늘 손익 · 보유."""
    r = e.risk.to_dict()
    return {"모드": e.mode, "장 상태": e.phase.label, "자동 매매": "정지" if r.get("manual_pause") else "켜짐",
            "오늘 전략": e.auto_label(), "오늘 손익": r.get("pnl"), "오늘 거래 수": len(e.pf.trades),
            "보유": [p.symbol for p in e.pf.positions.values()], "운용 금액": r.get("capital")}


def _saver(runner) -> dict | None:
    kr = (getattr(runner, "engines", {}) or {}).get("KR")
    sv = getattr(kr, "saver", None) if kr is not None else None
    if sv is None:
        return None
    v = sv.view()
    out = {"켜짐": v["on"], "매 거래일 금액": v["amount"], "바구니": [
        {"종목": i["name"], "코드": i["symbol"], "비율": round(i["weight"], 3), "모은 주식": i["shares"],
         "넣은 돈": round(i["invested"]), "평가액": round(i["value"]), "손익": round(i["gain"]), "지금가": i["px"]}
        for i in v["basket"]],
        "넣은 돈 합계": round(v["invested"]), "평가액 합계": round(v["value"]), "손익 합계": round(v["gain"]),
        "매수 횟수": v["n"], "마지막 매수": v["last"], "오늘 산 날": v["done_day"], "메모": v["note"],
        "사는 규칙": ("거래일마다 '매 거래일 금액'을 모은 돈에 더하고, 10시 이후 하루 한 번 산다 (개장 직후 흔들림 피함). "
                  "모은 돈이 목표 비율보다 가장 모자란 종목의 1주 값이 될 때만 1주씩 사고, 모자라면 다음 날로 넘긴다. "
                  "단타 운용 금액 몫은 남겨 두고 그 위의 주문가능 금액으로만 산다. 봇이 같은 종목을 단타 중이거나 자동 매매가 "
                  "꺼져 있으면 기다린다. 파는 일은 없다."),
        "모은 돈 (아직 안 쓴)": round(v["carry"]),
        "오늘 차례": _saver_today(kr, v),
        "계획 출처": v.get("plan_from") or "", "실거래 여부": kr.mode == "live"}
    mp = v.get("month") or {}
    if mp.get("text"):                                # 12-25: 지금 가격·하루 금액으로 미리 돌려 본 계획 (다음 매수 예상 포함)
        out["이번 달 계획 (지금 가격으로 미리 계산)"] = mp["text"]
        out["다음 매수 예상"] = mp.get("next") or "약 1년 안에 살 차례가 없음"
    if v.get("cash"):
        out["입금 안내"] = v["cash"].get("msg")
    al = getattr(runner, "alloc", None)
    if al is not None:
        plan = [i for i in (al.items or []) if str(i.get("key", "")).startswith("plan")]
        if plan:
            out["프로그램 제안(장기 계획)"] = [{k: i.get(k) for k in ("title", "detail", "why")} for i in plan][:2]
    return out


def _saver_today(kr, v: dict) -> str:
    try:
        from execution.saver import START
        now = kr.clock.now()
        day = now.date().isoformat()
    except Exception:  # noqa: BLE001
        return ""
    if not v["on"]:
        return "꺼져 있음"
    if v["done_day"] == day:
        return f"오늘 차례 끝남 ({v['note']})"
    if now.time() < START:
        return f"아직 10시 전이라 기다리는 중 (지금 {now.strftime('%H:%M')})"
    if getattr(kr.phase, "value", "") not in ("TRADING", "NO_NEW_ENTRY"):
        return f"장 상태가 '{kr.phase.label}'이라 기다리는 중"
    return f"10시가 지나 곧 확인 (메모: {v['note']})"


def _coins(runner) -> dict:
    out: dict = {}
    k = getattr(runner, "coin", None)
    if k is not None:
        try:
            sn = k.snapshot()
            out["김프 헤지 (가상)"] = {"상태": sn.get("status"), "김프 지금": (sn.get("quote") or {}).get("k"),
                                   "들어가는 기준": (sn.get("stats") or {}).get("in_at"), "나오는 기준": (sn.get("stats") or {}).get("out_at"),
                                   "보유": sn.get("pos"), "누적": sn.get("total"), "최근 거래": (sn.get("trades") or [])[:5]}
            tt = sn.get("tether")
            if tt:
                out["테더만 사고팔기 (가상)"] = {"보유": tt.get("pos"), "누적": tt.get("total"), "들어가는 기준": (tt.get("stats") or {}).get("in_at"),
                                          "나오는 기준": (tt.get("stats") or {}).get("out_at"), "최근 거래": (tt.get("trades") or [])[:5]}
        except Exception:  # noqa: BLE001
            pass
    hub = getattr(runner, "crypto", None)
    if hub is not None:
        for ln in (hub.spot, hub.fut):
            try:
                v = ln.view()
            except Exception:  # noqa: BLE001
                continue
            out[v["label"]] = {"운용 몫": v["capital"], "다시 계산": v.get("tune_status"), "업비트 연결": v.get("upbit"), "코인": {
                c: {"모드": x["mode"], "전략": x["label"], "실거래 후보": x["eligible"], "지금가": x["price"],
                    "보유": x["pos"], "누적": x["total"], "실거래 조건": (x.get("promote") or {}).get("why"),
                    "진단": x.get("doctor"), "워크포워드": [{"작년": f["oos"][0], "올해": f["oos"][1], "전략": f["label"], "후보": f["eligible"]}
                                                     for f in ((x.get("tune") or {}).get("families") or {}).values()]}
                for c, x in v["coins"].items()}}
    return out


def build_context(runner, data_dir: Path, view: str | None = None) -> str:
    view = (view or "").upper()
    st: dict = {"지금 보고 있는 화면": view or "알 수 없음", "시장별": {}}
    engines = dict(getattr(runner, "engines", {}) or {})
    pl = getattr(runner, "penny", None)
    penny = dict(getattr(pl, "engines", None) or {})
    for m, e in engines.items():
        try:
            # 보고 있는 시장(실거래·페이퍼·후보 모두 같은 시장)은 자세히, 다른 시장은 요약
            focus = not view or view.split("_")[0] == m and not view.endswith("_N") or view in ("DASH", "ALL")
            st["시장별"][m] = engine_state(e, data_dir) if focus else _brief(e)
        except Exception as ex:  # noqa: BLE001
            st["시장별"][m] = {"오류": repr(ex)[:120]}
        p = (getattr(runner, "paper_engines", {}) or {}).get(m)
        if p is not None:
            st["시장별"][m]["페이퍼(가상, 같은 전략)"] = {"오늘 거래 수": len(p.pf.trades), "오늘 손익": p.pf.daily_pnl(),
                                                "보유": [x.symbol for x in p.pf.positions.values()]}
        c = (getattr(runner, "cand_engines", {}) or {}).get(m)
        if c is not None:
            st["시장별"][m]["후보 전략 페이퍼"] = {"전략": (c.cand or {}).get("label"), "오늘 거래 수": len(c.pf.trades),
                                           "오늘 손익": c.pf.daily_pnl()}
    if penny:
        st["동전주 탭"] = {}
        for m, e in penny.items():
            try:
                d = engine_state(e, data_dir) if view == f"{m}_N" else _brief(e)
                d["탭 상태"] = pl.view(m)
                st["동전주 탭"][m] = d
            except Exception as ex:  # noqa: BLE001
                st["동전주 탭"][m] = {"오류": repr(ex)[:120]}
    sv = _saver(runner)
    if sv is not None:
        st["장기 투자 (모으기)"] = sv
    co = _coins(runner)
    if co:
        st["코인"] = co
    try:
        ex = runner._extras()
        a = ex.get("assets") or {}
        st["전체 자산"] = {k: a.get(k) for k in ("total", "gain", "twr", "flow", "parts") if a.get(k) is not None}
        st["환율"] = {k: (ex.get("fxv") or {}).get(k) for k in ("now", "gain")}
        st["막힌 신호 요약"] = {m: (v or {}).get("sum") for m, v in (ex.get("missed") or {}).items()}
    except Exception:  # noqa: BLE001
        pass
    al = getattr(runner, "alloc", None)
    if al is not None:
        st["자금 배분 제안"] = [i.get("title") for i in (al.items or [])][:5]
    # 보고 있는 화면의 내용을 앞에 (길어서 잘려도 그 화면 내용은 남게)
    order = {"HOLD": "장기 투자 (모으기)", "COIN": "코인", "CSPOT": "코인", "CFUT": "코인"}.get(view)
    if view.endswith("_N"):
        order = "동전주 탭"
    if order and order in st:
        st = {"지금 보고 있는 화면": st["지금 보고 있는 화면"], order: st.pop(order), **st}
    txt = json.dumps(_strip(st), ensure_ascii=False, default=str)
    return txt[:MAX_CTX]


class Asker:
    """대화 기록(최근 6번)을 들고 Claude 에게 묻는다."""

    def __init__(self):
        self.history: list[dict] = []

    async def ask(self, claude, question: str, context: str) -> dict:
        q = (question or "").strip()[:800]
        if not q:
            return {"ok": False, "msg": "질문을 입력하세요"}
        msgs = []
        for h in self.history[-6:]:
            msgs += [{"role": "user", "content": h["q"]}, {"role": "assistant", "content": h["a"]}]
        msgs.append({"role": "user", "content": f"지금 상태 (JSON):\n{context}\n\n질문: {q}"})
        ans = await claude.ask_text(SYSTEM, msgs, MODEL_SMART, MAX_TOKENS, "ask")
        ans = (ans or "").lstrip() or None
        if not ans:
            return {"ok": False, "msg": claude.last_error or "답을 받지 못했습니다"}
        if getattr(claude, "last_stop", "") == "max_tokens":
            # 12-09: 한국어 답이 900토큰에서 문장 중간에 잘렸다 → 한 번 이어서 받는다
            ans = ans.rstrip()                    # 이어 받기(assistant 미리 채우기)는 끝 공백이 있으면 거절됨
            more = await claude.ask_text(SYSTEM, msgs + [{"role": "assistant", "content": ans}], MODEL_SMART, MAX_TOKENS, "ask")
            if more:
                ans = ans + more
            if getattr(claude, "last_stop", "") == "max_tokens":
                ans += "\n\n(답이 길어 여기서 끊겼습니다. '이어서'라고 보내면 계속 답합니다)"
        self.history = (self.history + [{"q": q, "a": ans}])[-6:]
        u = claude.usage()
        return {"ok": True, "answer": ans, "usage": {"spent_usd": u.get("usd", 0.0), "limit_usd": claude.daily_usd}}

    def clear(self) -> None:
        self.history = []
