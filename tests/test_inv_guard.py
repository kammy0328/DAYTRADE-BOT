"""12-14 인버스 실전 성적 보호: 실거래 인버스가 계속 지면 멈추고, 멈춘 뒤 페이퍼 인버스가 이기면 다시 산다."""
import types

from engine import Engine


def _eng(live, paper):
    alerts = []

    def q(sql, args):
        if "mode='live'" in sql:
            return [{"net": n, "exit_time": t} for n, t in sorted(live, key=lambda x: x[1], reverse=True)][:args[-1]]
        since = args[-1]
        return [{"net": n} for n, t in paper if t > since]
    e = types.SimpleNamespace(mode="live", shadow=False, market="KR", prof=types.SimpleNamespace(label="국내"),
                              db=types.SimpleNamespace(_query=q), _inverse=lambda: {"114800"},
                              _alert=lambda k, m: alerts.append(m))
    for k in ("INV_GUARD_N", "INV_GUARD_MIN", "INV_GUARD_WIN", "INV_RESUME_N"):
        setattr(e, k, getattr(Engine, k))
    e.inv_guard = lambda: Engine.inv_guard(e)
    return e, alerts


LIVE = [(-5614, "2026-12-08T13:30"), (-288, "2026-12-08T13:31"), (-13965, "2026-12-09T12:16"), (-2610, "2026-12-09T13:49"),
        (1552, "2026-12-09T15:05"), (-5492, "2026-12-10T11:18"), (-320, "2026-12-10T11:25"), (548, "2026-12-10T14:30"),
        (-18488, "2026-12-11T09:47"), (21757, "2026-12-11T12:29"), (-1160, "2026-12-11T13:29"), (-19358, "2026-12-14T11:19")]


def test_pauses_on_real_losing_record_and_blocks_only_inverse():
    e, alerts = _eng(LIVE, [])
    assert "인버스 실전 성적 보호" in Engine._inv_guard_block(e, "114800")
    assert Engine._inv_guard_block(e, "005930") == ""
    assert len(alerts) == 1 and "멈춤" in alerts[0]
    e.mode = "paper"
    e.__dict__.pop("_inv_guard_cache")
    assert Engine._inv_guard_block(e, "114800") == ""                    # 페이퍼는 계속 산다


def test_resumes_after_paper_wins_after_pause():
    e, alerts = _eng(LIVE, [(-3000, "2026-12-14T13:00"), (5000, "2026-12-15T10:00"), (4000, "2026-12-15T11:00")])
    assert Engine._inv_guard_block(e, "114800")                           # 3회뿐 → 아직
    e, alerts = _eng(LIVE, [(-3000, "2026-12-14T13:00"), (5000, "2026-12-15T10:00"), (4000, "2026-12-15T11:00"),
                            (100, "2026-12-15T12:00"), (-200, "2026-12-11T10:00")])   # 멈추기 전 페이퍼는 세지 않음
    assert Engine._inv_guard_block(e, "114800") == ""


def test_no_pause_when_record_is_fine():
    e, _ = _eng([(1000, f"2026-12-0{i}T10:00") for i in range(1, 8)], [])
    assert Engine._inv_guard_block(e, "114800") == ""
