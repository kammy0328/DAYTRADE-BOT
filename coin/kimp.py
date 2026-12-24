"""코인: 김치프리미엄 감시 + 김프 헤지 전략 페이퍼 매매.

전략 (150일 백테스트로 고른 값): 업비트 BTC 현물 매수 + 해외 무기한 선물 같은 수량 매도.
  - 김프가 최근 7일 평균보다 표준편차 2배 이상 낮으면 진입, 평균 + 1배 이상으로 돌아오고 비용을 넘기면 정리
  - 가격 방향은 상쇄되고 손익 = 김프 변화 + 환율 변화 + 펀딩비 - 수수료
  - 송금은 하지 않는다 (양쪽 거래소에 자금을 미리 두는 방식)
지금은 가상 매매만 한다. 공개 시세만 쓰므로 API 키가 필요 없다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import aiohttp

log = logging.getLogger("coin")

UPBIT = "https://api.upbit.com/v1"
OKX = "https://www.okx.com/api/v5"
SWAP = "BTC-USDT-SWAP"
WIN_S = 168 * 3600          # 김프 기준 구간: 7일
Z_IN, Z_OUT = -2.0, 1.0
MAX_HOLD_S = 30 * 86400
UP_FEE, FUT_FEE, SLIP = 0.0005, 0.0005, 0.0002      # 업비트 0.05% · 해외 선물 taker 0.05% · 호가 차이
COST = 2 * (UP_FEE + FUT_FEE) + 2 * SLIP             # 왕복 0.24%
BUCKET = 900                # 통계용 표본 간격 15분


@dataclass
class Quote:
    ts: float
    kr: float        # 업비트 BTC (원)
    us: float        # 해외 선물 BTC (USDT)
    usdt: float      # 업비트 테더 (원)
    fx: float        # 원/달러

    @property
    def k(self) -> float:
        return self.kr / (self.us * self.fx) - 1.0

    @property
    def ku(self) -> float:
        return self.usdt / self.fx - 1.0


def hedge_pnl(kr0: float, us0: float, fx0: float, q: Quote) -> dict:
    """업비트 매수금액 대비 손익률과 그 내역 (김프 변화 / 환율 영향)."""
    total = (q.kr - kr0) / kr0 + (us0 - q.us) * q.fx / kr0
    kr_fixed = q.kr * fx0 / q.fx                     # 환율이 진입 때와 같았다면
    pure = (kr_fixed - kr0) / kr0 + (us0 - q.us) * fx0 / kr0
    return {"total": total, "kimp": pure, "fx": total - pure}


class KimpMonitor:
    def __init__(self, data_dir: Path, fx_source=None, notional: float = 1_000_000.0):
        self.path = Path(data_dir) / "coin_paper.json"
        self.fx_source = fx_source            # callable → 원/달러 (토스 환율). 없으면 공개 환율
        self.samples: deque = deque()         # (bucket_ts, k) 15분 간격, 7일치
        self.recent: deque = deque(maxlen=60)  # 최근 5분 실시간 김프 (순간 튐 제거용)
        self.q: Quote | None = None
        self.funding = {"rate": None, "time": 0}
        self.status = "시세 연결 중"
        self.error = ""
        self.state = {"notional": notional, "pos": None, "trades": [], "funding_seen": 0}
        self._load()
        self._task: asyncio.Task | None = None
        self._fx_cache = (0.0, 0.0)
        self._session: aiohttp.ClientSession | None = None

    # ------------------------------------------------------------------ 저장
    def _load(self) -> None:
        try:
            st = json.loads(self.path.read_text(encoding="utf-8"))
            self.state.update({k: st[k] for k in ("notional", "pos", "trades", "funding_seen", "paused") if k in st})
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("코인 페이퍼 저장 실패: %s", e)

    # ------------------------------------------------------------------ 시세
    async def _get(self, url: str, **params):
        async with self._session.get(url, params=params or None) as r:
            if r.status != 200:
                raise RuntimeError(f"{url.split('/')[2]} HTTP {r.status}")
            return await r.json(content_type=None)

    async def _fx(self) -> float:
        if self.fx_source:
            try:
                v = self.fx_source()
                if v and v > 500:
                    return float(v)
            except Exception:  # noqa: BLE001
                pass
        ts, v = self._fx_cache
        if v and time.time() - ts < 1800:
            return v
        try:
            d = await self._get("https://open.er-api.com/v6/latest/USD")
            v = float(d["rates"]["KRW"])
            self._fx_cache = (time.time(), v)
        except Exception as e:  # noqa: BLE001
            if not v:
                raise RuntimeError(f"환율 조회 실패: {e}") from e
        return v

    async def fetch_quote(self) -> Quote:
        up, ok, fx = await asyncio.gather(
            self._get(f"{UPBIT}/ticker", markets="KRW-BTC,KRW-USDT"),
            self._get(f"{OKX}/market/ticker", instId=SWAP), self._fx())
        px = {r["market"]: float(r["trade_price"]) for r in up}
        return Quote(time.time(), px["KRW-BTC"], float(ok["data"][0]["last"]), px["KRW-USDT"], fx)

    async def fetch_funding(self) -> None:
        d = (await self._get(f"{OKX}/public/funding-rate", instId=SWAP))["data"][0]
        self.funding = {"rate": float(d["fundingRate"]), "time": int(d["fundingTime"]) // 1000}

    async def bootstrap(self) -> None:
        """지난 7일 김프를 15분봉으로 채운다 (재시작해도 바로 판단할 수 있게)."""
        up: dict[int, float] = {}
        to = None
        for _ in range(4):
            p = {"market": "KRW-BTC", "count": 200}
            if to:
                p["to"] = to
            rows = await self._get(f"{UPBIT}/candles/minutes/15", **p)
            if not rows:
                break
            for c in rows:
                up[int(c["timestamp"] // 1000 // BUCKET * BUCKET)] = float(c["trade_price"])
            to = rows[-1]["candle_date_time_utc"] + "Z"
            await asyncio.sleep(0.15)
        us: dict[int, float] = {}
        after = None
        for _ in range(8):
            p = {"instId": SWAP, "bar": "15m", "limit": 100}
            if after:
                p["after"] = after
            rows = (await self._get(f"{OKX}/market/history-candles", **p))["data"]
            if not rows:
                break
            for c in rows:
                us[int(c[0]) // 1000] = float(c[4])
            after = rows[-1][0]
            await asyncio.sleep(0.15)
        fxh: list[tuple[int, float]] = []
        try:
            d = await self._get("https://query1.finance.yahoo.com/v8/finance/chart/KRW=X", interval="1h", range="1mo")
            r = d["chart"]["result"][0]
            fxh = [(t, v) for t, v in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]) if v]
        except Exception:  # noqa: BLE001
            pass
        fx_now = await self._fx()
        cut = time.time() - WIN_S
        self.samples.clear()
        j = 0
        for t in sorted(set(up) & set(us)):
            if t < cut:
                continue
            while j + 1 < len(fxh) and fxh[j + 1][0] <= t:
                j += 1
            fx = fxh[j][1] if fxh and fxh[j][0] <= t else fx_now
            self.samples.append((t, up[t] / (us[t] * fx) - 1.0))
        log.info("코인: 김프 기록 %d개 준비 (7일)", len(self.samples))

    # ------------------------------------------------------------------ 계산
    def stats(self) -> dict | None:
        if len(self.samples) < 200:          # 최소 이틀치
            return None
        ks = [k for _, k in self.samples]
        m = sum(ks) / len(ks)
        sd = (sum((x - m) ** 2 for x in ks) / (len(ks) - 1)) ** 0.5
        return {"mean": m, "sd": sd, "lo": min(ks), "hi": max(ks)}

    def z(self) -> float | None:
        st = self.stats()
        if not st or not self.recent or st["sd"] <= 0:
            return None
        k = sum(self.recent) / len(self.recent)
        return (k - st["mean"]) / st["sd"]

    def on_quote(self, q: Quote) -> None:
        self.q = q
        self.recent.append(q.k)
        b = int(q.ts // BUCKET * BUCKET)
        if self.samples and self.samples[-1][0] == b:
            self.samples[-1] = (b, q.k)
        else:
            self.samples.append((b, q.k))
        while self.samples and self.samples[0][0] < q.ts - WIN_S:
            self.samples.popleft()
        self._accrue_funding(q)
        self._trade(q)

    def _accrue_funding(self, q: Quote) -> None:
        f, pos = self.funding, self.state["pos"]
        if f["rate"] is None or not f["time"] or q.ts < f["time"] or self.state["funding_seen"] >= f["time"]:
            return
        self.state["funding_seen"] = f["time"]
        if pos and pos["t"] < f["time"]:      # 숏 포지션: 펀딩비가 + 면 받는다
            pos["fund"] += f["rate"] * q.us * q.fx / pos["kr"]
        self._save()

    def position_view(self, q: Quote) -> dict | None:
        pos = self.state["pos"]
        if not pos:
            return None
        p = hedge_pnl(pos["kr"], pos["us"], pos["fx"], q)
        net = p["total"] + pos["fund"] - COST
        n = pos["notional"]
        return {**pos, "days": (q.ts - pos["t"]) / 86400, "k_now": q.k, **{f"{k}_pct": v for k, v in p.items()},
                "fund_pct": pos["fund"], "cost_pct": COST, "net_pct": net, "net_krw": net * n}

    def _trade(self, q: Quote) -> None:
        z = self.z()
        if z is None:
            return
        pos = self.state["pos"]
        if pos is None:
            if z <= Z_IN and len(self.recent) >= 12 and not self.paused:   # 실시간 표본이 2분 이상 쌓인 뒤에만
                self.state["pos"] = {"t": q.ts, "kr": q.kr, "us": q.us, "fx": q.fx, "k": q.k, "z": z, "fund": 0.0,
                                     "notional": self.state["notional"], "qty": self.state["notional"] / q.kr}
                self._save()
                log.info("코인 페이퍼 진입: 김프 %.2f%% (z %.1f)", q.k * 100, z)
            return
        v = self.position_view(q)
        if (z >= Z_OUT and v["net_pct"] >= 0) or q.ts - pos["t"] >= MAX_HOLD_S:
            self.state["trades"].append({"t_in": pos["t"], "t_out": q.ts, "k_in": pos["k"], "k_out": q.k, "notional": pos["notional"],
                                         "kimp_pct": v["kimp_pct"], "fx_pct": v["fx_pct"], "fund_pct": v["fund_pct"],
                                         "net_pct": v["net_pct"], "net_krw": v["net_krw"]})
            self.state["trades"] = self.state["trades"][-200:]
            self.state["pos"] = None
            self._save()
            log.info("코인 페이퍼 정리: 김프 %.2f%% → %.2f%%, 손익 %+.2f%%", pos["k"] * 100, q.k * 100, v["net_pct"] * 100)

    # ------------------------------------------------------------------ 화면
    def snapshot(self) -> dict:
        q, st, z = self.q, self.stats(), self.z()
        tr = self.state["trades"]
        out = {"status": self.status, "error": self.error, "notional": self.state["notional"], "paused": self.paused,
               "rule": {"z_in": Z_IN, "z_out": Z_OUT, "win_days": WIN_S // 86400, "cost_pct": COST},
               "funding": self.funding, "trades": tr[-30:][::-1],
               "total": {"n": len(tr), "net_krw": sum(t["net_krw"] for t in tr), "wins": sum(1 for t in tr if t["net_krw"] > 0)},
               "series": [[t, round(k, 5)] for t, k in self.samples]}
        if q:
            out["quote"] = {"ts": q.ts, "kr": q.kr, "us": q.us, "usdt": q.usdt, "fx": q.fx, "k": q.k, "ku": q.ku}
            out["pos"] = self.position_view(q)
        if st:
            out["stats"] = {**st, "z": z, "in_at": st["mean"] + Z_IN * st["sd"], "out_at": st["mean"] + Z_OUT * st["sd"]}
        return out

    def reset(self) -> dict:
        """가상 보유와 거래 기록을 지운다 (1회 금액은 그대로)."""
        n = len(self.state["trades"]) + (1 if self.state["pos"] else 0)
        self.state["pos"] = None
        self.state["trades"] = []
        self._save()
        return {"ok": True, "n": n}

    def set_paused(self, paused: bool) -> None:
        """페이퍼 끄기: 새 가상 진입만 멈춘다 (들고 있는 가상 보유는 규칙대로 정리, 시세·기록은 계속)."""
        self.state["paused"] = bool(paused)
        self._save()

    @property
    def paused(self) -> bool:
        return bool(self.state.get("paused"))

    def set_notional(self, v: float) -> dict:
        if not (10_000 <= v <= 10_000_000_000):
            return {"ok": False, "msg": "1만원 이상으로 입력하세요"}
        self.state["notional"] = float(v)
        self._save()
        return {"ok": True}

    # ------------------------------------------------------------------ 실행
    async def run(self) -> None:
        ctx = ssl.create_default_context()
        try:
            import certifi
            ctx.load_verify_locations(certifi.where())
        except Exception:  # noqa: BLE001
            pass
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), trust_env=True,
                                              connector=aiohttp.TCPConnector(ssl=ctx, limit=6),
                                              headers={"User-Agent": "Mozilla/5.0 daytrade-bot"})
        try:
            booted, last_f = False, 0.0
            while True:
                try:
                    if not booted:
                        await self.bootstrap()
                        booted = True
                    if time.time() - last_f > 300:
                        await self.fetch_funding()
                        last_f = time.time()
                    self.on_quote(await self.fetch_quote())
                    self.status, self.error = "실시간", ""
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    # TimeoutError() 처럼 내용이 빈 예외는 '코인 시세: ' 로만 찍혀 원인을 알 수 없었다 → 종류 이름을 남긴다
                    msg = str(e) or type(e).__name__
                    self.status, self.error = "시세 연결 끊김", msg[:120]
                    log.warning("코인 시세: %s", msg)
                    await asyncio.sleep(10)
                await asyncio.sleep(5)
        finally:
            await self._session.close()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self.run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
