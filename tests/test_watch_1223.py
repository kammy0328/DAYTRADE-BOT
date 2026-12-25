"""12-23 '전부 진행': 가상매매 단계 알림, 허용 IP 아침 알림, 텔레그램 버튼 메뉴."""
import importlib.util
import types
from datetime import datetime
from pathlib import Path

import main
from execution import paper_stage as ps
from notify import mute
from tests.test_tg_buttons import _cq, _tc


def _tool():
    p = Path(__file__).resolve().parent.parent / "tools" / "paper_progress.py"
    spec = importlib.util.spec_from_file_location("pp", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_stage_rules_match_daily_tool():
    tool = _tool()
    cases = [[("2026-12-2%d" % (3 + i // 3), 1000.0 - (i % 4) * 300) for i in range(12)],
             [(f"2027-01-{d:02d}", 500.0) for d in range(1, 26) for _ in range(2)], []]
    for tr in cases:
        a, b = ps.evaluate(tr, 10_000_000.0), tool.evaluate(tr, 10_000_000.0)
        assert a["stage"] == b["stage"] and a["return_pct"] == b["return_pct"] and a["mdd_pct"] == b["mdd_pct"]


def test_change_text_only_on_change():
    r = {"stage": "수익 전환", "since": "2026-12-23", "days": 5, "trades": 12, "return_pct": 0.4, "first_half_pct": 0.1,
         "second_half_pct": 0.3, "mdd_pct": 0.5}
    assert ps.change_text("국내", None, {**r, "stage": "준비"}) is None
    up = ps.change_text("국내", "준비", r)
    assert "'수익 전환' 단계 도달" in up and "실거래는 아직 잠겨" in up
    assert ps.change_text("국내", "수익 전환", r) is None
    assert "내려감" in ps.change_text("국내", "안정", r)


async def test_paper_stage_check_notifies_once(tmp_path, monkeypatch):
    from storage.logger_db import LoggerDB
    db = LoggerDB(tmp_path / "d.sqlite3", "paper")
    t = "INSERT INTO trades (day, mode, symbol, name, entry_time, exit_time, qty, entry_price, exit_price, gross, costs, net, reason) " \
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
    for i in range(12):
        db._exec(t, (f"2026-12-{24 + i // 2:02d}", "paper", "005930", "삼성", "a", f"b{i}", 1, 1, 1, 0, 0, 5000.0, "TP"))
    sent = []
    eng = types.SimpleNamespace(mode="paper", prof=types.SimpleNamespace(label="국내"), db=db)
    r = types.SimpleNamespace(engines={"KR": eng}, paper_engines={})

    async def tg(kind, msgs):
        sent.append((kind, msgs[0]))
    r._tg_send = tg
    r._paper_stage_all = types.MethodType(main.Runner._paper_stage_all, r)
    await main.Runner._paper_stage_check(r)
    assert sent and sent[0][0] == "PAPER" and "수익 전환" in sent[0][1]
    await main.Runner._paper_stage_check(r)
    assert len(sent) == 1
    assert "수익 전환" in main.Runner._paper_text(r)


async def test_ip_morning_once_per_day_only_when_blocked(monkeypatch):
    sent = []

    async def tg(kind, msgs):
        sent.append((kind, msgs[0]))

    async def pub():
        return "198.51.100.7"
    monkeypatch.setattr(main, "public_ip", pub)
    sec = types.SimpleNamespace(telegram_bot_token="1:x", telegram_chat_id="7")
    r = types.SimpleNamespace(_shared=types.SimpleNamespace(ip_blocked=True), _tg_send=tg,
                              settings=types.SimpleNamespace(secrets=sec, notify=types.SimpleNamespace(telegram_enabled=True)))
    await main.Runner._ip_morning(r, datetime(2026, 12, 24, 7, 50))
    assert sent == []
    await main.Runner._ip_morning(r, datetime(2026, 12, 24, 8, 5))
    await main.Runner._ip_morning(r, datetime(2026, 12, 24, 9, 0))
    assert len(sent) == 1 and sent[0][0] == "IP_BLOCKED" and "198.51.100.7" in sent[0][1]
    r._shared.ip_blocked = False
    await main.Runner._ip_morning(r, datetime(2026, 12, 25, 8, 5))
    assert len(sent) == 1


async def test_menu_buttons(tmp_path):
    mute.reset_for_test(tmp_path / "m.json")
    t, calls = _tc()
    t.on_paper = lambda: "가상매매 성적 테스트"
    msg = lambda s: {"chat": {"id": 777}, "text": s, "date": 10}      # noqa: E731
    t._started = 0
    await t.handle(msg("/menu"))
    kb = calls[-1][1]["reply_markup"]["inline_keyboard"]
    assert [b["callback_data"] for row in kb for b in row] == ["menu:status", "menu:my", "menu:save", "menu:paper", "menu:alerts",
                                                                 "menu:update"]          # 12-25: 업데이트 확인 추가
    assert await t.handle_button(_cq("menu:paper")) == "가상매매 성적 테스트"
    await t.handle_button(_cq("menu:alerts"))
    rows = calls[-1][1]["reply_markup"]["inline_keyboard"]
    assert rows[0][0]["callback_data"].startswith("tog:") and rows[-1][0]["callback_data"] == "menu:home"
    await t.handle_button(_cq("tog:FILL"))
    assert mute.muted("FILL")
    await t.handle_button(_cq("tog:FILL"))
    assert not mute.muted("FILL")
    mute.reset_for_test(None)


# ------------------------------------------------------------------ 12-26: '안정' = 실거래 전환 기준 충족 알림
_R = {"stage": "안정", "since": "2026-12-23", "days": 21, "trades": 34, "return_pct": 2.1, "first_half_pct": 0.9,
      "second_half_pct": 1.2, "mdd_pct": 1.4}


def test_ready_text_says_criteria_met_and_how_to_turn_on():
    t = ps.change_text("국내", "수익 전환", _R, locked=True, judge="모멘텀 돌파 (기본)")
    assert "실거래 전환 기준을 채웠습니다" in t and "거래일 21일 · 34건" in t and "실거래를 켜도 되는 조건" in t
    assert "앱 설정 > 실거래 잠금에서 직접 푸세요" in t and "대신 풀지 않습니다" in t        # 프로그램이 잠금을 풀지 않는다
    assert "지금 실거래 쪽 자동 판단: 모멘텀 돌파 (기본)" in t and "보장하지는 않습니다" in t
    t2 = ps.change_text("국내", "수익 전환", _R, locked=True, judge="관망")
    assert "관망이면 잠금을 풀어도 그날은 사지 않습니다" in t2
    t3 = ps.change_text("국내", "수익 전환", _R, locked=False)
    assert "이미 풀려 있습니다" in t3 and "직접 푸세요" not in t3
    assert ps.change_text("국내", "안정", _R, locked=True) is None                       # 그대로면 다시 알리지 않는다


def test_dropping_from_ready_says_so_and_depends_on_lock():
    down = {**_R, "stage": "수익 전환", "second_half_pct": -0.2}
    a = ps.change_text("국내", "안정", down, locked=False)
    assert "내려감" in a and "기준에서 벗어났습니다" in a and "잠금이 풀려 있습니다" in a and "계속할지 직접" in a
    b = ps.change_text("국내", "안정", down, locked=True)
    assert "실거래는 잠겨 있습니다" in b
    assert ps.is_ready_change("수익 전환", "안정") and ps.is_ready_change("안정", "준비")
    assert not ps.is_ready_change("준비", "수익 전환") and not ps.is_ready_change("안정", "안정")


def test_progress_shows_what_is_left():
    r = {"stage": "수익 전환", "since": "2026-12-23", "days": 6, "trades": 12, "return_pct": 0.4, "first_half_pct": 0.5,
         "second_half_pct": -0.1, "mdd_pct": 3.4}
    p = ps.progress(r)
    assert "거래일 6/20" in p and "거래 12/30" in p and "앞뒤 절반 모두 플러스" in p and "최대 낙폭 3% 이하 (지금 3.40%)" in p
    assert ps.progress(_R) == "" and "실거래 전환 기준 충족" in ps.text("국내", _R)
    assert "남은 조건: 거래일 6/20" in ps.text("국내", r)


async def test_ready_alert_uses_kind_that_cannot_be_muted(tmp_path, monkeypatch):
    from storage.logger_db import LoggerDB
    assert "PAPER" in mute.MUTABLE and "PAPER_READY" not in mute.MUTABLE
    db = LoggerDB(tmp_path / "d.sqlite3", "paper")
    t = "INSERT INTO trades (day, mode, symbol, name, entry_time, exit_time, qty, entry_price, exit_price, gross, costs, net, reason) " \
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
    n = 0
    for d in range(22):                                   # 거래일 22일 × 2건, 모두 플러스 → '안정'
        day = (datetime(2026, 12, 23) + __import__("datetime").timedelta(days=d)).date().isoformat()
        for _ in range(2):
            n += 1
            db._exec(t, (day, "paper", "005930", "삼성", "a", f"b{n:03d}", 1, 1, 1, 0, 0, 5000.0, "TP"))
    sent = []
    eng = types.SimpleNamespace(mode="paper", prof=types.SimpleNamespace(label="국내"), db=db)
    r = types.SimpleNamespace(engines={"KR": eng}, paper_engines={})

    async def tg(kind, msgs):
        sent.append((kind, msgs[0]))
    r._tg_send = tg
    r._paper_stage_all = types.MethodType(main.Runner._paper_stage_all, r)
    monkeypatch.setattr(main, "_live_locked", lambda: True)
    await main.Runner._paper_stage_check(r)
    assert sent and sent[0][0] == "PAPER_READY" and "실거래 전환 기준을 채웠습니다" in sent[0][1]
    await main.Runner._paper_stage_check(r)
    assert len(sent) == 1                                 # 같은 단계면 한 번만
    txt = main.Runner._paper_text(r)
    assert "실거래 전환 기준 충족" in txt and "실거래 잠금: 잠김" in txt
