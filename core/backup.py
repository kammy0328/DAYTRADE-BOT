"""매매 기록·설정 매일 백업 (12-25 사용자 요청).

가상 매매 성적이 실거래로 넘어갈지 정하는 기준인데, 기록 DB 가 깨지거나 '가상 기록 초기화'를 잘못 누르면 되돌릴 방법이 없었다.
하루 한 번 data/backup/DaytradeBot-backup-날짜.zip 을 만들고 최근 20개만 남긴다 (2주 넘는 분량).
같은 날 다시 만들면(직접 누름·업데이트 직전) 앞의 것을 덮어쓰지 않고 시각을 붙인 새 파일로 둔다: 기록이 깨진 뒤에 만든 백업이
멀쩡한 백업을 지우지 않게.

담는 것 (작게: 하루 1MB 안팎)
- 기록 DB(daytrade*.sqlite3)에서 거래·주문·주문 이력·상태(kv) 표만. 분봉 캐시 표와 화면용 로그 표는 뺀다 (다시 쌓이거나 일지에 있음)
- data 바로 아래 상태·성적 파일(*.json): 자동 판단 성적표, 탐색 결과, 코인·동전주·밤사이 보유 상태, 알림 설정 등

담지 않는 것
- 키 파일(keys.bin, vault*)과 .env: 백업으로 사본을 늘리지 않는다
- 분봉 캐시(*_cache.sqlite3), 다시 받을 수 있는 큰 시세 파일, 로그, 매매 일지 원본(journal), 설치 파일

되돌리기: 프로그램을 끄고 zip 안의 db/ 파일은 data 폴더의 같은 이름 DB 대신, state/ 파일은 data 폴더에 덮어쓴다
(db/ 의 파일에는 핵심 표만 있다. 빠진 표는 프로그램이 켜질 때 빈 표로 다시 만든다).
"""
from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("backup")

KST = timezone(timedelta(hours=9))
KEEP = 20                                        # 남겨 둘 백업 수 (하루 하나 + 업데이트 직전·직접 누른 것)
TABLES = ("trades", "orders", "order_events", "kv")
SKIP_PREFIX = ("vault", "keys", "coin_hist_", "coin_ratio_cache", "toss_orders")
MAX_STATE = 8 * 1024 * 1024                      # 이보다 큰 상태 파일은 건너뜀
AFTER_HOUR = 16                                  # 국내 장이 끝난 뒤에 만든다 (그 전에는 어제 백업이 30시간 넘게 없을 때만)
PREFIX = "DaytradeBot-backup-"
SCAN_CACHE_DAYS = 45                             # 기록 DB 안의 스캐너 분봉 캐시 보관 (지난 거래 다시 보기용)


def backup_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "backup"


def trade_dbs(data_dir: Path) -> list[Path]:
    """기록 DB 들 (분봉 캐시 DB 제외)."""
    return sorted(p for p in Path(data_dir).glob("daytrade*.sqlite3") if not p.name.endswith("_cache.sqlite3"))


def state_files(data_dir: Path) -> list[Path]:
    out = []
    for p in sorted(Path(data_dir).glob("*.json")):
        try:
            if p.name.startswith(SKIP_PREFIX) or p.stat().st_size > MAX_STATE:
                continue
        except OSError:
            continue
        out.append(p)
    return out


def copy_core_tables(src: Path, dst: Path) -> dict[str, int]:
    """기록 DB 에서 핵심 표만 새 파일로 옮긴다. 읽는 쪽은 한 번의 읽기 거래 안에서 읽어, 쓰는 중이어도 한 시점의 모습이 된다."""
    rows: dict[str, int] = {}
    s = sqlite3.connect(str(src), timeout=15)
    d = sqlite3.connect(str(dst))
    try:
        s.execute("BEGIN")
        for t in TABLES:
            got = s.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()
            if not got or not got[0]:
                continue
            d.execute(got[0])
            cur = s.execute(f'SELECT * FROM "{t}"')
            marks = ",".join("?" * len(cur.description))
            n = 0
            while True:
                chunk = cur.fetchmany(2000)
                if not chunk:
                    break
                d.executemany(f'INSERT INTO "{t}" VALUES ({marks})', chunk)
                n += len(chunk)
            rows[t] = n
            for (sql,) in s.execute("SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (t,)):
                d.execute(sql)
        d.commit()
        s.execute("ROLLBACK")
    finally:
        s.close()
        d.close()
    return rows


def list_backups(data_dir: Path) -> list[Path]:
    """만든 순서대로 (오래된 것부터)."""
    b = backup_dir(data_dir)
    if not b.is_dir():
        return []

    def key(p: Path):
        try:
            return (p.stat().st_mtime, p.name)
        except OSError:
            return (0.0, p.name)
    return sorted(b.glob(f"{PREFIX}*.zip"), key=key)


def status(data_dir: Path) -> dict:
    """설정 화면용: 마지막 백업."""
    files = list_backups(data_dir)
    if not files:
        return {"n": 0, "last": None, "keep": KEEP, "dir": str(backup_dir(data_dir))}
    p = files[-1]
    try:
        st = p.stat()
        last = {"name": p.name, "day": p.stem[len(PREFIX):][:10], "size": st.st_size,
                "at": datetime.fromtimestamp(st.st_mtime, KST).strftime("%m-%d %H:%M")}
    except OSError:
        last = None
    return {"n": len(files), "last": last, "keep": KEEP, "dir": str(backup_dir(data_dir))}


def due(data_dir: Path, now: datetime | None = None) -> bool:
    """오늘 백업을 만들 때인가: 오늘 것이 없고, 16시가 지났거나 마지막 백업이 30시간 넘게 지났을 때."""
    now = now or datetime.now(KST)
    files = list_backups(data_dir)
    day = now.astimezone(KST).date().isoformat()
    if any(p.stem.startswith(f"{PREFIX}{day}") for p in files):
        return False
    if now.astimezone(KST).hour >= AFTER_HOUR or not files:
        return True
    try:
        return time.time() - files[-1].stat().st_mtime > 30 * 3600
    except OSError:
        return True


def prune(data_dir: Path, keep: int = KEEP) -> int:
    files = list_backups(data_dir)
    n = 0
    for p in files[:-keep] if keep > 0 else files:
        try:
            p.unlink()
            n += 1
        except OSError:
            pass
    return n


def run(data_dir: Path, version: str = "", now: datetime | None = None) -> dict:
    """백업 하나를 만든다 (작업 스레드에서 부른다). 그날 것이 이미 있으면 시각을 붙인 새 파일로 만든다 (덮어쓰지 않음)."""
    data_dir = Path(data_dir)
    now = (now or datetime.now(KST)).astimezone(KST)
    b = backup_dir(data_dir)
    b.mkdir(parents=True, exist_ok=True)
    for junk in [*b.glob("*.part"), *b.glob(".tmp-*")]:          # 만들다 꺼져서 남은 것 (1시간 넘은 것만)
        try:
            if time.time() - junk.stat().st_mtime > 3600:
                shutil.rmtree(junk, ignore_errors=True) if junk.is_dir() else junk.unlink()
        except OSError:
            pass
    tmp = b / f".tmp-{now.strftime('%H%M%S')}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    out = b / f"{PREFIX}{now.date().isoformat()}.zip"
    if out.exists():
        out = b / f"{PREFIX}{now.date().isoformat()}-{now.strftime('%H%M%S')}.zip"
    part = out.with_suffix(".zip.part")
    info: dict = {"at": now.isoformat(timespec="seconds"), "version": version, "db": {}, "state": [], "skipped": []}
    try:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for src in trade_dbs(data_dir):
                small = tmp / src.name
                try:
                    info["db"][src.name] = copy_core_tables(src, small)
                    z.write(small, f"db/{src.name}")
                except (sqlite3.Error, OSError) as e:
                    info["skipped"].append(f"{src.name}: {type(e).__name__}")
                finally:
                    small.unlink(missing_ok=True)
            for p in state_files(data_dir):
                try:
                    z.write(p, f"state/{p.name}")
                    info["state"].append(p.name)
                except OSError as e:
                    info["skipped"].append(f"{p.name}: {type(e).__name__}")
            z.writestr("manifest.json", json.dumps(info, ensure_ascii=False, indent=1))
        part.replace(out)
    finally:
        part.unlink(missing_ok=True)
        shutil.rmtree(tmp, ignore_errors=True)
    info.update(name=out.name, size=out.stat().st_size, pruned=prune(data_dir))
    return info


def prune_scan_cache(db_path: Path, keep_days: int = SCAN_CACHE_DAYS, now: datetime | None = None) -> int:
    """기록 DB 안에 스캐너가 쌓는 1분봉 캐시(거래량 비교·지난 거래 다시 보기용)를 정리한다. 지운 줄 수.
    12-25: 이 표는 정리하는 곳이 없어 기록 DB 의 97%(75MB 중 73MB, 18일 치)를 차지하고 하루 약 4MB 씩 늘고 있었다."""
    cutoff = ((now or datetime.now()) - timedelta(days=keep_days)).date().isoformat()
    con = sqlite3.connect(str(db_path), timeout=15)
    try:
        has = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='candles_cache'").fetchone()
        if not has:
            return 0
        # 지울 줄을 먼저 읽기만 해서 찾고(쓰는 쪽을 막지 않음), 500줄씩 끊어 지운다: 표 전체를 훑는 동안 쓰기 잠금을 쥐고 있으면
        # 매매 엔진의 기록 쓰기가 그만큼 기다린다
        ids = [r[0] for r in con.execute("SELECT rowid FROM candles_cache WHERE interval='1m' AND ts < ?", (cutoff,))]
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            con.execute(f"DELETE FROM candles_cache WHERE rowid IN ({','.join('?' * len(part))})", part)
            con.commit()
        return len(ids)
    finally:
        con.close()


def upkeep(data_dir: Path) -> int:
    """하루 한 번: 기록 DB 들의 오래된 스캐너 분봉 캐시 정리. 지운 줄 수."""
    n = 0
    for p in trade_dbs(data_dir):
        try:
            n += prune_scan_cache(p)
        except (sqlite3.Error, OSError) as e:
            log.debug("스캐너 분봉 캐시 정리 실패 %s: %r", p.name, e)
    return n
