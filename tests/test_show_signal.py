"""이미 켜져 있을 때 한 번 더 실행하면 켜져 있는 쪽 창을 앞으로 (12-25, core/show_signal.py).

12-25: 창이 트레이에 숨어 있는 PC 에서 단타봇을 한 번 더 실행하니 "이미 실행 중입니다" 안내만 뜨고 창은 나오지 않았다."""
import threading
import time

from core import show_signal as ss


def test_request_is_taken_by_watcher(tmp_path):
    shown = []
    w = ss.Watcher(lambda: shown.append(1), base=tmp_path, period=0.02)
    w.start()
    try:
        assert ss.request(base=tmp_path, wait_s=2.0, step=0.02) is True
    finally:
        w.stop(2.0)                                         # 표시를 먼저 지우고 창을 띄우므로, 띄우는 일이 끝나기를 기다린다
    assert shown == [1]
    assert not ss.flag_path(tmp_path).exists()


def test_request_times_out_and_cleans_up(tmp_path):
    """받을 쪽이 없으면(예전 버전이 켜져 있음) False 이고 표시를 남기지 않는다."""
    naps = []
    assert ss.request(base=tmp_path, wait_s=0.5, step=0.1, sleep=naps.append) is False
    assert len(naps) == 5
    assert not ss.flag_path(tmp_path).exists()


def test_watcher_ignores_stale_flag(tmp_path):
    """켜지기 전에 남아 있던 오래된 표시로 창이 갑자기 뜨지 않는다."""
    shown = []
    p = ss.flag_path(tmp_path)
    p.write_text(str(time.time() - ss.STALE_S - 5), encoding="utf-8")
    w = ss.Watcher(lambda: shown.append(1), base=tmp_path)
    assert w.step() is False
    assert shown == [] and not p.exists()
    p.write_text("깨진 값", encoding="utf-8")
    assert w.step() is False and not p.exists() and shown == []


def test_watcher_start_drops_leftover_flag(tmp_path):
    shown = []
    p = ss.flag_path(tmp_path)
    p.write_text(str(time.time()), encoding="utf-8")       # 방금 것이라도 켜지기 전 것은 지금 요청이 아니다
    w = ss.Watcher(lambda: shown.append(1), base=tmp_path, period=0.02)
    w.start()
    time.sleep(0.15)
    w.stop(2.0)
    assert shown == [] and not p.exists()


def test_watcher_does_not_take_while_closing(tmp_path):
    """업데이트로 꺼지는 중이면 받지 않는다: 두 번째 실행이 기다렸다가 대신 켜진다."""
    shown = []
    closing = {"on": True}
    w = ss.Watcher(lambda: shown.append(1), base=tmp_path, busy=lambda: closing["on"])
    p = ss.flag_path(tmp_path)
    p.write_text(str(time.time()), encoding="utf-8")
    assert w.step() is False and p.exists() and shown == []
    closing["on"] = False
    assert w.step() is True and not p.exists() and shown == [1]


def test_watcher_survives_show_error(tmp_path):
    def boom():
        raise RuntimeError("창 없음")
    w = ss.Watcher(boom, base=tmp_path)
    ss.flag_path(tmp_path).write_text(str(time.time()), encoding="utf-8")
    assert w.step() is True                                 # 받았다고는 알린다 (안내 창이 겹쳐 뜨지 않게)
    assert not ss.flag_path(tmp_path).exists()


def test_flag_is_taken_before_show(tmp_path):
    """창을 띄우는 데 시간이 걸려도 두 번째 실행은 바로 끝난다 (표시를 먼저 지운다)."""
    seen = []
    w = ss.Watcher(lambda: seen.append(ss.flag_path(tmp_path).exists()), base=tmp_path)
    ss.flag_path(tmp_path).write_text(str(time.time()), encoding="utf-8")
    assert w.step() is True and seen == [False]


# ---------------------------------------------------------------- 두 번째 실행이 할 일
def _run(running_seq, tray=False, ask=None, tries=10):
    calls = {"notify": 0, "ask": 0, "sleep": 0, "clear": 0}
    seq = list(running_seq)

    def running(_port):
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def _ask():
        calls["ask"] += 1
        return bool(ask(calls["ask"])) if ask else False

    def _notify():
        calls["notify"] += 1

    out = ss.second_launch(8765, tray, running, _notify, ask=_ask, sleep=lambda s: calls.__setitem__("sleep", calls["sleep"] + 1),
                           tries=tries, clear_flag=lambda: calls.__setitem__("clear", calls["clear"] + 1))
    return out, calls


def test_first_launch_just_starts():
    out, c = _run([False])
    assert out is False and c == {"notify": 0, "ask": 0, "sleep": 0, "clear": 0}


def test_second_launch_shows_window_and_exits_quietly():
    out, c = _run([True], ask=lambda n: True)
    assert out is True and c["ask"] == 1 and c["notify"] == 0 and c["sleep"] == 0


def test_second_launch_falls_back_to_notice_for_old_version():
    """켜져 있는 쪽이 예전 버전이면 받아 주지 못한다 → 끝까지 기다린 뒤 안내 창 한 번."""
    out, c = _run([True], ask=lambda n: False)
    assert out is True and c["notify"] == 1 and c["ask"] == 2 and c["sleep"] == 10


def test_second_try_can_succeed():
    out, c = _run([True], ask=lambda n: n == 2)
    assert out is True and c["notify"] == 0 and c["ask"] == 2 and c["sleep"] == 5


def test_autostart_duplicate_is_silent():
    """Windows 자동 실행(--tray)으로 겹쳐 켜진 것은 창을 건드리지 않고 안내도 없다."""
    out, c = _run([True], tray=True, ask=lambda n: True)
    assert out is True and c["ask"] == 0 and c["notify"] == 0


def test_after_update_old_one_exits_then_this_starts():
    """업데이트 직후: 이전 실행이 2초 뒤 꺼지면 이 실행이 켜진다 (받지 못한 표시는 치운다)."""
    out, c = _run([True, True, False], ask=lambda n: False)
    assert out is False and c["notify"] == 0 and c["clear"] == 1 and c["sleep"] == 2


def test_concurrent_requests_one_show_each(tmp_path):
    """아이콘을 빠르게 두 번 눌러도 요청마다 한 번 받고, 둘 다 조용히 끝난다."""
    shown = []
    w = ss.Watcher(lambda: shown.append(1), base=tmp_path, period=0.02)
    w.start()
    res = []
    ts = [threading.Thread(target=lambda: res.append(ss.request(base=tmp_path, wait_s=2.0, step=0.02))) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    w.stop(2.0)
    assert res == [True, True] and 1 <= len(shown) <= 2


# ---------------------------------------------------------------- 켜져 있는 쪽이 하는 일 (main.Runner)
def _runner():
    import main as app
    r = app.Runner.__new__(app.Runner)
    return app, r


def test_show_request_takes_window_out_of_tray():
    app, r = _runner()
    calls = []
    r._in_tray = True
    r.from_tray = lambda: calls.append("from_tray")
    r._show_requested()
    assert calls == ["from_tray"]


def test_show_request_brings_minimized_window_front():
    app, r = _runner()
    calls = []

    class Api:
        def front(self):
            calls.append("front")

    r._in_tray = False
    r._api = Api()
    r._show_requested()
    assert calls == ["front"]


def test_show_request_without_native_api_restores_window():
    app, r = _runner()
    calls = []

    class Win:
        def restore(self):
            calls.append("restore")

    r._in_tray = False
    r._win = Win()
    r._show_requested()
    assert calls == ["restore"]


def test_closing_now_blocks_requests():
    app, r = _runner()

    class Evt:
        def __init__(self, on):
            self.on = on

        def is_set(self):
            return self.on

    r._stop_evt = Evt(False)
    assert r._closing_now() is False
    r._allow_close = True
    assert r._closing_now() is True
    r._allow_close = False
    r._stop_evt = Evt(True)
    assert r._closing_now() is True
    del r._stop_evt                                         # 아직 엔진 스레드가 만들기 전이어도 죽지 않는다
    assert r._closing_now() is False


def test_window_api_front_falls_back_off_windows():
    import main as app
    calls = []

    class Win:
        def restore(self):
            calls.append("restore")

    api = app.WindowApi()
    api._win = Win()
    api.front()
    assert calls == ["restore"]


def test_already_running_notice_points_to_hidden_icons(monkeypatch, capsys):
    import main as app
    monkeypatch.setattr(app.sys, "platform", "linux")
    app.notify_already_running()
    out = capsys.readouterr().out
    assert "숨겨진 아이콘" in out and "이미 실행 중" in out
