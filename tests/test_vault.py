import pytest
from aiohttp.test_utils import TestClient, TestServer

from core.vault import Vault, VaultError, VaultLocked, env_secrets, scrub_env
from ui.server import Gate, UIServer


def test_vault_roundtrip_and_no_plaintext(tmp_path):
    v = Vault(tmp_path)
    v.create("pw-Test-7", {"client_id": "tsck_test_abc", "client_secret": "tssk_test_SECRET123", "allowed_ip": "1.2.3.4"})
    raw = v.path.read_text()
    assert "SECRET123" not in raw and "tsck_test" not in raw and "pw-Test-7" not in raw
    d = v.unlock("pw-Test-7")
    assert d["client_secret"] == "tssk_test_SECRET123" and d["allowed_ip"] == "1.2.3.4"
    with pytest.raises(VaultError):
        v.unlock("0000")


def test_vault_lockout_after_five_failures(tmp_path):
    v = Vault(tmp_path)
    v.create("pw-Test-7", {})
    for _ in range(5):
        with pytest.raises(VaultError):
            v.unlock("9999")
    with pytest.raises(VaultLocked):
        v.unlock("pw-Test-7")               # 맞는 암호도 잠금 시간 동안은 거부
    assert v.locked_for() > 250


def test_env_import_and_scrub(tmp_path):
    env = tmp_path / ".env"
    env.write_text("BOT_MODE=paper\nTOSS_CLIENT_ID=tsck_x\nTOSS_CLIENT_SECRET=tssk_y\nRISK_CAPITAL=1000\n")
    assert env_secrets(env) == {"client_id": "tsck_x", "client_secret": "tssk_y"}
    assert scrub_env(env) == 2
    txt = env.read_text()
    assert "tssk_y" not in txt and "TOSS_CLIENT_SECRET=\n" in txt and "RISK_CAPITAL=1000" in txt


async def test_api_is_locked_until_password(tmp_path):
    gate = Gate(Vault(tmp_path), tmp_path / ".env", "paper")
    ui = UIServer(None, gate=gate)
    async with TestClient(TestServer(ui.app)) as c:
        t = ui.token
        r = await c.get(f"/api/snapshot?t={t}")
        assert r.status == 423
        r = await c.get(f"/api/window?t={t}")          # 창 조절은 잠금 화면에서도 가능
        assert r.status == 200 and (await r.json())["windowed"] is False
        assert (await c.get("/api/window")).status == 403
        st = await (await c.get(f"/api/auth/status?t={t}")).json()
        assert st["state"] == "setup"
        r = await (await c.post(f"/api/auth/setup?t={t}", json={"password": "pw-Test-7", "password2": "pw-Test-7",
                                                                  "fields": {"client_id": "a", "client_secret": "b"}})).json()
        assert r["ok"] and gate.unlocked
        assert (await c.get(f"/api/markets?t={t}")).status == 200
        r = await c.get("/api/auth/status")          # 토큰 없으면 거부
        assert r.status == 403
    # 재시작 시: 잠김 → 틀린 암호 거부 → 맞는 암호 통과
    gate2 = Gate(Vault(tmp_path), tmp_path / ".env", "paper")
    assert gate2.status()["state"] == "locked"
    assert not (await gate2.unlock("1111"))["ok"]
    assert (await gate2.unlock("pw-Test-7"))["ok"] and (await gate2.wait())["client_secret"] == "b"
