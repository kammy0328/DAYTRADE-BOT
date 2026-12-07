"""OS 시계 동기화 점검 (SNTP). 실패 시 None — 엔진은 토스 응답 Date 헤더로 보조 점검한다."""
from __future__ import annotations

import asyncio
import socket
import struct
import time

NTP_DELTA = 2208988800


async def ntp_offset(host: str = "time.google.com", timeout: float = 2.0) -> float | None:
    """로컬 시계 - NTP 시각 (초). +면 로컬이 빠름."""
    loop = asyncio.get_running_loop()

    def _query() -> float | None:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(timeout)
                pkt = b"\x1b" + 47 * b"\0"
                t0 = time.time()
                s.sendto(pkt, (host, 123))
                data, _ = s.recvfrom(48)
                t3 = time.time()
            if len(data) < 48:
                return None
            secs, frac = struct.unpack("!II", data[40:48])
            server = secs - NTP_DELTA + frac / 2 ** 32
            return ((t0 + t3) / 2) - server
        except OSError:
            return None

    return await loop.run_in_executor(None, _query)
