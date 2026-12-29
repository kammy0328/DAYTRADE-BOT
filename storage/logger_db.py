"""SQLite 로그/상태 저장소.

- 모든 주문 요청/응답, 체결, 청산 사유, 신호, 스캐너 편입/탈락, 에러를 기록
- 재시작 복구용 상태(kv: 킬스위치, 진입 횟수, 베이스라인 보유수량, 포지션 스냅샷) 저장
- 일일 요약 리포트 계산
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from core.bar_label import iso_to_raw, iso_to_start
from core.models import ExitReason, Order, Trade

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, day TEXT, mode TEXT, level TEXT, category TEXT, message TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS orders(
  client_id TEXT PRIMARY KEY, broker_id TEXT, day TEXT, mode TEXT, symbol TEXT, side TEXT, qty INTEGER,
  order_type TEXT, price REAL, purpose TEXT, exit_reason TEXT, state TEXT, filled_qty INTEGER,
  avg_fill_price REAL, commission REAL, tax REAL, reprice_count INTEGER, created_at TEXT, updated_at TEXT, broker_ids TEXT);
CREATE TABLE IF NOT EXISTS order_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, day TEXT, client_id TEXT, broker_id TEXT, action TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, mode TEXT, symbol TEXT, name TEXT, entry_time TEXT, exit_time TEXT,
  qty INTEGER, entry_price REAL, exit_price REAL, gross REAL, costs REAL, net REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS signals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, day TEXT, mode TEXT, symbol TEXT, kind TEXT, price REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS scanner(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, day TEXT, symbol TEXT, action TEXT, score REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS candles_cache(
  symbol TEXT, interval TEXT, ts TEXT, o REAL, h REAL, l REAL, c REAL, v REAL, PRIMARY KEY(symbol, interval, ts));
CREATE INDEX IF NOT EXISTS idx_trades_day ON trades(day, mode);
CREATE INDEX IF NOT EXISTS idx_events_day ON events(day);
"""


class LoggerDB:
    def __init__(self, path: str | Path, mode: str = "paper"):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.mode = mode
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, args)

    def _query(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            cur = self._conn.execute(sql, args)
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    # ---------- 로그 ----------
    def log_event(self, ts: datetime, level: str, category: str, message: str, data: Any = None) -> None:
        self._exec("INSERT INTO events(ts,day,mode,level,category,message,data) VALUES(?,?,?,?,?,?,?)",
                   (ts.isoformat(), ts.date().isoformat(), self.mode, level, category, message,
                    json.dumps(data, ensure_ascii=False, default=str) if data is not None else None))

    def upsert_order(self, o: Order, now: datetime) -> None:
        self._exec(
            """INSERT INTO orders(client_id,broker_id,day,mode,symbol,side,qty,order_type,price,purpose,exit_reason,state,
               filled_qty,avg_fill_price,commission,tax,reprice_count,created_at,updated_at,broker_ids)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(client_id) DO UPDATE SET broker_id=excluded.broker_id, order_type=excluded.order_type,
               price=excluded.price, state=excluded.state, filled_qty=excluded.filled_qty,
               avg_fill_price=excluded.avg_fill_price, commission=excluded.commission, tax=excluded.tax,
               reprice_count=excluded.reprice_count, updated_at=excluded.updated_at, broker_ids=excluded.broker_ids""",
            (o.client_id, o.broker_id, o.created_at.date().isoformat(), self.mode, o.symbol, o.side.value, o.qty,
             o.order_type.value, o.price, o.purpose.value, o.exit_reason.value if o.exit_reason else None,
             o.state.value, o.filled_qty, o.avg_fill_price, o.commission, o.tax, o.reprice_count,
             o.created_at.isoformat(), now.isoformat(), json.dumps(o.broker_ids_history)))

    def log_order_action(self, now: datetime, client_id: str, broker_id: str | None, action: str, detail: Any) -> None:
        self._exec("INSERT INTO order_events(ts,day,client_id,broker_id,action,detail) VALUES(?,?,?,?,?,?)",
                   (now.isoformat(), now.date().isoformat(), client_id, broker_id, action,
                    json.dumps(detail, ensure_ascii=False, default=str)))

    def insert_trade(self, t: Trade) -> None:
        self._exec("""INSERT INTO trades(day,mode,symbol,name,entry_time,exit_time,qty,entry_price,exit_price,gross,costs,net,reason)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (t.exit_time.date().isoformat(), self.mode, t.symbol, t.name, t.entry_time.isoformat(),
                    t.exit_time.isoformat(), t.qty, t.entry_price, t.exit_price, t.gross_pnl, t.costs, t.net_pnl,
                    t.reason.value))

    def log_signal(self, now: datetime, symbol: str, kind: str, price: float, detail: Any = None) -> None:
        self._exec("INSERT INTO signals(ts,day,mode,symbol,kind,price,detail) VALUES(?,?,?,?,?,?,?)",
                   (now.isoformat(), now.date().isoformat(), self.mode, symbol, kind, price,
                    json.dumps(detail, ensure_ascii=False, default=str)))

    def log_scanner(self, now: datetime, symbol: str, action: str, score: float, detail: Any = None) -> None:
        self._exec("INSERT INTO scanner(ts,day,symbol,action,score,detail) VALUES(?,?,?,?,?,?)",
                   (now.isoformat(), now.date().isoformat(), symbol, action, score,
                    json.dumps(detail, ensure_ascii=False, default=str)))

    # ---------- 상태 ----------
    def kv_set(self, key: str, value: Any, shared: bool = False) -> None:
        """shared=True 면 모드(페이퍼/실거래)와 상관없이 같은 값 (예: 사용자 킬스위치)."""
        self._exec("INSERT INTO kv(key,value,updated_at) VALUES(?,?,datetime('now')) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                   (key if shared else f"{self.mode}:{key}", json.dumps(value, ensure_ascii=False, default=str)))

    def kv_get(self, key: str, default: Any = None, shared: bool = False) -> Any:
        rows = self._query("SELECT value FROM kv WHERE key=?", (key if shared else f"{self.mode}:{key}",))
        if not rows:
            return default
        try:
            return json.loads(rows[0]["value"])
        except (TypeError, ValueError):
            return default

    def trades_for_day(self, day: str) -> list[dict]:
        return self._query("SELECT * FROM trades WHERE day=? AND mode=? ORDER BY exit_time", (day, self.mode))

    def reset_mode(self, keep_kv: tuple[str, ...] = ()) -> dict:
        """이 DB 의 현재 모드(페이퍼) 매매 기록을 모두 지운다. 실거래(live) 기록은 건드리지 않는다."""
        assert self.mode != "live", "실거래 기록은 지우지 않습니다"
        m = self.mode
        n_tr = self._query("SELECT COUNT(*) AS n FROM trades WHERE mode=?", (m,))[0]["n"]
        with self._lock:
            self._conn.execute("DELETE FROM order_events WHERE client_id IN (SELECT client_id FROM orders WHERE mode=?)", (m,))
            for t in ("trades", "orders", "signals"):
                self._conn.execute(f"DELETE FROM {t} WHERE mode=?", (m,))
            keep = [f"{m}:{k}" for k in keep_kv]
            q = "DELETE FROM kv WHERE key LIKE ?" + "".join(" AND key<>?" for _ in keep)
            self._conn.execute(q, (f"{m}:%", *keep))
            self._conn.commit()
        return {"trades": n_tr}

    def realized_for_day(self, day: str) -> float:
        rows = self._query("SELECT COALESCE(SUM(net),0) AS s FROM trades WHERE day=? AND mode=?", (day, self.mode))
        return float(rows[0]["s"]) if rows else 0.0

    def bot_net_qty(self, symbol: str, since_day: str) -> int:
        """봇 단타 주문(진입 매수 − 청산 매도)으로 늘어난 수량 (since_day 부터). 이걸 넘는 보유는 사용자가 산 것."""
        rows = self._query("""SELECT side, COALESCE(SUM(filled_qty), 0) AS q FROM orders WHERE mode=? AND symbol=? AND day>=?
                              AND purpose IN ('ENTRY','EXIT') GROUP BY side""", (self.mode, symbol, since_day))
        q = {r["side"]: int(r["q"] or 0) for r in rows}
        return max(0, q.get("BUY", 0) - q.get("SELL", 0))

    def entries_for_day(self, day: str) -> dict[str, int]:
        rows = self._query("""SELECT symbol, COUNT(*) AS n FROM orders WHERE day=? AND mode=? AND purpose='ENTRY'
                              AND filled_qty>0 GROUP BY symbol""", (day, self.mode))
        return {r["symbol"]: int(r["n"]) for r in rows}

    def recent_events(self, day: str, limit: int = 200) -> list[dict]:
        return self._query("SELECT ts,level,category,message FROM events WHERE day=? AND mode=? ORDER BY id DESC LIMIT ?",
                           (day, self.mode, limit))

    def recent_logs(self, limit: int = 150) -> list[dict]:
        """날짜와 상관없이 최근 활동 기록 (재시작해도 화면 로그가 비지 않게)."""
        rows = self._query("SELECT ts,level,category,message FROM events WHERE mode=? ORDER BY id DESC LIMIT ?",
                           (self.mode, limit))
        return [{"ts": r["ts"], "level": r["level"], "cat": r["category"], "msg": r["message"]} for r in rows][::-1]

    def split_adopted(self, mode: str = "live") -> tuple[int, int]:
        """봇이 직접 산 적 없는 종목을 판 기록(사용자 주식을 인수해 판 것, 12-11 손오공)을 봇 장부에서 뺀다.
        12-14 사용자: '내가 매매한 건 신경 꺼' → 누적 손익·최근 거래·성적 판단·토스 장부의 봇 몫에서 모두 제외.
        지우지 않고 mode 를 '<모드>_adopted' 로 바꿔 둔다 (되돌릴 수 있게). 몇 줄 옮겼는지 (거래, 주문)."""
        new = f"{mode}_adopted"
        entry = """EXISTS (SELECT 1 FROM orders o WHERE o.mode=? AND o.symbol={t}.symbol AND o.purpose='ENTRY'
                   AND o.filled_qty>0 AND o.day<={t}.day AND o.day>=date({t}.day, '-7 day'))"""
        with self._lock:
            c1 = self._conn.execute(f"UPDATE trades SET mode=? WHERE mode=? AND NOT {entry.format(t='trades')}",
                                    (new, mode, mode)).rowcount
            c2 = self._conn.execute(f"UPDATE orders SET mode=? WHERE mode=? AND purpose='EXIT' AND NOT "
                                    f"{entry.format(t='orders')}", (new, mode, mode)).rowcount
            self._conn.commit()
        return c1, c2

    def daily_summary(self, days: int = 10, strategy_only: bool = False) -> list[dict]:
        """strategy_only: 봇이 직접 산 적 없는 종목(사용자 주식을 인수해 판 것 등)의 거래는 뺀다 (12-11 손오공).
        실전 성적 감속처럼 '전략 성적'을 볼 때만 쓴다. 장부·누적 손익은 그대로 모두 센다."""
        cond = ("""AND EXISTS (SELECT 1 FROM orders o WHERE o.mode=t.mode AND o.symbol=t.symbol AND o.purpose='ENTRY'
                   AND o.filled_qty>0 AND o.day<=t.day AND o.day>=date(t.day, '-7 day'))""" if strategy_only else "")
        rows = self._query(f"""SELECT day, COUNT(*) AS n, SUM(net) AS net, SUM(CASE WHEN net>0 THEN 1 ELSE 0 END) AS wins
                              FROM trades t WHERE mode=? {cond} GROUP BY day ORDER BY day DESC LIMIT ?""", (self.mode, days))
        return [{"day": r["day"], "trades": int(r["n"]), "net": float(r["net"] or 0), "wins": int(r["wins"] or 0)}
                for r in rows]

    def fills_for_symbol(self, day: str, symbol: str) -> list[dict]:
        return self._query("""SELECT side, purpose, exit_reason, filled_qty, avg_fill_price, updated_at, created_at
                              FROM orders WHERE day=? AND mode=? AND symbol=? AND filled_qty>0
                              ORDER BY updated_at""", (day, self.mode, symbol))

    def cumulative(self) -> dict:
        r = self._query("""SELECT COUNT(*) AS n, COALESCE(SUM(net),0) AS net, MIN(day) AS since,
                           COUNT(DISTINCT day) AS days, SUM(CASE WHEN net>0 THEN 1 ELSE 0 END) AS wins
                           FROM trades WHERE mode=?""", (self.mode,))[0]
        return {"trades": int(r["n"] or 0), "net": float(r["net"] or 0), "since": r["since"],
                "days": int(r["days"] or 0), "wins": int(r["wins"] or 0)}

    def recent_trades(self, limit: int = 20) -> list[dict]:
        return self._query("""SELECT day, symbol, name, entry_time, exit_time, qty, entry_price, exit_price, net, reason
                              FROM trades WHERE mode=? ORDER BY exit_time DESC LIMIT ?""", (self.mode, limit))

    # ---------- 캔들 캐시 ----------
    # 1분봉은 토스가 준 시각(봉이 끝난 때) 그대로 저장돼 있고, 앱은 시작 시각을 쓴다 → 여기서 바꾼다 (core/bar_label.py)
    def cache_candles(self, symbol: str, interval: str, rows: list[tuple]) -> None:
        if not rows:
            return
        if interval == "1m":
            rows = [(iso_to_raw(r[0]), *r[1:]) for r in rows]
        with self._lock:
            self._conn.executemany(
                "INSERT OR REPLACE INTO candles_cache(symbol,interval,ts,o,h,l,c,v) VALUES(?,?,?,?,?,?,?,?)",
                [(symbol, interval, *r) for r in rows])

    # 12-26: '얇은 날' 표시 (분봉 캐시 DB 에서만 쓴다 → 표는 처음 쓸 때 만든다).
    # 분봉이 300개가 안 되는 (종목, 날짜)는 시세 묶음을 만들 때마다 다시 받았다: 거래가 뜸한 종목, 일찍 닫은 날(그날은 전 종목)이
    # 영영 300개를 못 넘기 때문. PC 기록: 미국 묶음 한 번에 5분 넘게 같은 날들을 다시 받고 있었다 (03:45:08~03:50:31).
    _TRIED_SQL = ("CREATE TABLE IF NOT EXISTS candles_tried(symbol TEXT NOT NULL, day TEXT NOT NULL, at REAL NOT NULL, "
                  "n INTEGER NOT NULL, PRIMARY KEY(symbol, day))")

    def mark_tried(self, rows: list[tuple]) -> None:
        """rows: (종목, 날짜, 받은 시각, 캐시에 든 봉 수). 그 날 장이 끝난 뒤 다시 받아 봤는데 늘어난 봉이 없었다는 표시."""
        if not rows:
            return
        with self._lock:
            self._conn.execute(self._TRIED_SQL)
            self._conn.executemany("INSERT OR REPLACE INTO candles_tried(symbol,day,at,n) VALUES(?,?,?,?)", rows)

    def tried_since(self, since_ts: float) -> set[tuple[str, str]]:
        """since_ts 뒤에 '다시 받아 봤지만 그대로'였던 (종목, 날짜). 한 달 넘은 표시는 지운다."""
        with self._lock:
            self._conn.execute(self._TRIED_SQL)
            self._conn.execute("DELETE FROM candles_tried WHERE at < ?", (since_ts - 30 * 86400,))
            return {(r[0], r[1]) for r in self._conn.execute("SELECT symbol, day FROM candles_tried WHERE at >= ?",
                                                             (since_ts,)).fetchall()}

    def prune_candles(self, keep_days: int = 130) -> int:
        """오래된 분봉 캐시를 지운다 (자동 판단은 최근 60거래일만 쓴다). 일봉은 작아서 그대로 둔다. 지운 줄 수."""
        from datetime import datetime, timedelta
        cutoff = (datetime.now() - timedelta(days=keep_days)).date().isoformat()
        with self._lock:
            cur = self._conn.execute("DELETE FROM candles_cache WHERE interval='1m' AND ts < ?", (cutoff,))
            return cur.rowcount or 0

    def cached_candles(self, symbol: str, interval: str, start_iso: str, end_iso: str) -> list[dict]:
        q = "SELECT ts,o,h,l,c,v FROM candles_cache WHERE symbol=? AND interval=? AND ts>=? AND ts<? ORDER BY ts"
        if interval != "1m":
            return self._query(q, (symbol, interval, start_iso, end_iso))
        rows = self._query(q, (symbol, interval, iso_to_raw(start_iso), iso_to_raw(end_iso)))
        return [{**dict(r), "ts": iso_to_start(r["ts"])} for r in rows]

    # ---------- 리포트 ----------
    def daily_report(self, day: str, capital: float) -> dict:
        return build_report(self.trades_for_day(day), capital, day)


def build_report(trades: list[dict], capital: float, day: str = "") -> dict:
    nets = [float(t["net"]) for t in trades]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    total = sum(nets)
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = sum(losses) / len(losses) if losses else 0.0
    payoff = (avg_win / abs(avg_loss)) if avg_loss else (float("inf") if wins else 0.0)
    gross_win, gross_loss = sum(wins), abs(sum(losses))
    pf = (gross_win / gross_loss) if gross_loss else (float("inf") if gross_win else 0.0)
    # MDD: 운용자금 + 누적 순손익 곡선 기준
    equity, peak, mdd = capital, capital, 0.0
    for x in nets:
        equity += x
        peak = max(peak, equity)
        mdd = max(mdd, (peak - equity) / peak if peak else 0.0)
    by_reason: dict[str, dict] = {}
    for t in trades:
        r = by_reason.setdefault(t["reason"], {"count": 0, "net": 0.0})
        r["count"] += 1
        r["net"] += float(t["net"])
    return {
        "day": day, "trades": len(nets), "wins": len(wins), "losses": len(losses),
        "win_rate": (len(wins) / len(nets)) if nets else 0.0,
        "net": total, "net_pct": total / capital if capital else 0.0,
        "avg_win": avg_win, "avg_loss": avg_loss,
        "payoff": None if payoff == float("inf") else payoff,
        "profit_factor": None if pf == float("inf") else pf,
        "mdd_pct": mdd, "costs": sum(float(t["costs"]) for t in trades),
        "by_reason": by_reason,
    }


def format_report(r: dict, market: str | None = None) -> str:
    from core.market import fmt_money
    mk = market or r.get("market", "KR")
    reason_ko = {e.value: n for e, n in [
        (ExitReason.STOP_LOSS, "손절"), (ExitReason.TRAILING_STOP, "트레일링"), (ExitReason.TAKE_PROFIT, "익절"),
        (ExitReason.TIME_CUT, "타임컷"), (ExitReason.MARKET_CLOSE, "장마감"), (ExitReason.KILL_SWITCH, "킬스위치"),
        (ExitReason.MANUAL, "수동"), (ExitReason.CATASTROPHE, "비상손절"), (ExitReason.REGIME_EXIT, "시장회복")]}
    payoff = f"{r['payoff']:.2f}" if r["payoff"] is not None else "-"
    lines = [
        f"[리포트 {r['day']}]",
        f"순손익 {fmt_money(mk, r['net'], signed=True)} ({r['net_pct']*100:+.2f}%)",
        f"거래 {r['trades']}회 · 승률 {r['win_rate']*100:.0f}% · 손익비 {payoff}",
        f"최대 낙폭 {r['mdd_pct']*100:.2f}% · 비용 {fmt_money(mk, r['costs'])}",
    ]
    for k, v in r["by_reason"].items():
        lines.append(f"  {reason_ko.get(k, k)} {v['count']}회 {fmt_money(mk, v['net'], signed=True)}")
    return "\n".join(lines)
