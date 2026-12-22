"""네트워크 없는 TossClient: 실제 _request·토큰 발급 코드를 그대로 지나가고, 보낸 요청만 적어 둔다."""
import json as _json

from broker.toss_client import TossClient


class Resp:
    def __init__(self, status=200, body=None):
        self.status, self.body, self.headers, self.content_length = status, body or {}, {}, 1

    async def json(self, content_type=None):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeSession:
    closed = False

    def __init__(self):
        self.calls, self.tokens = [], 0
        self.block = False                       # 허용 IP 아님 (토큰 발급 403)
        self.rest_block = False                  # 토큰은 유효하지만 조회가 403 ip-not-allowed
        self.auth_code = None                    # (상태, 코드): 그 밖의 토큰 발급 실패
        self.orders = {}

    def sent(self, method):
        return [(p, b) for m, p, b in self.calls if m == method]

    def post(self, url, **kw):                   # 토큰 발급
        self.tokens += 1
        if self.block:
            return Resp(403, {"error": "access_denied"})
        if self.auth_code:
            return Resp(self.auth_code[0], {"error": self.auth_code[1]})
        return Resp(200, {"access_token": f"t{self.tokens}", "expires_in": 86400})

    def get(self, url, params=None, headers=None):
        self.calls.append(("GET", url, params))
        return Resp(200, [])

    def request(self, method, url, params=None, json=None, headers=None):
        path = url.split(".com", 1)[-1] if ".com" in url else url
        self.calls.append((method, path, _json.loads(_json.dumps(json)) if json is not None else None))
        if self.rest_block:
            return Resp(403, {"error": {"code": "ip-not-allowed", "message": ""}})
        n = len(self.calls)
        if "upbit" in url:
            return Resp(200, {"uuid": f"u{n}"})
        if path.endswith("/conditional-orders"):
            return Resp(200, {"result": {"conditionalOrderId": f"c{n}"}})
        if method == "POST":
            b = json or {}
            if b.get("side"):
                self.orders[f"o{n}"] = {"orderId": f"o{n}", "symbol": b["symbol"], "side": b["side"], "status": "FILLED",
                                        "quantity": b["quantity"], "execution": {"filledQuantity": b["quantity"], "averageFilledPrice": "10000"}}
            return Resp(200, {"result": {"orderId": f"o{n}"}})
        oid = path.rsplit("/", 1)[-1]
        if oid in self.orders:
            return Resp(200, {"result": self.orders[oid]})
        if path.endswith("/buying-power"):
            return Resp(200, {"result": {"cashBuyingPower": "1000000"}})
        if path.endswith("/orderbook"):
            return Resp(200, {"result": {"asks": [{"price": "10000", "volume": "9"}], "bids": [{"price": "9990", "volume": "9"}]}})
        if path.endswith("/stocks"):
            return Resp(200, {"result": [{"symbol": (params or {}).get("symbols", ""), "name": "x"}]})
        return Resp(200, {"result": {}})

    async def close(self):
        self.closed = True


def toss(settings, trading=True):
    settings.secrets.client_id, settings.secrets.client_secret, settings.secrets.account_seq = "id", "sec", "1"
    c = TossClient(settings, trading_enabled=trading)
    c._session = ses = FakeSession()

    async def nowait(*a):
        return None
    c.limiter.acquire = nowait
    return c, ses
