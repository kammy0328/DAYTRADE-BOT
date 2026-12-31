"""2027-01-01 06:17~06:20: 토큰 만료 1시간 전 정상 갱신(v2) 직후 토큰이 3분 동안 200번 새로 발급됐다 (v2→v200).
미국 전 종목 일봉을 동시에 받던 요청들이 옛 토큰으로 나갔다가 모두 401 token-revoked 를 받고, 저마다 강제 발급을 해서
새 토큰이 앞 토큰을 또 무효로 만드는 연쇄가 났다 (일봉 262종목 못 받음 · 엔진마다 WebSocket 재연결 198번)."""
import asyncio

from broker.base_client import BrokerError
from tests.toss_fake import FakeSession, Resp, toss


class _RevokingSession(FakeSession):
    """토스처럼 마지막으로 발급한 토큰만 받는다 (새로 발급하면 앞 토큰은 token-revoked)."""

    def request(self, method, url, params=None, json=None, headers=None):
        tok = (headers or {}).get("Authorization", "").split(" ", 1)[-1]
        self.calls.append((method, url, None))
        ok = tok == f"t{self.tokens}"
        return _Slow(200, {"result": {}}) if ok else _Slow(401, {"error": {"code": "token-revoked", "message": ""}})


class _Slow(Resp):
    async def __aenter__(self):
        await asyncio.sleep(0.001)                   # 요청이 겹치게
        return self


async def test_many_requests_rejected_together_issue_one_token(settings):
    c, _ = toss(settings, trading=False)
    c._session = ses = _RevokingSession()
    c._token, c._token_version = "old", 1            # 다른 곳에서 막 바뀌어 토스는 이미 무효로 본 토큰
    import time
    c._token_exp = time.time() + 86400

    async def one():
        try:
            await c._request("GET", "/api/v1/x", "MARKET_DATA")
            return True
        except BrokerError:
            return False

    res = await asyncio.gather(*(one() for _ in range(20)))
    assert ses.tokens == 1, f"토큰을 {ses.tokens}번 발급"   # 고치기 전: 요청마다 강제 발급
    assert all(res)


async def test_force_still_issues_when_rejected_token_is_current(settings):
    c, ses = toss(settings, trading=False)
    await c.ensure_token()
    assert ses.tokens == 1
    await c.ensure_token(force=True, rejected=c._token)    # 지금 토큰이 거절됨 → 새로
    assert ses.tokens == 2
    await c.ensure_token(force=True, rejected="t1")        # 이미 바뀐 옛 토큰 → 새로 받지 않음
    assert ses.tokens == 2
    await c.ensure_token(force=True)                       # 이유 없이 강제 → 예전처럼 새로
    assert ses.tokens == 3
