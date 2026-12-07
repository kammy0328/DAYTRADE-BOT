from backtest.walkforward import summarize, walk_forward


def test_walk_forward_uses_only_past_days_and_goes_flat():
    days = ["d1", "d2", "d3", "d4", "d5"]
    m = {"A": {"d1": 0.01, "d2": 0.01, "d3": -0.05, "d4": 0.02, "d5": 0.02},
         "B": {"d1": -0.01, "d2": -0.01, "d3": 0.03, "d4": -0.01, "d5": -0.01}}
    wf = walk_forward(m, days, lookback=2)
    assert [x.day for x in wf] == ["d3", "d4", "d5"]
    assert wf[0].pick == "A" and wf[0].ret == -0.05          # d1~d2 성적으로 골랐고 d3 결과는 몰랐음
    assert wf[1].pick == "B" and wf[1].ret == -0.01          # d2~d3: A -4%, B +2% → B
    assert summarize(wf)["days"] == 3


def test_flat_when_all_negative():
    m = {"A": {"a": -0.01, "b": -0.02, "c": 0.05}}
    wf = walk_forward(m, ["a", "b", "c"], lookback=2)
    assert wf[0].pick is None and wf[0].ret == 0.0
