"""코인 현물(업비트)·코인 선물(바이낸스) 탭: 전략 자동 선택 · 가상 매매 · 조건을 넘으면 실거래 · 스스로 진단.

흐름 (사용자가 고를 것 없음)
1. 하루 한 번 4년 기록을 새로 받아(coin.history) 코인·전략 종류마다 설정을 워크포워드로 고른다 (coin.strategies.evaluate).
   두 해 모두 이익·낙폭 25% 미만인 것만 '매매 후보'. 없으면 그 코인은 관망.
2. 탭은 항상 가상 매매(페이퍼)로 돈다. 백테스트와 같은 규칙·같은 비용.
3. 현물은 업비트 키가 확인되고 그 코인이 워크포워드 후보(백테스트 통과)면 가상 기간 없이 바로 실거래로 올린다.
   실거래 몫은 내 자산의 일부(기본 5%)와 업비트 원화 잔고 중 작은 값. 봇이 산 수량만 판다 (원래 들고 있던 코인은 안 건드림).
4. 실거래에서 낙폭이 기준을 넘거나, 다시 계산했을 때 후보에서 빠지면 가상 매매로 내리고 원인을 적는다.
5. 진단: 최근 30일 실제(가상) 결과를 같은 기간 백테스트와 비교해 '실행 차이'인지 '전략이 시장에 안 맞는 구간'인지 가른다.
선물은 가상 매매만 한다 (실거래 연결은 거래소·키가 정해지면 붙인다).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from coin import strategies as S
from core.live_lock import live_lock
from core.tasks import spawn

log = logging.getLogger("coin")
COINS = ("BTC", "ETH")
DAY = 86400
DEMOTE_DD = 0.10
TUNE_EVERY = 20 * 3600
FUND_H = 0.0001 / 8           # 선물 가상 매매의 시간당 펀딩비 추정 (보통 8시간 0.01%)


def _now() -> float:
    return time.time()


class Lane:
    def __init__(self, hub: "CryptoHub", kind: str):
        self.hub, self.kind = hub, kind
        self.label = "코인 현물" if kind == "spot" else "코인 선물"
        self.path = hub.dir / f"lane_{kind}.json"
        self.price: dict[str, float | None] = {c: None for c in COINS}
        self.status = "준비 중"
        self.error = ""
        self.days: dict[str, list[tuple]] = {}             # 현물 변동성 돌파용 업비트 일봉
        self.days_at = 0.0
        self.st = {"share": 0.05, "capital": 0.0, "coins": {}, "log": []}
        self._load()
        for c in COINS:
            self.st["coins"].setdefault(c, {"equity": 0.0, "peak": 0.0, "pos": None, "trades": [], "mode": "paper",
                                            "since": _now(), "demoted_at": 0.0, "last_hour": 0, "vb_day": 0, "doctor": None})

    # ------------------------------------------------------------------ 저장
    def _load(self) -> None:
        try:
            self.st.update(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.st, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("%s 저장 실패: %s", self.label, e)

    def note(self, text: str, tg: bool = False) -> None:
        self.st["log"] = (self.st["log"] + [{"t": _now(), "m": text}])[-80:]
        log.info("%s: %s", self.label, text)
        if tg:
            self.hub.notify(f"[{self.label}] {text}")

    # ------------------------------------------------------------------ 자금
    def ensure_capital(self) -> None:
        """운용 몫: 내 자산 × share (보유가 없을 때만 다시 맞춘다). 자산을 모르면 50만원."""
        tot = self.hub.assets_fn() or 0.0
        cap = round((tot * self.st["share"]) if tot > 0 else 500_000.0, -3)
        busy = any(self.st["coins"][c]["pos"] for c in COINS)
        if not self.st["capital"] or (not busy and abs(cap - self.st["capital"]) > self.st["capital"] * 0.2):
            self.st["capital"] = cap
            for c in COINS:
                cc = self.st["coins"][c]
                if not cc["pos"]:
                    cc["equity"] = cc["peak"] = cap / len(COINS)

    def reset_paper(self) -> dict:
        """가상 매매 중인 코인만 처음부터 (실거래 코인의 기록·보유는 그대로)."""
        n, names = 0, []
        for c in COINS:
            cc = self.st["coins"][c]
            if cc["mode"] != "paper" or (cc["pos"] or {}).get("live"):   # 가상으로 내렸어도 실제 보유가 남아 있으면 지우지 않는다
                continue
            n += len(cc["trades"])
            cc.update(pos=None, trades=[], since=_now(), doctor=None, vb_day=0, last_hour=0)
            cc["equity"] = cc["peak"] = (self.st["capital"] or 500_000.0) / len(COINS)
            names.append(c)
        if names:
            self.note(f"가상 기록을 처음부터: {', '.join(names)}")
            self.save()
        return {"ok": True, "n": n, "msg": f"{', '.join(names)} {n}건" if names else "가상 매매 중인 코인이 없습니다"}

    # ------------------------------------------------------------------ 전략
    def plan(self, coin: str) -> tuple[str | None, dict | None, bool]:
        """(전략 종류, 설정, 매매 후보인지). 조정 계산 결과가 없으면 연구에서 고른 기본값으로 가상 매매만."""
        tu = (self.hub.tune.get(self.kind) or {}).get(coin)
        if tu:
            if tu.get("use"):
                return tu["use"], tu["params"], True
            return tu.get("paper"), tu.get("paper_params"), False      # 후보 없음: 가상 매매로만 기록
        fam, p = S.DEFAULTS[(self.kind, coin)]
        return fam, p, False

    def cost(self) -> float:
        return S.SPOT_COST if self.kind == "spot" else S.FUT_COST

    # ------------------------------------------------------------------ 한 번 돌기
    async def step(self) -> None:
        await self._prices()
        now = _now()
        self.ensure_capital()
        self._lock_check(now)
        for c in COINS:
            px = self.price.get(c)
            if not px:
                continue
            cc = self.st["coins"][c]
            pos = cc["pos"]
            if pos:
                await self._manage(c, cc, pos, px, now)
            if not cc["pos"]:
                await self._entries(c, cc, px, now)
        self._promotion(now)
        self.status = "실시간" if any(self.price.values()) else "시세 연결 안 됨"

    async def _prices(self) -> None:
        if self.kind == "spot":
            try:
                tk = await self.hub.upbit.tickers([f"KRW-{c}" for c in COINS])
                for c in COINS:
                    r = tk.get(f"KRW-{c}")
                    self.price[c] = float(r["trade_price"]) if r else None
                self.error = ""
            except Exception as e:  # noqa: BLE001
                self.error = f"업비트 시세 연결 안 됨 ({str(e)[:60]})"
            if _now() - self.days_at > 1800:
                for c in COINS:
                    try:
                        self.days[c] = await self.hub.upbit.days(f"KRW-{c}", 30)
                    except Exception:  # noqa: BLE001
                        pass
                self.days_at = _now()
        else:
            for c in COINS:
                src = self.hub.ratio_src.get(c)
                self.price[c] = getattr(src, "price", None) if src else None

    async def _manage(self, c: str, cc: dict, pos: dict, px: float, now: float) -> None:
        side = pos["side"]
        adverse = (pos["px"] - px) / pos["px"] * side
        why = None
        if adverse >= pos.get("stop", S.STOP):
            why = "손절"
        elif now >= pos["exit_at"]:
            why = "보유 시간 끝" if pos["family"] == "pos" else "다음 날 시가"
        if why:
            await self._exit(c, cc, px, now, why)

    async def _entries(self, c: str, cc: dict, px: float, now: float) -> None:
        fam, p, ok = self.plan(c)
        if not fam or not p:
            return
        trading = ok or cc["mode"] == "paper"       # 후보가 없으면 가상 매매만 (기본값), 실거래는 후보일 때만
        if not trading:
            return
        if fam == "pos":
            src = self.hub.ratio_src.get(c)
            hours = getattr(src, "hours", {}) or {}
            prev = int(now // 3600 * 3600) - 3600                     # 방금 끝난 시간
            fresh = getattr(src, "last_snap", 0) >= prev + 3000         # 그 시간 50분 이후 값까지 들어왔는지
            if prev <= cc["last_hour"] or prev not in hours or not fresh or now - (prev + 3600) > 900:
                return
            cc["last_hour"] = prev
            win = 24 * p["win_d"]
            keys = [k for k in sorted(hours) if k <= prev][-(win + 1):]
            sig = S.pos_signals([hours[k] for k in keys], win, p["q"])[-1] if keys else 0
            if sig == 0 or (self.kind == "spot" and sig < 0):
                return
            await self._enter(c, cc, sig, px, now, fam, p, exit_at=now + p["hold_h"] * 3600,
                              why=f"롱숏 비율 {hours[prev]:.2f} (최근 {p['win_d']}일 {'하위' if sig > 0 else '상위'} {p['q'] * 100:g}%)")
        elif fam == "vb" and self.kind == "spot":
            days = self.days.get(c) or []
            if not days:
                return
            today0 = int(now // DAY * DAY)
            if days[-1][0] != today0 or cc["vb_day"] == today0:
                return
            tgt, okf = S.vb_target(days, p["k"], p["ma"])
            if tgt is None or not okf or px < tgt:
                return
            cc["vb_day"] = today0
            await self._enter(c, cc, 1, max(px, tgt), now, fam, p, exit_at=today0 + DAY + 60,
                              why=f"오늘 시가 + {p['k']:g}×어제 범위 = {tgt:,.0f} 돌파")

    # ------------------------------------------------------------------ 진입·청산
    async def _enter(self, c, cc, side, px, now, fam, p, exit_at, why) -> None:
        notional = cc["equity"]
        live = cc["mode"] == "live" and self.kind == "spot"
        qty = notional / px
        if live and live_lock().on:
            return
        if live:
            try:
                acct = await self.hub.upbit.accounts()
                krw = acct.get("KRW", {}).get("balance", 0.0)
                amt = min(notional, krw * 0.995)
                if amt < 5_000:
                    self.note(f"{c} 실거래 매수 건너뜀: 업비트 원화 {krw:,.0f}원 (최소 5,000원)", tg=True)
                    return
                o = await self.hub.upbit.buy_krw(f"KRW-{c}", amt)
                f = await self.hub.upbit.wait_done(o["uuid"])
                if f["volume"] <= 0:
                    self.note(f"{c} 실거래 매수가 체결되지 않았습니다 ({f['state']})", tg=True)
                    return
                qty, px, notional = f["volume"], f["avg"], f["funds"] + f["fee"]
            except Exception as e:  # noqa: BLE001
                self.note(f"{c} 실거래 매수 실패: {e}", tg=True)
                return
        cc["pos"] = {"side": side, "px": px, "t": now, "qty": qty, "notional": notional, "family": fam, "params": p,
                     "stop": p.get("stop", S.STOP) if fam == "pos" else 0.12, "exit_at": exit_at, "live": live, "why": why}
        self.note(f"{c} {'실거래' if live else '가상'} {'매수' if side > 0 else '매도'} {px:,.2f} · {why}", tg=live)
        self.save()

    async def _exit(self, c, cc, px, now, why) -> None:
        pos = cc["pos"]
        net_pct = (px / pos["px"] - 1) * pos["side"] - self.cost()
        if self.kind == "fut":
            net_pct -= pos["side"] * FUND_H * (now - pos["t"]) / 3600
        if pos.get("live"):
            try:
                acct = await self.hub.upbit.accounts()
                have = acct.get(c, {}).get("balance", 0.0)
                vol = min(pos["qty"], have)                      # 봇이 산 만큼만 (원래 있던 코인은 그대로)
                if vol <= 0:
                    self.note(f"{c} 실거래 매도: 업비트에 남은 수량이 없습니다 (직접 팔았을 수 있음)", tg=True)
                    cc["pos"] = None
                    self.save()
                    return
                o = await self.hub.upbit.sell_volume(f"KRW-{c}", vol)
                f = await self.hub.upbit.wait_done(o["uuid"])
                proceeds = f["funds"] - f["fee"]
                net_pct = proceeds / pos["notional"] - 1
                px = f["avg"] or px
            except Exception as e:  # noqa: BLE001
                self.note(f"{c} 실거래 매도 실패, 다음에 다시 시도: {e}", tg=True)
                return
        cc["equity"] *= 1 + net_pct
        cc["peak"] = max(cc["peak"], cc["equity"])
        cc["trades"] = (cc["trades"] + [{"t_in": pos["t"], "t_out": now, "side": pos["side"], "px_in": pos["px"], "px_out": px,
                                         "net_pct": net_pct, "net_krw": net_pct * pos["notional"], "why": why,
                                         "family": pos["family"], "live": bool(pos.get("live"))}])[-300:]
        cc["pos"] = None
        self.note(f"{c} {'실거래' if pos.get('live') else '가상'} 정리 ({why}) {net_pct * 100:+.2f}%", tg=bool(pos.get("live")))
        self.save()

    # ------------------------------------------------------------------ 실거래 올리기·내리기
    def promote_check(self, c: str, now: float) -> tuple[bool, str]:
        cc = self.st["coins"][c]
        if self.kind != "spot":
            return False, "선물은 가상 매매만 합니다 (실거래 거래소 연결 전)"
        if not self.hub.upbit.ready:
            return False, "업비트 키가 없어 가상 매매만 합니다 (설정 > 업비트)"
        if not self.hub.upbit_ok:
            return False, "업비트 키 확인 중 (주문 권한·허용 IP 확인)"
        fam, _, ok = self.plan(c)
        if not ok:
            return False, "워크포워드 두 해 모두 이익인 전략이 없어 가상 매매만"
        if now - cc["demoted_at"] < 7 * DAY:
            return False, "최근 실거래에서 내려와 7일 쉬는 중"
        if live_lock().on:
            return False, "조건은 넘었지만 실거래 잠금 중이라 가상 매매만"
        return True, "조건 충족"

    def _lock_check(self, now: float) -> None:
        """실거래 잠금 중이면 실거래 코인을 가상 매매로 돌린다. 실제 보유가 있으면 규칙대로 팔 때까지 관리한다 (pos.live).
        성적 때문에 내리는 것이 아니라서 7일 쉬기는 걸지 않는다."""
        if not live_lock().on:
            return
        for c in COINS:
            cc = self.st["coins"][c]
            if cc["mode"] == "live":
                cc["mode"], cc["since"] = "paper", now
                self.note(f"{c} 실거래 잠금: 가상 매매로 돌립니다" + (" · 실제 보유분은 규칙대로 정리" if cc["pos"] else ""), tg=True)
                self.save()

    def _promotion(self, now: float) -> None:
        for c in COINS:
            cc = self.st["coins"][c]
            if cc["mode"] == "paper":
                ok, _ = self.promote_check(c, now)
                if ok and not cc["pos"]:     # 가상 보유가 있으면 정리된 뒤 바로 (가상·실제 보유가 섞이지 않게)
                    cc["mode"] = "live"
                    cc["equity"] = cc["peak"] = self.st["capital"] / len(COINS)
                    self.note(f"{c} 실거래 시작: 워크포워드(백테스트) 통과 · 운용 {cc['equity']:,.0f}원", tg=True)
                    self.save()
            else:
                dd = 1 - cc["equity"] / cc["peak"] if cc["peak"] else 0.0
                _, _, ok = self.plan(c)
                lim = max(DEMOTE_DD, 1.2 * self._wf_mdd(c))
                if dd > lim or not ok:
                    cc["mode"], cc["demoted_at"], cc["since"] = "paper", now, now
                    self.note(f"{c} 실거래 → 가상 매매: " + (f"낙폭 {dd * 100:.1f}% > 기준 {lim * 100:.0f}%" if dd > lim else "다시 계산에서 매매 후보 탈락")
                              + (" · 보유분은 규칙대로 정리" if cc["pos"] else ""), tg=True)
                    self.save()

    def _wf_mdd(self, c: str) -> float:
        tu = (self.hub.tune.get(self.kind) or {}).get(c) or {}
        fam = tu.get("use")
        if not fam:
            return 0.0
        return max((x["mdd"] for x in tu["families"][fam]["oos"]), default=0.0)

    # ------------------------------------------------------------------ 진단
    def diagnose(self, c: str, bt_recent: list[tuple], now: float) -> dict:
        """최근 30일: 실제(가상·실거래) 결과 vs 같은 기간 백테스트. 차이가 크면 실행 문제, 둘 다 나쁘면 시장 국면."""
        cc = self.st["coins"][c]
        a = max(now - 30 * DAY, float(cc.get("since") or 0.0))    # 켜기 전 백테스트 진입은 놓친 게 아니다
        act = [t for t in cc["trades"] if t["t_in"] >= a]
        bt = [x for x in bt_recent if x[0] >= a]
        r_act = _comp([t["net_pct"] for t in act])
        r_bt = _comp([x[1] for x in bt])
        if not act and not bt:
            verdict, action = "신호 없음", ("최근 30일 진입 조건이 없었습니다" if a <= now - 30 * DAY + 1
                                          else f"켠 뒤 {max(1, int((now - a) // 3600))}시간 동안 진입 조건이 없었습니다")
        elif bt and not act:
            verdict, action = "신호를 놓침", "백테스트는 진입했는데 실제로는 없었습니다. 시세·롱숏 비율 데이터 지연을 확인합니다"
        elif r_act < r_bt - 0.03:
            verdict, action = "실행 차이", (f"같은 기간 백테스트 {r_bt * 100:+.1f}% 보다 {abs(r_act - r_bt) * 100:.1f}%p 나쁨: 체결 시점·비용 차이. "
                                           "비용 추정을 올려 다시 계산합니다")
        elif r_bt < 0:
            verdict, action = "시장 국면", (f"백테스트도 {r_bt * 100:+.1f}%: 전략이 지금 시장에 안 맞는 구간. "
                                          "매일 다시 계산해 두 해 기준을 못 넘으면 관망으로 바꿉니다")
        else:
            verdict, action = "정상", f"실제 {r_act * 100:+.1f}% · 같은 기간 백테스트 {r_bt * 100:+.1f}%"
        d = {"at": now, "verdict": verdict, "action": action, "act": r_act, "bt": r_bt, "n_act": len(act), "n_bt": len(bt)}
        cc["doctor"] = d
        if verdict == "실행 차이":
            self.hub.cost_bump[(self.kind, c)] = min(0.004, self.hub.cost_bump.get((self.kind, c), 0.0) + 0.0005)
        return d

    # ------------------------------------------------------------------ 화면
    def _trend_view(self, c: str, now: float) -> dict | None:
        if self.kind != "spot":
            return None
        up, why = self.hub.trend_ok(c, now)
        return {"ok": up, "text": why}

    def view(self) -> dict:
        now = _now()
        coins = {}
        for c in COINS:
            cc = self.st["coins"][c]
            fam, p, ok = self.plan(c)
            tu = (self.hub.tune.get(self.kind) or {}).get(c)
            pos = cc["pos"]
            px = self.price.get(c)
            pv = None
            if pos and px:
                r = (px / pos["px"] - 1) * pos["side"] - self.cost()
                pv = {**pos, "now": px, "net_pct": r, "net_krw": r * pos["notional"], "left_s": max(0, pos["exit_at"] - now)}
            tr = cc["trades"]
            pr_ok, pr_why = self.promote_check(c, now) if cc["mode"] == "paper" else (True, "실거래 중")
            coins[c] = {"price": px, "mode": cc["mode"], "family": fam, "params": p, "eligible": ok,
                        "label": S.param_label(fam, p) if fam and p else "관망",
                        "equity": cc["equity"], "peak": cc["peak"], "pos": pv, "trades": tr[-30:][::-1],
                        "total": {"n": len(tr), "net_krw": sum(t["net_krw"] for t in tr), "wins": sum(1 for t in tr if t["net_pct"] > 0)},
                        "promote": {"ok": pr_ok, "why": pr_why}, "doctor": cc.get("doctor"),
                        "tune": _tune_view(tu), "trend": self._trend_view(c, now)}
        return {"kind": self.kind, "label": self.label, "status": self.status, "error": self.error,
                "capital": self.st["capital"], "share": self.st["share"], "coins": coins, "log": self.st["log"][-20:][::-1],
                "tune_at": self.hub.tune_at, "tune_status": self.hub.tune_status, "upbit": self.hub.upbit.ready}


def _comp(rs: list[float]) -> float:
    e = 1.0
    for r in rs:
        e *= 1 + r
    return e - 1


def _tune_view(tu: dict | None) -> dict | None:
    if not tu:
        return None
    out = {"use": tu.get("use"), "families": {}}
    for f, v in (tu.get("families") or {}).items():
        out["families"][f] = {"label": v["label"], "pick": v["pick_label"], "eligible": v["eligible"],
                              "oos": [{"net": x["net"], "mdd": x["mdd"], "n": x["n"]} for x in v["oos"]],
                              "full": v["full"]}
    return out


class CryptoHub:
    """두 탭이 같이 쓰는 것: 4년 기록·조정 계산·업비트 연결·롱숏 비율(기존 선물 페이퍼가 모으는 값)."""

    def __init__(self, data_dir: Path, ratio_src: dict, notify=lambda text: None, assets_fn=lambda: None, keys_fn=lambda: {}):
        from coin.upbit import Upbit
        self.dir = Path(data_dir)
        self.ratio_src = ratio_src
        self.notify = notify
        self.assets_fn = assets_fn
        self.keys_fn = keys_fn
        k = keys_fn() or {}
        self.upbit = Upbit(k.get("upbit_access_key", ""), k.get("upbit_secret_key", ""))
        self.upbit_ok = False
        self.tune_path = self.dir / "lane_tune.json"
        self.tune: dict = {}
        self.tune_at = 0.0
        self.trend30: dict[str, float] = {}
        self.trend_cl: dict[str, list] = {}           # 코인 → [(날 시작 시각, 종가)] 최근 지난 날들 (200일선 참고용, USDT)
        self.tune_status = "아직 계산 전 (연구에서 고른 기본값으로 가상 매매)"
        self.cost_bump: dict = {}
        try:
            body = json.loads(self.tune_path.read_text(encoding="utf-8"))
            self.tune, self.tune_at = body.get("tune", {}), float(body.get("at", 0))
            self.cost_bump = {tuple(k.split(":")): v for k, v in body.get("bump", {}).items()}
            self.trend30 = {k: float(v) for k, v in (body.get("trend30") or {}).items()}
            self.trend_cl = {k: [tuple(x) for x in v] for k, v in (body.get("trend_cl") or {}).items()}
            self.tune_status = "지난 계산 결과 사용"
            if body.get("v", 1) != S.TUNE_V:         # 계산 규칙이 바뀌었으면 켜자마자 다시 계산
                self.tune_at = 0.0
                self.tune_status = "계산 방식이 바뀌어 다시 계산합니다 (그동안 지난 결과 사용)"
        except (OSError, ValueError):
            pass
        self.spot = Lane(self, "spot")
        self.fut = Lane(self, "fut")
        self._tasks: list[asyncio.Task] = []

    def lanes(self) -> list[Lane]:
        return [self.spot, self.fut]

    def trend_ok(self, c: str, now: float) -> tuple[bool | None, str]:
        """추세 참고: 전날 종가가 200일 평균 위인가 (바이낸스 USDT 일봉). 매매 규칙에는 안 쓰고 화면·배분 판단에만."""
        today0 = int(now // DAY * DAY)
        cl = [x for d, x in (self.trend_cl.get(c) or []) if d < today0]
        ok, last, ma = S.trend_now(cl)
        if ok is None:
            return None, "200일 평균 계산 전"
        return ok, (f"200일선 {'위 · 상승 추세' if ok else '아래 · 하락 추세'} (전날 {last:,.0f} · 평균 {ma:,.0f} USDT)")

    def _trend_from_disk(self) -> None:
        from coin.history import History
        for c in COINS:
            try:
                h = History(self.dir, c)
                if h.k:
                    self._set_trend(c, h.series())
            except Exception:  # noqa: BLE001
                pass

    def _set_trend(self, c: str, ser) -> None:
        days = S.daily_from_hourly(*ser[:5])
        now0 = int(_now() // DAY * DAY)
        self.trend_cl[c] = [(d[0], d[4]) for d in days if d[0] < now0][-(S.SPOT_TREND_D + 10):]

    def set_keys(self, access: str, secret: str) -> None:
        self.upbit.access, self.upbit.secret = access, secret
        self.upbit_ok = False

    async def check_upbit(self) -> dict:
        if not self.upbit.ready:
            self.upbit_ok = False
            return {"ok": False, "msg": "업비트 키가 없습니다"}
        try:
            acct = await self.upbit.accounts()
        except Exception as e:  # noqa: BLE001
            self.upbit_ok = False
            return {"ok": False, "msg": str(e)}
        self.upbit_ok = True
        return {"ok": True, "msg": f"연결됨 · 원화 {acct.get('KRW', {}).get('balance', 0):,.0f}원"}

    # ------------------------------------------------------------------ 조정 계산 (하루 한 번)
    async def retune(self, force: bool = False) -> None:
        if not force and _now() - self.tune_at < TUNE_EVERY:
            return
        from coin.history import History
        self.tune_status = "4년 기록 받는 중"
        res: dict = {"spot": {}, "fut": {}}
        for c in COINS:
            h = History(self.dir, c)
            try:
                await h.update(progress=lambda m: setattr(self, "tune_status", m))
            except Exception as e:  # noqa: BLE001
                self.tune_status = f"기록 받기 실패 ({str(e)[:60]}), 지난 결과 유지"
                await asyncio.to_thread(self._trend_from_disk)   # 200일선 참고값은 갖고 있는 기록으로라도
                return
            ser = h.series()
            cl = ser[4]
            if len(cl) > 24 * 30:
                self.trend30[c] = cl[-1] / cl[-24 * 30 - 1] - 1 if cl[-24 * 30 - 1] else 0.0   # 배분 판단용 30일 흐름
            self._set_trend(c, ser)
            if len(ser[0]) < 24 * 400:
                self.tune_status = f"{c} 기록이 아직 짧습니다 ({len(ser[0]) // 24}일)"
                continue
            now = int(_now())
            for lane in ("spot", "fut"):
                bump = self.cost_bump.get((lane, c), 0.0)
                r = await asyncio.to_thread(S.evaluate, lane, c, *ser, now, bump)
                prev = (self.tune.get(lane) or {}).get(c) or {}
                if prev.get("use") and r.get("use") != prev.get("use"):
                    self.notify(f"[{'코인 현물' if lane == 'spot' else '코인 선물'}] {c} 전략 바뀜: {S.LABEL.get(prev['use'], prev['use'])} → "
                                f"{S.LABEL.get(r.get('use'), '관망') if r.get('use') else '관망'}")
                res[lane][c] = r
                # 진단: 지금 설정의 최근 백테스트 거래로 실제와 비교
                fam, p = r.get("use"), r.get("params")
                lane_o = self.spot if lane == "spot" else self.fut
                fam, p = fam or r.get("paper"), p or r.get("paper_params")
                if fam and p:
                    bt = _trades_for(lane, fam, p, ser)
                    lane_o.diagnose(c, bt, _now())
        self.tune = res
        self.tune_at = _now()
        self.tune_status = "계산 완료"
        try:
            self.tune_path.write_text(json.dumps({"tune": res, "at": self.tune_at, "trend30": self.trend30, "v": S.TUNE_V,
                                                  "trend_cl": self.trend_cl,
                                                  "bump": {f"{a}:{b}": v for (a, b), v in self.cost_bump.items()}}), encoding="utf-8")
        except OSError:
            pass
        for ln in self.lanes():
            ln.save()

    # ------------------------------------------------------------------ 실행
    async def run(self) -> None:
        if not self.trend_cl:                       # 예전 계산 파일엔 200일선 참고값이 없다 → 갖고 있는 기록으로 바로
            await asyncio.to_thread(self._trend_from_disk)
        if self.upbit.ready:
            await self.check_upbit()
        last_tune_try = last_check = 0.0
        while True:
            if self.upbit.ready and _now() - last_check > 3600:        # 키·허용 IP 가 아직 유효한지 한 시간마다
                last_check = _now()
                await self.check_upbit()
            for ln in self.lanes():
                try:
                    await ln.step()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    ln.error = str(e)[:120]
                    log.warning("%s: %s", ln.label, e)
            if _now() - last_tune_try > 1800:
                last_tune_try = _now()
                spawn(self._tune_safe())
            await asyncio.sleep(15)

    async def _tune_safe(self) -> None:
        try:
            await self.retune()
        except Exception as e:  # noqa: BLE001
            self.tune_status = f"계산 실패: {str(e)[:80]}"
            log.warning("코인 조정 계산 실패: %s", e)

    def start(self) -> None:
        self._tasks.append(asyncio.get_running_loop().create_task(self.run()))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._tasks = []
        for ln in self.lanes():
            ln.save()
        await self.upbit.close()


def _trades_for(lane: str, fam: str, p: dict, ser) -> list[tuple]:
    return S.trades_for(lane, fam, p, *ser)
