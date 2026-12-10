from backtest import auto_tune, walkforward


def test_retired_candidate_name_shows_korean_label():
    # 12-10: 삭제된 후보 이름이 active_params_us.json 에 남아 로그에 영문 키가 그대로 보였다
    assert auto_tune.label("pb_am_inv_off") == "눌림 재돌파 오전 · 인버스 안 씀"


def test_retired_names_are_not_candidates():
    for m in ("KR", "US"):
        assert not set(auto_tune.RETIRED_LABELS) & set(walkforward.candidates(m))
