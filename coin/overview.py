"""전체 현황판: 전략별 오늘 손익·누적 손익·상태를 한 표로. 미국 주식은 원화로 환산."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, KST).date().isoformat()


def _paper_row(key: str, label: str, snap: dict, state: str, note: str) -> dict:
    today = _day(time.time())
    days: dict[str, float] = {}
    for t in snap.get("all_trades") or []:
        d = _day(t["t_out"])
        days[d] = days.get(d, 0.0) + t["net_krw"]
    pos = snap.get("pos")
    tot = snap.get("total") or {"n": 0, "net_krw": 0.0, "wins": 0}
    return {"key": key, "label": label, "kind": "paper", "running": snap.get("status") == "실시간", "state": state, "note": note,
            "today": days.get(today, 0.0) + (pos["net_krw"] if pos else 0.0), "open": pos["net_krw"] if pos else 0.0,
            "cum": tot["net_krw"], "trades": tot["n"], "wins": tot["wins"], "positions": 1 if pos else 0,
            "capital": snap.get("notional", 0.0), "days": sorted(days.items())}


def _lane_rows(lanes) -> list[dict]:
    """코인 현물·선물 탭: 코인마다 한 줄 (가상·실거래 표시)."""
    out = []
    for ln in lanes or ():
        try:
            v = ln.view()
        except Exception:  # noqa: BLE001
            continue
        for c, x in v["coins"].items():
            pos = x.get("pos")
            snap = {"status": "실시간" if not v.get("error") else v["status"], "pos": pos, "total": x["total"],
                    "all_trades": ln.st["coins"][c]["trades"], "notional": x.get("equity") or 0.0}
            row = _paper_row(f"L{v['kind'][0].upper()}_{c}", f"{c} {'현물' if v['kind'] == 'spot' else '선물'}", snap,
                             (("매수 보유" if pos["side"] > 0 else "매도 보유") if pos else "대기 중"), x["label"])
            row["kind"] = "live" if x["mode"] == "live" else "paper"
            out.append(row)
    return out


def build_overview(engines: dict, kimp, fut, lanes=None) -> dict:
    fx = None
    us = engines.get("US")
    if us is not None and getattr(us, "fx_krw", None):
        fx = us.fx_krw
    if not fx and kimp is not None and kimp.q:
        fx = kimp.q.fx
    rows = []
    for m, e in engines.items():
        mk = getattr(e, "market", m)
        k = 1.0 if mk == "KR" else (fx or 0.0)
        r = e.risk.to_dict()
        cu = e.db.cumulative()
        cand = (getattr(e, "cand", None) or {}) if getattr(e, "variant", "") == "cand" else {}
        penny = getattr(e, "variant", "") == "penny"
        name = f"{e.prof.label} 동전주" if penny else f"{e.prof.label} 주식"
        rows.append({"key": m, "label": name + (f" · 후보 {cand.get('label', '')}" if cand else ""), "kind": e.mode, "running": not r["manual_pause"],
                     "state": getattr(e, "_sit_head", "") or e.phase.label, "note": e.auto_label() if hasattr(e, "auto_label") else "",
                     "today": r["pnl"] * k, "open": r["unrealized"] * k, "cum": cu["net"] * k, "trades": cu["trades"], "wins": cu["wins"],
                     "positions": r["positions"], "capital": r["capital"] * k, "usd": mk != "KR", "fx_missing": mk != "KR" and not fx,
                     "days": [[d["day"], d["net"] * k] for d in reversed(e.db.daily_summary(400))]})
    if kimp is not None:
        s = kimp.snapshot()
        s["all_trades"] = kimp.state["trades"]
        pos = s.get("pos")
        rows.append(_paper_row("KIMP", "코인 김프 헤지", s, "보유 중" if pos else "대기 중",
                               "업비트 현물 매수 + 해외 선물 매도"))
        tt = getattr(kimp, "tether", None)
        if tt is not None:
            t = {**tt.snapshot(), "status": s.get("status"), "all_trades": tt.state["trades"]}
            rows.append(_paper_row("USDT", "코인 테더 김프", t, "보유 중" if tt.state["pos"] else "대기 중", "업비트 테더만 사고팔기"))
    futs = fut if isinstance(fut, (list, tuple)) else ([fut] if fut is not None else [])
    for f in futs:
        s = f.snapshot()
        s["all_trades"] = f.state["trades"]
        pos = s.get("pos")
        coin = getattr(f, "coin", "BTC")
        rows.append(_paper_row("FUT" if coin == "BTC" else f"FUT_{coin}", {"BTC": "비트코인 선물", "ETH": "이더리움 선물"}.get(coin, f"{coin} 선물"),
                               s, ("매수 보유" if pos["side"] > 0 else "매도 보유") if pos else "대기 중",
                               "개인 쏠림 역추세 · 48시간 보유"))
    rows += _lane_rows(lanes)
    kr = engines.get("KR")
    sv = getattr(kr, "saver", None) if kr is not None else None
    if sv is not None:
        v = sv.view()
        bought = bool(v["last"]) and v["last"][0] == v["done_day"]
        state = "꺼짐" if not v["on"] else "오늘 매수 완료" if bought and v["done_day"] == _day(time.time()) else "매수 대기"
        rows.append({"key": "SAVE", "label": f"모으기 · {v['name']}", "kind": kr.mode, "hold": True,
                     "running": v["on"], "state": state, "detail": v["note"] or ("거래일 10시 이후에 삽니다" if v["on"] else "장기 투자 탭에서 켤 수 있습니다"),
                     "note": f"매 거래일 {v['amount']:,}원 · 팔지 않고 모음", "value": v["value"], "invested": v["invested"],
                     "today": 0.0, "open": v["gain"], "cum": v["gain"], "trades": v["n"], "wins": 0, "positions": 1 if v["shares"] else 0,
                     "pos_text": f"{v['shares']}주 · 넣은 돈 {round(v['invested']):,}원" if v["shares"] else "", "capital": v["invested"], "days": []})
    return {"fx": fx, "rows": rows, "at": time.time()}
