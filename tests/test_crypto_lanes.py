"""코인 현물·선물 탭: 전략 계산, 워크포워드, 가상 매매, 실거래 올리기·내리기, 업비트 서명."""
import base64
import hashlib
import hmac
import json
import time


from coin import strategies as S


def test_pos_signals_match_naive_quantile():
    import random
    rnd = random.Random(3)
    vals = [rnd.random() + (2 if i % 97 == 0 else 0) for i in range(400)]
    vals[50] = None
    win, q = 48, 0.05
    sig = S.pos_signals(vals, win, q)
    for i in range(len(vals)):
        w = [v for v in vals[max(0, i - win + 1):i + 1] if v is not None]
        if vals[i] is None or len(w) < win // 2:
            assert sig[i] == 0
            continue
        s = sorted(w)
        hi, lo = S._q(s, 1 - q), S._q(s, q)
        assert sig[i] == (-1 if vals[i] >= hi else 1 if vals[i] <= lo else 0)


def test_hold_trades_stop_and_time():
    t = list(range(0, 20 * 3600, 3600))
    o = [100.0] * 20
    h = [101.0] * 20
    lo = [99.0] * 20
    lo[3] = 90.0                                      # 3번째 봉에서 8% 손절선(92) 아래로
    sig = [0] * 20
    sig[1] = 1
    tr = S.hold_trades(t, o, h, lo, sig, 5, 0.08, False, 0.0)
    assert tr[0][2] == "손절" and abs(tr[0][1] - (-0.08)) < 1e-9
    sig = [0] * 20
    sig[10] = -1
    lo = [99.0] * 20
    tr = S.hold_trades(t, o, h, lo, sig, 3, 0.08, True, 0.0)
    assert tr == []                                   # 현물(롱만)은 매도 신호를 쓰지 않음


def test_vb_trades_and_target():
    days = [(i * 86400, 100.0, 110.0, 95.0, 105.0) for i in range(30)]
    tgt, ok = S.vb_target(days, 0.5, 20)
    assert tgt == 100 + 0.5 * 15 and ok is False      # 시가 100 이 20일 평균 종가 105 아래
    tr = S.vb_trades(days, 0.5, 0, 0.0)
    assert len(tr) == 28 and abs(tr[0][1] - (100 / 107.5 - 1)) < 1e-12


def test_walk_forward_eligibility():
    Y = 365 * 86400
    now = 5 * Y
    good = [(now - 4 * Y + i * 86400 * 7, 0.01, "", 1) for i in range(200)]     # 매주 +1%
    bad = [(now - 4 * Y + i * 86400 * 7, -0.01, "", 1) for i in range(200)]
    wf = S.walk_forward({"a": good, "b": bad}, now)
    assert wf["pick"] == "a" and wf["eligible"] and all(x["net"] > 0 for x in wf["oos"])
    wf2 = S.walk_forward({"b": bad}, now)
    assert not wf2["eligible"]


def test_make_jwt_signature():
    from coin.upbit import make_jwt
    tok = make_jwt("ak", "sk", {"market": "KRW-BTC", "side": "bid", "price": "10000", "ord_type": "price"}, nonce="n1")
    h, p, sig = tok.split(".")
    pad = lambda x: x + "=" * (-len(x) % 4)                                    # noqa: E731
    body = json.loads(base64.urlsafe_b64decode(pad(p)))
    assert body["access_key"] == "ak" and body["nonce"] == "n1" and body["query_hash_alg"] == "SHA512"
    assert body["query_hash"] == hashlib.sha512(b"market=KRW-BTC&side=bid&price=10000&ord_type=price").hexdigest()
    want = base64.urlsafe_b64encode(hmac.new(b"sk", f"{h}.{p}".encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    assert sig == want


class FakeSrc:
    def __init__(self, hours, price):
        self.hours, self.price = hours, price
        self.last_snap = max(hours) + 3500 if hours else 0


class FakeUpbit:
    def __init__(self, ready=False):
        self.access, self.secret = ("a" * 30, "s" * 30) if ready else ("", "")
        self.krw = 1_000_000.0
        self.coins = {"BTC": 0.0, "ETH": 0.0}
        self.px = {"BTC": 100_000_000.0, "ETH": 5_000_000.0}
        self.orders = []

    @property
    def ready(self):
        return bool(self.access)

    async def tickers(self, markets):
        return {m: {"trade_price": self.px[m[4:]]} for m in markets}

    async def days(self, market, count=30):
        return []

    async def accounts(self):
        return {"KRW": {"balance": self.krw}, **{c: {"balance": v} for c, v in self.coins.items()}}

    async def buy_krw(self, market, krw):
        c = market[4:]
        vol = krw * (1 - 0.0005) / self.px[c]
        self.krw -= krw
        self.coins[c] += vol
        self.orders.append(("buy", c, krw))
        return {"uuid": f"b{len(self.orders)}", "_f": {"state": "done", "volume": vol, "avg": self.px[c], "funds": krw * (1 - 0.0005), "fee": krw * 0.0005}}

    async def sell_volume(self, market, volume):
        c = market[4:]
        funds = volume * self.px[c]
        self.coins[c] -= volume
        self.krw += funds * (1 - 0.0005)
        self.orders.append(("sell", c, volume))
        return {"uuid": f"s{len(self.orders)}", "_f": {"state": "done", "volume": volume, "avg": self.px[c], "funds": funds, "fee": funds * 0.0005}}

    async def wait_done(self, uid, timeout=20):
        return self._last

    async def close(self):
        pass


def _hub(tmp_path, monkeypatch, ready=False, hours=None):
    from coin import lanes as L
    from coin.lanes import CryptoHub
    now = time.time()
    h0 = int(now // 3600 * 3600) - 3600
    hours = hours or {h0 - i * 3600: 1.5 for i in range(24 * 200)}
    hub = CryptoHub(tmp_path, {"BTC": FakeSrc(hours, 60_000.0), "ETH": FakeSrc(hours, 3_000.0)}, assets_fn=lambda: 10_000_000)
    fu = FakeUpbit(ready)
    orig_buy, orig_sell = fu.buy_krw, fu.sell_volume

    async def buy(m, k):
        o = await orig_buy(m, k)
        fu._last = o["_f"]
        return o

    async def sell(m, v):
        o = await orig_sell(m, v)
        fu._last = o["_f"]
        return o
    fu.buy_krw, fu.sell_volume = buy, sell
    hub.upbit = fu
    monkeypatch.setattr(L, "_now", lambda: now)
    return hub, now, h0


async def test_fut_lane_paper_entry_and_exit(tmp_path, monkeypatch):
    from coin import lanes as L
    hub, now, h0 = _hub(tmp_path, monkeypatch)
    hub.fut.st["coins"]["BTC"]["last_hour"] = 0
    hub.ratio_src["BTC"].hours[h0] = 5.0                     # 최근 180일 중 가장 높음 → 쏠림 역추세 매도
    hub.ratio_src["BTC"].last_snap = h0 + 3500
    monkeypatch.setattr(L, "_now", lambda: h0 + 3600 + 60)
    await hub.fut.step()
    pos = hub.fut.st["coins"]["BTC"]["pos"]
    assert pos and pos["side"] == -1 and not pos["live"]
    hub.ratio_src["BTC"].price = 60_000 * 0.95               # 5% 하락 → 매도 이익
    monkeypatch.setattr(L, "_now", lambda: h0 + 3600 + 60 + 49 * 3600)
    await hub.fut.step()
    cc = hub.fut.st["coins"]["BTC"]
    assert cc["pos"] is None and cc["trades"][-1]["net_pct"] > 0.04 and cc["equity"] > cc["peak"] * 0.999


async def test_spot_promotion_live_buy_sell_and_demotion(tmp_path, monkeypatch):
    from coin import lanes as L
    hub, now, h0 = _hub(tmp_path, monkeypatch, ready=True)
    hub.upbit_ok = True
    ln = hub.spot
    cc = ln.st["coins"]["BTC"]
    # 아직 후보 계산 전 → 실거래로 안 올림
    ok, why = ln.promote_check("BTC", now)
    assert not ok and "워크포워드" in why
    hub.tune = {"spot": {"BTC": {"use": "pos", "params": S.DEFAULTS[("spot", "BTC")][1],
                                 "families": {"pos": {"oos": [{"mdd": 0.1}, {"mdd": 0.08}]}}}}}
    ok, why = ln.promote_check("BTC", now)
    assert ok, why                                            # 백테스트 통과 + 키 확인 → 가상 기간 없이 바로
    ln.ensure_capital()
    ln._promotion(now)
    assert cc["mode"] == "live" and cc["equity"] == ln.st["capital"] / 2
    # 실거래 매수 (롱숏 비율이 바닥 → 매수 신호)
    hub.ratio_src["BTC"].hours[h0] = 0.1
    hub.ratio_src["BTC"].last_snap = h0 + 3500
    cc["last_hour"] = 0
    monkeypatch.setattr(L, "_now", lambda: h0 + 3600 + 60)
    await ln.step()
    assert cc["pos"] and cc["pos"]["live"] and hub.upbit.orders[0][0] == "buy"
    bought = cc["pos"]["qty"]
    hub.upbit.coins["BTC"] += 0.5                             # 사용자가 원래 갖고 있던 코인
    hub.upbit.px["BTC"] *= 0.85                               # 15% 하락 → 손절 + 낙폭으로 내려옴
    await ln.step()
    assert cc["pos"] is None and hub.upbit.orders[-1] == ("sell", "BTC", bought)   # 봇이 산 만큼만
    assert abs(hub.upbit.coins["BTC"] - 0.5) < 1e-9
    assert cc["mode"] == "paper" and cc["demoted_at"] > 0


def test_diagnose_verdicts(tmp_path, monkeypatch):
    hub, now, _ = _hub(tmp_path, monkeypatch)
    ln = hub.spot
    cc = ln.st["coins"]["BTC"]
    cc["trades"] = [{"t_in": now - 86400, "net_pct": -0.06}]
    d = ln.diagnose("BTC", [(now - 86400, 0.02, "", 1)], now)
    assert d["verdict"] == "실행 차이" and hub.cost_bump[("spot", "BTC")] > 0
    d = ln.diagnose("BTC", [(now - 86400, -0.05, "", 1)], now)
    assert d["verdict"] == "시장 국면"
    cc["trades"] = []
    d = ln.diagnose("BTC", [(now - 86400, 0.01, "", 1)], now)
    assert d["verdict"] == "신호를 놓침"


async def test_lane_view_shape(tmp_path, monkeypatch):
    hub, now, _ = _hub(tmp_path, monkeypatch)
    await hub.spot.step()
    v = hub.spot.view()
    assert v["kind"] == "spot" and set(v["coins"]) == {"BTC", "ETH"} and v["coins"]["BTC"]["label"]
    assert v["capital"] == 500_000.0                          # 1,000만원 × 5%
