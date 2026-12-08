import asyncio

from notify import telegram_setup as ts


class Resp:
    def __init__(self, data): self.data = data
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def json(self, content_type=None): return self.data


class Sess:
    def __init__(self, table): self.table, self.calls = table, []
    def post(self, url, json=None):
        m = url.rsplit("/", 1)[1]
        self.calls.append((m, json))
        return Resp(self.table[m])


TOKEN = "123456789:" + "A" * 35


def test_token_shape_and_mask():
    assert ts.valid_token(TOKEN) and not ts.valid_token("abc") and ts.mask("987654321") == "…4321"


def test_find_chats_lists_senders():
    s = Sess({"getMe": {"ok": True, "result": {"username": "my_bot"}},
              "getUpdates": {"ok": True, "result": [{"message": {"chat": {"id": 555123, "first_name": "승우"}}}]}})
    r = asyncio.run(ts.find_chats(TOKEN, session=s))
    assert r["ok"] and r["chats"] == [{"id": "555123", "name": "승우"}] and r["bot"] == "my_bot"


def test_find_chats_asks_to_message_bot_first():
    s = Sess({"getMe": {"ok": True, "result": {"username": "my_bot"}}, "getUpdates": {"ok": True, "result": []}})
    r = asyncio.run(ts.find_chats(TOKEN, session=s))
    assert not r["ok"] and "@my_bot" in r["msg"]


def test_bad_token_rejected_without_call():
    s = Sess({})
    assert not asyncio.run(ts.find_chats("nope", session=s))["ok"] and s.calls == []
