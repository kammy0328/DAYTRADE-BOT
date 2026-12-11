"""API 키 보관 (data/keys.bin) — 시작 암호 없이.

- Windows: DPAPI(CryptProtectData)로 암호화한다. 이 PC 의 이 Windows 사용자로 로그인했을 때만 풀린다.
  파일만 다른 PC 로 가져가거나 다른 Windows 계정으로는 풀 수 없다. 평문 키는 디스크에 남지 않는다.
- Windows 가 아니면(개발·테스트) 'raw' 방식: 파일 권한만 소유자로 제한한다. 실제 앱은 Windows 에서만 돈다.
- 예전 시작 암호 금고(vault.bin)는 한 번 암호를 넣으면 여기로 옮기고 지운다 (ui.server.Gate).
"""
from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path

KEYS = ("client_id", "client_secret", "account_seq", "telegram_bot_token", "telegram_chat_id", "allowed_ip",
        "anthropic_api_key", "dart_api_key", "naver_client_id", "naver_client_secret",
        "upbit_access_key", "upbit_secret_key")
_ENTROPY = b"daytrade-bot-keys-v1"


class KeyStoreError(Exception):
    pass


# ---------------------------------------------------------------------- Windows DPAPI
def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def mk(b: bytes):
        buf = ctypes.create_string_buffer(b, len(b))
        return BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    src, _k1 = mk(data)
    ent, _k2 = mk(_ENTROPY)
    out = BLOB()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(BLOB), ctypes.c_void_p, ctypes.POINTER(BLOB), ctypes.c_void_p, ctypes.c_void_p,
                   wintypes.DWORD, ctypes.POINTER(BLOB)]
    fn.restype = wintypes.BOOL
    ok = fn(ctypes.byref(src), None, ctypes.byref(ent), None, None, 0x01, ctypes.byref(out))   # 0x01 = 창 띄우지 않음
    if not ok:
        raise KeyStoreError(f"Windows 암호화 {'실패' if protect else '해제 실패'} (오류 {ctypes.GetLastError()})")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def _scheme() -> str:
    return "dpapi" if sys.platform == "win32" else "raw"


def _wrap(b: bytes, scheme: str) -> bytes:
    return _dpapi(b, True) if scheme == "dpapi" else b


def _unwrap(b: bytes, scheme: str) -> bytes:
    return _dpapi(b, False) if scheme == "dpapi" else b


class KeyStore:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "keys.bin"

    def exists(self) -> bool:
        return self.path.exists()

    @staticmethod
    def available() -> bool:
        """이 PC 에서 암호화·해제가 실제로 되는지 (Windows DPAPI 왕복 확인)."""
        try:
            return _unwrap(_wrap(b"ok", _scheme()), _scheme()) == b"ok"
        except Exception:  # noqa: BLE001
            return False

    def load(self) -> dict:
        try:
            meta = json.loads(self.path.read_text(encoding="utf-8"))
            body = _unwrap(base64.b64decode(meta["blob"]), meta.get("scheme", "dpapi"))
            data = json.loads(body.decode("utf-8"))
        except KeyStoreError:
            raise
        except Exception as e:  # noqa: BLE001
            raise KeyStoreError(f"키 파일을 읽을 수 없습니다: {type(e).__name__}") from None
        return {k: str(v) for k, v in data.items() if k in KEYS and v}

    def save(self, updates: dict, replace: bool = False, clear: tuple = ()) -> dict:
        """키를 합쳐 저장 (빈 값은 무시, clear 에 적은 키만 지움). 쓰기 전에 왕복을 확인하고, 임시 파일로 써서 바꾼다."""
        data = {} if replace or not self.exists() else self.load()
        data.update({k: str(v).strip() for k, v in (updates or {}).items() if k in KEYS and str(v or "").strip()})
        for k in clear:
            data.pop(k, None)
        sch = _scheme()
        body = json.dumps(data).encode("utf-8")
        blob = _wrap(body, sch)
        if _unwrap(blob, sch) != body:
            raise KeyStoreError("암호화 확인 실패")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"v": 1, "scheme": sch, "blob": base64.b64encode(blob).decode()}), encoding="utf-8")
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        return data


def retire_vault(data_dir: Path) -> None:
    """예전 시작 암호 금고 파일을 지운다 (키를 keys.bin 으로 옮긴 뒤에만 부른다)."""
    for n in ("vault.bin", "vault_hint.json", "vault_guard.json"):
        try:
            (Path(data_dir) / n).unlink()
        except OSError:
            pass
