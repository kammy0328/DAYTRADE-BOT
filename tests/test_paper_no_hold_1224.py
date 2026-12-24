"""12-24 사용자 요청: 자동 판단이 '관망'인 날에도 가상 매매(페이퍼)는 기본 전략으로 계속 산다.

12-24 점검: 자동 판단 관망이면 실거래 옆 페이퍼도 _follow_peer → _apply_auto_hold 로 같이 관망해,
12-24 03:42 엔비디아 신호가 페이퍼에서도 '자동 판단 관망'으로 보류됐다. 로그 문구("관망 (가상 매매·후보는 계속…)")와도 어긋났고
가상매매 수익 확인 기록이 0건으로 남았다. 실거래 엔진과 실제 계좌로 매매하는 동전주 탭(lane_live)은 그대로 관망한다.
"""
from types import SimpleNamespace

from engine import Engine

HOLD = "자동 판단: 최근 성적이 모든 전략에서 기준 미달이라 오늘은 관망"


def eng(shadow, lane_live=False, trade=False):
    return SimpleNamespace(shadow=shadow, lane_live=lane_live, s=SimpleNamespace(wf_trade=trade, wf_pick=None),
                           risk=SimpleNamespace(auto_hold=""))


def test_live_engine_still_holds():
    e = eng(shadow=False)
    Engine._apply_auto_hold(e)
    assert e.risk.auto_hold == HOLD


def test_paper_engine_keeps_buying_on_hold_day():
    e = eng(shadow=True)
    Engine._apply_auto_hold(e)
    assert e.risk.auto_hold == ""


def test_paper_clears_old_hold():
    e = eng(shadow=True)
    e.risk.auto_hold = HOLD                       # 업데이트 전 상태에서 남은 관망
    Engine._apply_auto_hold(e)
    assert e.risk.auto_hold == ""


def test_penny_tab_on_real_account_still_holds():
    e = eng(shadow=True, lane_live=True)
    Engine._apply_auto_hold(e)
    assert e.risk.auto_hold == HOLD


def test_other_hold_reason_untouched():
    e = eng(shadow=True)
    e.risk.auto_hold = "허용 IP 불일치"
    Engine._apply_auto_hold(e)
    assert e.risk.auto_hold == "허용 IP 불일치"
