"""API 키 암호화 보관함 (data/vault.bin).

- 프로그램 시작 시 입력한 암호로 키를 유도(scrypt)해 AES-256-GCM 으로 암호화한다.
- 디스크에는 암호문만 남고, 평문 키·암호는 저장하지 않는다. 암호를 잊으면 키를 다시 입력해야 한다.
- 틀린 암호가 연속 5회면 5분, 이후 실패마다 잠금 시간이 2배로 늘어난다 (data/vault_guard.json).
  다만 vault.bin 파일 자체를 빼간 사람은 이 제한 없이 암호를 대입해볼 수 있으므로, 암호는 길수록 안전하다.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

FIELDS = ("client_id", "client_secret", "account_seq", "telegram_bot_token", "telegram_chat_id", "allowed_ip")
_N, _R, _P = 2 ** 17, 8, 1          # 시도 1회에 약 0.5~1초 → 대입 공격 속도를 늦춘다
_AAD = b"daytrade-bot-vault-v1"


class VaultError(Exception):
    pass


class VaultLocked(VaultError):
    def __init__(self, seconds: float):
        super().__init__(f"{int(seconds)}초 후 다시 시도하세요")
        self.seconds = seconds


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _unb64(s: str) -> bytes:
    return base64.b64decode(s.encode())


def _derive(password: str, salt: bytes, n: int = _N, r: int = _R, p: int = _P) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=2 ** 28, dklen=32)


class Vault:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "vault.bin"
        self.guard_path = Path(data_dir) / "vault_guard.json"

    def exists(self) -> bool:
        return self.path.exists()

    # ------------------------------------------------------------------ 생성/열기
    def create(self, password: str, secrets: dict) -> None:
        if len(password) < 4:
            raise VaultError("암호는 4자 이상이어야 합니다")
        salt, nonce = os.urandom(16), os.urandom(12)
        key = _derive(password, salt)
        body = json.dumps({k: str(secrets.get(k, "") or "") for k in FIELDS}).encode()
        ct = AESGCM(key).encrypt(nonce, body, _AAD)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"v": 1, "kdf": "scrypt", "n": _N, "r": _R, "p": _P, "salt": _b64(salt),
                                   "nonce": _b64(nonce), "ct": _b64(ct)}), encoding="utf-8")
        os.replace(tmp, self.path)
        _restrict(self.path)
        self._reset_guard()
        self._save_len(password)

    def unlock(self, password: str) -> dict:
        wait = self.locked_for()
        if wait > 0:
            raise VaultLocked(wait)
        try:
            meta = json.loads(self.path.read_text(encoding="utf-8"))
            key = _derive(password, _unb64(meta["salt"]), meta["n"], meta["r"], meta["p"])
            body = AESGCM(key).decrypt(_unb64(meta["nonce"]), _unb64(meta["ct"]), _AAD)
        except InvalidTag:
            self._fail()
            raise VaultError("암호가 맞지 않습니다")
        except (OSError, ValueError, KeyError) as e:
            raise VaultError(f"보관함 파일을 읽을 수 없습니다: {e}")
        self._reset_guard()
        self._save_len(password)
        return json.loads(body)

    def change(self, old: str, new: str, updates: dict | None = None) -> None:
        data = self.unlock(old)
        data.update({k: v for k, v in (updates or {}).items() if k in FIELDS and v is not None})
        self.create(new, data)

    # ------------------------------------------------------------------ 자동 입력 편의
    # 암호 '길이'만 저장해서, 그 길이만큼 입력하면 엔터 없이 바로 확인한다 (암호 자체는 저장하지 않음)
    @property
    def _len_path(self) -> Path:
        return self.path.with_name("vault_hint.json")

    def _save_len(self, password: str) -> None:
        try:
            self._len_path.write_text(json.dumps({"len": len(password)}), encoding="utf-8")
        except OSError:
            pass

    def pw_len(self) -> int:
        try:
            return int(json.loads(self._len_path.read_text(encoding="utf-8")).get("len", 0))
        except (OSError, ValueError):
            return 0

    # ------------------------------------------------------------------ 실패 제한
    def _guard(self) -> dict:
        try:
            return json.loads(self.guard_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"fails": 0, "until": 0}

    def _fail(self) -> None:
        g = self._guard()
        g["fails"] = int(g.get("fails", 0)) + 1
        if g["fails"] >= 5:
            g["until"] = time.time() + 300 * (2 ** (g["fails"] - 5))
        self.guard_path.parent.mkdir(parents=True, exist_ok=True)
        self.guard_path.write_text(json.dumps(g), encoding="utf-8")

    def _reset_guard(self) -> None:
        try:
            self.guard_path.unlink()
        except OSError:
            pass

    def locked_for(self) -> float:
        return max(0.0, float(self._guard().get("until", 0)) - time.time())

    def failures(self) -> int:
        return int(self._guard().get("fails", 0))


def _restrict(path: Path) -> None:
    """가능한 범위에서 파일 접근 권한을 소유자로 제한 (Windows 는 사용자 프로필 폴더 권한을 따른다)."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


SECRET_ENV = {"TOSS_CLIENT_ID": "client_id", "TOSS_CLIENT_SECRET": "client_secret", "TOSS_ACCOUNT_SEQ": "account_seq",
              "TELEGRAM_BOT_TOKEN": "telegram_bot_token", "TELEGRAM_CHAT_ID": "telegram_chat_id"}


def env_secrets(env_path: Path) -> dict:
    """.env 에 평문으로 남아 있는 키 (보관함으로 옮길 대상)."""
    out = {}
    if not env_path.exists():
        return out
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if k in SECRET_ENV and v:
                out[SECRET_ENV[k]] = v
    return out


def scrub_env(env_path: Path) -> int:
    """.env 의 키 값을 지운다 (줄은 남기고 값만 비움). 지운 개수 반환."""
    if not env_path.exists():
        return 0
    lines, n = [], 0
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k = line.split("=", 1)[0].strip()
            if k in SECRET_ENV and line.split("=", 1)[1].strip():
                line = f"{k}="
                n += 1
        lines.append(line)
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for k in SECRET_ENV:
        os.environ.pop(k, None)
    return n
