"""시작 암호 없이 키 보관 (Windows DPAPI, 테스트 환경은 raw), 예전 금고에서 한 번 옮기기, AI 키도 보관."""
import json
import sys

import pytest


def test_keystore_roundtrip_and_merge(tmp_path):
    from core.keystore import KeyStore
    ks = KeyStore(tmp_path)
    assert ks.available() and not ks.exists()
    ks.save({"client_id": "cid-123456", "client_secret": "sec-abcdef"})
    ks.save({"anthropic_api_key": "sk-ant-xyz12345", "bogus": "x", "telegram_bot_token": ""})
    d = ks.load()
    assert d == {"client_id": "cid-123456", "client_secret": "sec-abcdef", "anthropic_api_key": "sk-ant-xyz12345"}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_keystore_dpapi_no_plaintext(tmp_path):
    from core.keystore import KeyStore
    ks = KeyStore(tmp_path)
    ks.save({"client_secret": "very-secret-value-123"})
    raw = (tmp_path / "keys.bin").read_text(encoding="utf-8")
    assert json.loads(raw)["scheme"] == "dpapi" and "very-secret" not in raw
    assert ks.load()["client_secret"] == "very-secret-value-123"


async def test_gate_opens_without_password_when_keys_saved(tmp_path):
    from core.keystore import KeyStore
    from core.vault import Vault
    from ui.server import Gate
    KeyStore(tmp_path).save({"client_id": "cid-123456", "client_secret": "sec-abcdef"})
    g = Gate(Vault(tmp_path), tmp_path / ".env", "live", KeyStore(tmp_path))
    assert g.unlocked and (await g.wait())["client_id"] == "cid-123456" and not g.needs_password


async def test_gate_setup_without_password(tmp_path):
    from core.keystore import KeyStore
    from core.vault import Vault
    from ui.server import Gate
    g = Gate(Vault(tmp_path), tmp_path / ".env", "live", KeyStore(tmp_path))
    st = g.status()
    assert st["state"] == "setup" and st["pw"] is False
    r = await g.setup("", {"client_id": "cid-123456", "client_secret": "sec-abcdef"})
    assert r["ok"] and g.unlocked and KeyStore(tmp_path).load()["client_secret"] == "sec-abcdef"
    assert not (tmp_path / "vault.bin").exists()


async def test_gate_migrates_old_vault_once(tmp_path):
    from core.keystore import KeyStore
    from core.vault import Vault
    from ui.server import Gate
    Vault(tmp_path).create("4821", {"client_id": "cid-123456", "client_secret": "sec-abcdef", "telegram_bot_token": "1:abc"})
    g = Gate(Vault(tmp_path), tmp_path / ".env", "live", KeyStore(tmp_path))
    st = g.status()
    assert st["state"] == "locked" and st["migrate"]
    assert not (await g.unlock("0000"))["ok"]
    assert (await g.unlock("4821"))["ok"]
    assert not (tmp_path / "vault.bin").exists() and not (tmp_path / "vault_hint.json").exists()
    g2 = Gate(Vault(tmp_path), tmp_path / ".env", "live", KeyStore(tmp_path))      # 다음 실행: 암호 없이 바로
    assert g2.unlocked and (await g2.wait())["telegram_bot_token"] == "1:abc"


async def test_ai_keys_are_saved(tmp_path):
    from core.keystore import KeyStore
    from core.vault import Vault
    from ui.server import Gate
    KeyStore(tmp_path).save({"client_id": "cid-123456", "client_secret": "sec-abcdef"})
    g = Gate(Vault(tmp_path), tmp_path / ".env", "live", KeyStore(tmp_path))
    assert (await g.save_keys({"anthropic_api_key": "sk-ant-abc12345"}))["ok"]
    assert KeyStore(tmp_path).load()["anthropic_api_key"] == "sk-ant-abc12345"   # 다시 켜도 남음 (예전엔 사라졌음)


async def test_gate_falls_back_to_password_when_store_unavailable(tmp_path, monkeypatch):
    from core.keystore import KeyStore
    from core.vault import Vault
    from ui.server import Gate
    monkeypatch.setattr(KeyStore, "available", staticmethod(lambda: False))
    g = Gate(Vault(tmp_path), tmp_path / ".env", "live", KeyStore(tmp_path))
    assert g.status()["pw"] is True and g.store is None
