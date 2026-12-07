"""자동 판단: 장 마감 뒤 최근 거래일을 후보 전략마다 리플레이해 성적표를 갱신하고 다음 거래일 전략을 고른다.

- 후보: 모멘텀 돌파(여러 청산 방식), 눌림 재돌파, 시초 구간 돌파(ORB), 스캘핑 2종
- 성적표(data/wf_matrix_{market}.json): 후보 × 날짜 → 그날 순수익률. 이미 계산한 날은 다시 돌리지 않는다
- 고르는 법: 직전 10거래일 일별 수익의 샤프 비율이 가장 높은 후보. 모든 후보가 0 이하면 그날은 관망
- 결과는 data/active_params_{market}.json 에 쓰고, 엔진이 다음 거래일 시작 전에 다시 읽는다
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date

from backtest.walkforward import candidates, make_settings, walk_forward, write_active
from config.settings import DATA_DIR

log = logging.getLogger("auto_tune")

LOOKBACK = 10
METRIC = "sharpe"
KEEP_DAYS = 30
MIN_DAYS = 3

LABELS = {
    "mom_base": "모멘텀 돌파",
    "mom_classic": "모멘텀 돌파 (예전 기본값)",
    "mom_classic_exit": "모멘텀 돌파 (일반 청산)",
    "mom_staged": "모멘텀 돌파 + 단계별 청산",
    "pb_default": "눌림 재돌파",
    "pb_morning": "눌림 재돌파 (오전만)",
    "orb": "시초 구간 돌파",
    "scalp_tight": "스캘핑 (+0.6% 익절 / -0.4% 손절)",
    "scalp_wide": "스캘핑 (+1.0% 익절 / -0.5% 손절)",
}


def label(name: str | None) -> str:
    if not name:
        return "관망"
    return LABELS.get(name, name)


class AutoTuner:
    def __init__(self, settings, client=None, dataset_builder=None):
        self.s = settings
        self.market = settings.market
        self.cli = client
        self.path = DATA_DIR / f"wf_matrix_{self.market.lower()}.json"
        self.status = ""
        self.running = False
        self.last_result: dict | None = None
        self._build = dataset_builder        # 테스트에서 가짜 데이터셋 주입

    # ------------------------------------------------------------------ 성적표
    def load(self) -> dict[str, dict[str, float]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8")).get("matrix", {})
        except (OSError, ValueError):
            return {}

    def save(self, mat: dict) -> None:
        keys = sorted({d for row in mat.values() for d in row})[-KEEP_DAYS:]
        keep = set(keys)
        mat = {k: {d: v for d, v in row.items() if d in keep} for k, row in mat.items()}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"market": self.market, "matrix": mat}, ensure_ascii=False), encoding="utf-8")

    # ------------------------------------------------------------------ 실행
    async def _dataset(self, n_days: int):
        if self._build is not None:
            return await self._build(n_days)
        from backtest.toss_dataset import build_from_toss
        return await build_from_toss(self.s, self.market, n_days, progress=lambda *_: None,
                                     cli=self.cli, include_today=True)

    async def run(self) -> dict:
        self.running = True
        try:
            mat = self.load()
            cands = candidates(self.market)
            have = sorted({d for row in mat.values() for d in row})
            n = LOOKBACK + 2 if len(have) < LOOKBACK else 3
            self.status = f"최근 {n}거래일 시세 받는 중"
            ds = await self._dataset(n)
            days: list[date] = ds.days()
            for i, (name, ov) in enumerate(cands.items()):
                row = mat.setdefault(name, {})
                todo = [d for d in days if d.isoformat() not in row]
                if not todo:
                    continue
                self.status = f"전략 비교 중 {i + 1}/{len(cands)} · {label(name)}"
                per_day = await asyncio.to_thread(_replay_blocking, self.market, ov, ds, todo)
                for d, ret in per_day.items():
                    row[d] = ret
                self.save(mat)
            mat = {k: v for k, v in self.load().items() if k in cands}
            return self.decide(mat)
        finally:
            self.running = False

    def decide(self, mat: dict[str, dict[str, float]]) -> dict:
        keys = sorted({d for row in mat.values() for d in row})[-KEEP_DAYS:]
        if len(keys) < MIN_DAYS:
            self.status = f"비교할 거래일이 부족합니다 ({len(keys)}일). 기본 전략으로 매매합니다"
            self.last_result = {"pick": None, "trade": True, "days": len(keys)}
            return self.last_result
        lb = min(LOOKBACK, len(keys))
        nxt = walk_forward(mat, keys + ["next"], lb, METRIC, min_days=lb)[-1]
        write_active(self.market, nxt.pick, nxt.score, lb, "next")
        hist = keys[-lb:]
        table = sorted(((sum(mat[k].get(d, 0.0) for d in hist), k) for k in mat), reverse=True)
        self.last_result = {"pick": nxt.pick, "label": label(nxt.pick), "score": nxt.score, "trade": nxt.pick is not None,
                            "days": lb, "ranking": [(label(k), round(v * 100, 2)) for v, k in table[:5]]}
        self.status = (f"다음 거래일: {label(nxt.pick)} (최근 {lb}일 기준)" if nxt.pick
                       else f"다음 거래일: 관망 (최근 {lb}일 동안 모든 전략이 손실)")
        log.info("%s 자동 판단 결과: %s", self.market, self.last_result)
        return self.last_result


def _replay_blocking(market: str, ov: dict, ds, days: list[date]) -> dict[str, float]:
    """별도 스레드의 별도 이벤트 루프에서 리플레이 (실시간 엔진·화면이 멈추지 않게)."""
    from backtest.market_replay import run_replay

    async def go():
        r = await run_replay(lambda: make_settings(market, ov), ds, days, progress=lambda *_: None)
        return {x["day"]: x["net_pct"] for x in r["per_day"]}
    return asyncio.run(go())
