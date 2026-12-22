"""허용 IP 차단 알림 (2026-12-23: '토큰 발급을 시도했습니다' 텔레그램이 계속 왔다): 시작·하루 한 번·풀림만 알린다."""
import asyncio

import pytest

import broker.toss_client as TC
from broker.base_client import BrokerError
from core.alert_gate import MIN_GAP_S, REMIND_S, AlertGate
from tests.toss_fake import toss


class T:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def mono(monkeypatch):
    """client 가 보는 단조 시계를 손으로 움직인다."""
    m = T()
    monkeypatch.setattr(TC, "time", type("X", (), {"monotonic": staticmethod(m), "time": staticmethod(m)}))
    return m


def _client(settings, path=None, now=None):
    c, ses = toss(settings, trading=False)
    c.alert_gate = AlertGate(path, now or T())
    got = {"KR": [], "US": []}
    for m in got:                                    # 국내·미국 엔진이 클라이언트 하나를 같이 쓴다
        c.register(m, on_alert=lambda k, msg, m=m: got[m].append((k, msg)))
    return c, ses, got


async def _try(c):
    try:
        await c.get_holdings()
        return True
    except BrokerError:
        return False


async def test_one_alert_for_two_markets_then_daily_then_recovery(settings, mono):
    now = T()
    c, ses, got = _client(settings, now=now)
    ses.block = True
    for _ in range(200):                             # 100분 동안 계속 실패
        assert not await _try(c)
        mono.t += 30
        now.t += 30
    msgs = got["KR"] + got["US"]
    assert [k for k, _ in msgs] == ["IP_BLOCKED"] and "허용 IP" in msgs[0][1]
    assert c.ip_blocked and c.status()["state"] == "ip"                      # 화면에는 계속 보인다
    now.t += REMIND_S
    mono.t += 600
    await _try(c)
    assert len(got["KR"] + got["US"]) == 2                                   # 하루 뒤 한 번 더
    ses.block = False
    mono.t += 600
    assert await _try(c) and await _try(c)
    assert [k for k, _ in got["KR"] + got["US"]] == ["IP_BLOCKED", "IP_BLOCKED", "IP_OK"] and not c.ip_blocked


async def test_restart_does_not_repeat_but_recovery_is_told(settings, tmp_path, mono):
    p, now = tmp_path / "alert_state.json", T()
    c, ses, got = _client(settings, p, now)
    ses.block = True
    await _try(c)
    assert len(got["KR"]) == 1
    for _ in range(5):                               # 껐다 켜기 (새 클라이언트)
        now.t += 60
        c, ses, got = _client(settings, p, now)
        ses.block = True
        await _try(c)
        assert got == {"KR": [], "US": []} and c.ip_blocked
    c, ses, got = _client(settings, p, now)          # 막힌 채 껐다가, 풀린 뒤 켬
    assert await _try(c)
    assert [k for k, _ in got["KR"] + got["US"]] == ["IP_OK"]
    p.write_text("{", encoding="utf-8")              # 파일이 깨져도 동작
    assert AlertGate(p).open("ip:rest")


async def test_valid_token_but_requests_blocked(settings, mono):
    """토큰은 받아지는데 조회만 막힌 경우: 토큰 성공을 '풀림'으로 보고 알림이 오가지 않게."""
    c, ses, got = _client(settings)
    ses.rest_block = True
    for _ in range(20):
        assert not await _try(c)
        await c.ensure_token(force=True)
    assert [k for k, _ in got["KR"]] == ["IP_BLOCKED"] and c.ip_blocked
    ses.rest_block = False
    assert await _try(c) and [k for k, _ in got["KR"]] == ["IP_BLOCKED", "IP_OK"]


async def test_websocket_block_adds_no_second_alert(settings):
    c, _, got = _client(settings)
    c._ip_block("rest", "a")
    c._ip_block("ws", "b")
    assert len(got["KR"]) == 1
    c2, _, got2 = _client(settings)                  # 실시간만 막힌 경우: 한 번, 조회 성공으로는 풀렸다고 하지 않음
    for _ in range(5):
        c2._ip_block("ws", "b")
        await _try(c2)
    assert [k for k, _ in got2["KR"]] == ["IP_BLOCKED"]
    c2._ip_ok("ws")
    assert [k for k, _ in got2["KR"]] == ["IP_BLOCKED", "IP_OK"] and not c2.ip_blocked


def test_flapping_is_limited():
    now = T()
    g = AlertGate(None, now)
    told = 0
    for _ in range(60):                              # 1분마다 막혔다 풀렸다
        told += g.open("x")
        g.close("x")
        now.t += 60
    assert told == 60 * 60 / MIN_GAP_S
    g.open("x")
    now.t -= 10 * REMIND_S                           # PC 시계가 뒤로 가도 영영 조용해지지 않음
    assert g.open("x")


async def test_token_requests_back_off_and_reset(settings, mono):
    c, ses, _ = _client(settings)
    ses.block = True
    for _ in range(3600):                            # 1시간 동안 1초마다 조회
        await _try(c)
        mono.t += 1
    assert 10 <= ses.tokens <= 16                    # 예전엔 3,600번. 30초에서 늘어 최대 5분마다
    n = ses.tokens
    c.force_reconnect("절전 복귀")                    # 절전에서 깸·허용 IP 저장: 기다리지 않고 바로
    ses.block = False
    assert await _try(c) and ses.tokens == n + 1
    ses.auth_code = (500, "server")                  # 토스 서버 오류는 쉬지 않는다 (잠깐이면 풀림)
    for _ in range(3):
        with pytest.raises(BrokerError):
            await c.ensure_token(force=True)
    assert ses.tokens == n + 4


async def test_blocked_at_start_keeps_trying_realtime(settings, monkeypatch):
    """켤 때 막혀 있으면 예전엔 실시간 연결을 시작조차 안 해, 풀려도 다시 켤 때까지 시세(가상 매매)가 없었다."""
    c, ses, _ = _client(settings)
    started = []

    async def loop():
        started.append(1)
        await asyncio.sleep(60)
    monkeypatch.setattr(c, "_ws_loop", loop)
    ses.block = True
    for _ in range(2):                               # 두 엔진이 차례로 start
        with pytest.raises(BrokerError):
            await c.start()
    await asyncio.sleep(0)
    assert started == [1]
    await c.close()


async def test_engine_sends_no_extra_token_or_outage_alert_while_blocked(settings, tmp_path, monkeypatch):
    import backtest.auto_tune as at, backtest.walkforward as wf, config.settings as cs
    import engine as E
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)

    async def no_ntp():
        return None
    monkeypatch.setattr(E, "ntp_offset", no_ntp)
    c, ses = toss(settings, trading=False)
    e = E.Engine(settings, md=c)
    sent = []
    e.notifier.fire = lambda k, m, **kw: sent.append(k)
    try:
        ses.block = True
        for _ in range(3):
            c.retry_auth()
            await e._preopen_tasks()
        assert sent == ["IP_BLOCKED"]
        ses.block, ses.auth_code = False, (401, "invalid_client")            # 다른 이유(키 오류)는 그대로 알린다
        c.retry_auth()
        c.ip_blocked = False
        await e._preopen_tasks()
        assert sent == ["IP_BLOCKED", "TOKEN"]
    finally:
        e.db.close()
