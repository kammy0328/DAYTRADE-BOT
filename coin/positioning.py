"""코인: 비트코인 선물 '개인 쏠림 역추세' 페이퍼 매매.

4년(2023~2026) 검증에서 유일하게 남은 방향성 신호:
  바이낸스 선물의 개인 계좌 롱/숏 비율이 최근 180일 중 상위 2.5% 로 롱에 쏠리면 매도(숏),
  하위 2.5% 로 숏에 쏠리면 매수(롱). 48시간 보유 후 정리. 진입가에서 8% 불리하면 손절.
  설정 216가지 비교(2026-12): 기준 기간이 길수록(180일), 보유가 길수록(48~96시간) 수익·낙폭이 모두 나아짐.
  이전 값(90일·5%·24시간)은 4년 +81%·낙폭 31%, 지금 값은 +115%·낙폭 14% (1배, 네 해 모두 +, 한 달에 2~3회).
스캘핑이 아니다 (1분봉 스캘핑은 수수료 때문에 전부 손실이었음). 지금은 가상 매매만 한다.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import ssl
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp

log = logging.getLogger("coin")

VISION = "https://data.binance.vision/data/futures/um/daily/metrics/{s}USDT/{s}USDT-metrics-{d}.zip"
BN_RATIO = "https://fapi.binance.com/futures/data/globalLongShortAccountRatio"
OKX_TICKER = "https://www.okx.com/api/v5/market/ticker"
WIN_H = 24 * 180
MIN_H = WIN_H // 2
Q = 0.975
HOLD_S = 48 * 3600
STOP = 0.08
COST = 0.0012             # 왕복: 시장가 0.05% × 2 + 호가 차이


def quantile(sorted_vals: list[float], p: float) -> float:
    """pandas rolling().quantile() 과 같은 선형 보간."""
    n = len(sorted_vals)
    x = (n - 1) * p
    i = int(x)
    return sorted_vals[i] if i + 1 >= n else sorted_vals[i] + (sorted_vals[i + 1] - sorted_vals[i]) * (x - i)


def decide(history: list[float], cur: float) -> tuple[int, float, float]:
    """(방향, 숏 기준, 롱 기준). history = 지금 시간 이전의 시간별 비율 (최근 180일)."""
    h = [v for v in history[-WIN_H:] if v == v]
    if len(h) < MIN_H or cur != cur:
        return 0, float("nan"), float("nan")
    s = sorted(h)
    hi, lo = quantile(s, Q), quantile(s, 1 - Q)
    return (-1 if cur >= hi else 1 if cur <= lo else 0), hi, lo


class PositioningPaper:
    def __init__(self, data_dir: Path, notional: float = 1_000_000.0, coin: str = "BTC"):
        # coin: BTC (4년 +115%, 낙폭 13%) · ETH (같은 규칙으로 +126%, 낙폭 30%, 네 해 모두 +)
        self.coin = coin
        sfx = "" if coin == "BTC" else f"_{coin.lower()}"          # BTC 는 예전 파일 이름 그대로 (기록 유지)
        self.dir = Path(data_dir)
        self.path = self.dir / f"coin_futures_paper{sfx}.json"
        self.cache = self.dir / f"coin_ratio_cache{sfx}.json"
        self.hours: dict[int, float] = {}       # 시각(정시, 초) → 그 시간 마지막 비율
        self.price: float | None = None
        self.status = "기록 불러오는 중"
        self.error = ""
        self.last_snap = 0                       # 가장 최근 비율 시각
        self.state = {"notional": notional, "pos": None, "trades": [], "last_hour": 0}
        self._load()
        self._task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None
        self.levels = (float("nan"), float("nan"))
        self.cur = float("nan")
        self._last_in_hour: dict[int, int] = {}      # 인스턴스마다 따로 (BTC·ETH 가 섞이지 않게)

    # ------------------------------------------------------------------ 저장
    def _load(self) -> None:
        try:
            st = json.loads(self.path.read_text(encoding="utf-8"))
            self.state.update({k: st[k] for k in ("notional", "pos", "trades", "last_hour", "paused") if k in st})
        except (OSError, ValueError):
            pass
        try:
            self.hours = {int(k): float(v) for k, v in json.loads(self.cache.read_text(encoding="utf-8")).items()}
        except (OSError, ValueError):
            self.hours = {}

    def _save(self) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("선물 페이퍼 저장 실패: %s", e)

    def _save_cache(self) -> None:
        try:
            cut = time.time() - (WIN_H + 72) * 3600
            self.hours = {k: v for k, v in self.hours.items() if k >= cut}
            self.cache.write_text(json.dumps(self.hours), encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------------ 데이터
    def add_snap(self, ts: int, ratio: float) -> None:
        if ratio != ratio or ratio <= 0:
            return
        h = ts // 3600 * 3600
        if ts >= self._last_in_hour.get(h, 0):
            self._last_in_hour[h] = ts
            self.hours[h] = ratio
        self.last_snap = max(self.last_snap, ts)


    async def _vision_day(self, d: str) -> bool:
        async with self._session.get(VISION.format(s=self.coin, d=d)) as r:
            if r.status != 200:
                return False
            raw = await r.read()
        z = zipfile.ZipFile(io.BytesIO(raw))
        for line in z.read(z.namelist()[0]).decode().splitlines()[1:]:
            q = line.split(",")
            try:
                ts = int(datetime.strptime(q[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
                self.add_snap(ts, float(q[6]))
            except (ValueError, IndexError):
                continue
        return True

    async def bootstrap(self) -> None:
        """최근 180일 비율: 바이낸스 공개 기록 파일(하루 단위)에서. 한 번 받은 날은 저장해 두고 다시 받지 않는다."""
        self._last_in_hour = {h: h + 3599 for h in self.hours}      # 저장된 시간은 완성된 값
        today = datetime.now(timezone.utc).date()
        need = []
        for i in range(1, WIN_H // 24 + 3):
            d = today - timedelta(days=i)
            t0 = int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())
            if sum(1 for k in range(24) if t0 + k * 3600 in self.hours) < 24:
                need.append(d.isoformat())
        sem = asyncio.Semaphore(8)

        async def one(d):
            async with sem:
                for _ in range(3):
                    try:
                        return await self._vision_day(d)
                    except (aiohttp.ClientError, asyncio.TimeoutError, zipfile.BadZipFile):
                        await asyncio.sleep(1)
                return False
        got = await asyncio.gather(*(one(d) for d in need))
        self._save_cache()
        log.info("코인 선물 %s: 롱숏 비율 %d시간치 준비 (새로 받은 날 %d/%d)", self.coin, len(self.hours), sum(got), len(need))

    async def fetch_recent(self) -> None:
        """최근 41시간 (5분 간격): 바이낸스 선물 공개 통계. 키 필요 없음."""
        async with self._session.get(BN_RATIO, params={"symbol": f"{self.coin}USDT", "period": "5m", "limit": 500}) as r:
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}")
            rows = await r.json(content_type=None)
        for x in rows:
            self.add_snap(int(x["timestamp"]) // 1000, float(x["longShortRatio"]))

    async def fetch_price(self) -> float:
        async with self._session.get(OKX_TICKER, params={"instId": f"{self.coin}-USDT-SWAP"}) as r:
            d = await r.json(content_type=None)
        return float(d["data"][0]["last"])

    # ------------------------------------------------------------------ 매매 (가상)
    def on_price(self, ts: float, px: float) -> None:
        self.price = px
        pos = self.state["pos"]
        if not pos:
            return
        adverse = (pos["px"] - px) / pos["px"] * pos["side"]
        if adverse >= STOP:
            self._close(ts, pos["px"] * (1 - STOP * pos["side"]), "손절")
        elif ts - pos["t"] >= HOLD_S:
            self._close(ts, px, f"{HOLD_S // 3600}시간 경과")

    def _close(self, ts: float, px: float, why: str) -> None:
        pos = self.state["pos"]
        ret = (px / pos["px"] - 1) * pos["side"] - COST
        self.state["trades"].append({"t_in": pos["t"], "t_out": ts, "side": pos["side"], "px_in": pos["px"], "px_out": px,
                                     "ratio": pos["ratio"], "why": why, "net_pct": ret, "net_krw": ret * pos["notional"],
                                     "notional": pos["notional"]})
        self.state["trades"] = self.state["trades"][-300:]
        self.state["pos"] = None
        self._save()
        log.info("코인 선물 %s 페이퍼 정리 (%s): %+.2f%%", self.coin, why, ret * 100)

    def on_hour(self, hour: int, ts: float, px: float) -> int:
        """hour(정시, 초)가 끝난 직후 한 번: 그 시간 마지막 비율로 판단. 돌려주는 값 = 진입 방향 (0 = 없음)."""
        if hour <= self.state["last_hour"] or hour not in self.hours:
            return 0
        self.state["last_hour"] = hour
        hist = [self.hours[k] for k in sorted(self.hours) if k < hour]
        self.cur = self.hours[hour]
        side, hi, lo = decide(hist, self.cur)
        self.levels = (hi, lo)
        if side and self.state["pos"] is None and not self.paused:
            self.state["pos"] = {"t": ts, "side": side, "px": px, "ratio": self.cur, "notional": self.state["notional"],
                                 "qty": self.state["notional"] / px}
            log.info("코인 선물 %s 페이퍼 진입: %s · 롱숏 비율 %.2f (기준 %.2f / %.2f)", self.coin, "매수" if side > 0 else "매도", self.cur, lo, hi)
        else:
            side = 0
        self._save()
        return side

    # ------------------------------------------------------------------ 화면
    def snapshot(self, fx: float | None = None) -> dict:
        tr = self.state["trades"]
        pos = self.state["pos"]
        hi, lo = self.levels
        ks = sorted(self.hours)[-24 * 14:]
        out = {"coin": self.coin, "status": self.status, "error": self.error, "notional": self.state["notional"], "price": self.price,
               "paused": self.paused,
               "ratio": None if self.cur != self.cur else self.cur, "hi": None if hi != hi else hi, "lo": None if lo != lo else lo,
               "last_snap": self.last_snap, "rule": {"hold_h": HOLD_S // 3600, "stop": STOP, "q": Q, "win_days": WIN_H // 24},
               "trades": tr[-30:][::-1], "series": [[k, round(self.hours[k], 4)] for k in ks],
               "total": {"n": len(tr), "net_krw": sum(t["net_krw"] for t in tr), "wins": sum(1 for t in tr if t["net_krw"] > 0)},
               "pos": None}
        if pos and self.price:
            ret = (self.price / pos["px"] - 1) * pos["side"] - COST
            out["pos"] = {**pos, "now": self.price, "net_pct": ret, "net_krw": ret * pos["notional"],
                          "left_s": max(0, HOLD_S - (time.time() - pos["t"])), "stop_px": pos["px"] * (1 - STOP * pos["side"])}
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

    def refresh_levels(self) -> None:
        ks = sorted(self.hours)
        if len(ks) < 2:
            return
        self.cur = self.hours[ks[-1]]
        _, hi, lo = decide([self.hours[k] for k in ks[:-1]], self.cur)
        self.levels = (hi, lo)

    # ------------------------------------------------------------------ 실행
    async def run(self) -> None:
        ctx = ssl.create_default_context()
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30), trust_env=True,
                                              connector=aiohttp.TCPConnector(ssl=ctx, limit=10),
                                              headers={"User-Agent": "Mozilla/5.0 daytrade-bot"})
        try:
            booted, last_recent = False, 0.0
            while True:
                try:
                    if not booted:
                        await self.bootstrap()
                        booted = True
                    now = time.time()
                    px = await self.fetch_price()
                    self.on_price(now, px)
                    if now - last_recent > 60:
                        last_recent = now
                        try:
                            await self.fetch_recent()
                            self.error = ""
                        except Exception as e:  # noqa: BLE001
                            self.error = f"바이낸스 통계 연결 안 됨 ({str(e)[:60]})"
                        self._save_cache()
                        self.refresh_levels()
                    prev = int(now // 3600 * 3600) - 3600        # 방금 끝난 시간
                    fresh = self.last_snap >= prev + 3000         # 그 시간 50분 이후 값이 들어왔는지
                    if fresh and now - (prev + 3600) < 900:       # 정시 뒤 15분 안에만 진입 판단
                        self.on_hour(prev, now, px)
                    stale = now - self.last_snap > 4200
                    self.status = "데이터 지연 · 새 진입 멈춤" if stale else "실시간"
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    # TimeoutError() 처럼 내용이 빈 예외는 '코인 선물: ' 로만 찍혀 원인을 알 수 없었다 → 종류 이름을 남긴다
                    msg = str(e) or type(e).__name__
                    self.status, self.error = "연결 끊김", msg[:120]
                    log.warning("코인 선물: %s", msg)
                    await asyncio.sleep(20)
                await asyncio.sleep(20)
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
