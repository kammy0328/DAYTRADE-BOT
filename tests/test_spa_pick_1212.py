"""12-12: 운 보정(SPA)은 실제로 고른 후보의 값으로 잰다.
고를 수 없는 다른 후보(새 날짜 확인 전 조합 탐색 등)가 강하다고 해서 고른 후보가 통과하면 안 된다."""
import random

from backtest import auto_tune as at


def _keys(n):
    return [f"2026-{10 + i // 28:02d}-{1 + i % 28:02d}" for i in range(n)]


def _mat():
    rng = random.Random(3)
    keys = _keys(34)
    base = [rng.gauss(0.0, 0.004) for _ in keys]
    mat = {"mom_base": dict(zip(keys, base))}
    for i in range(30):                                        # 잡음 후보
        mat[f"n{i}"] = {d: b - 0.0003 + rng.gauss(0, 0.002) for d, b in zip(keys, base)}
    mat["weak"] = {d: b + 0.0004 + rng.gauss(0, 0.003) for d, b in zip(keys, base)}     # 고른 후보 (약한 우위)
    mat["ex_strong"] = {d: b + 0.002 + rng.gauss(0, 0.001) for d, b in zip(keys, base)}  # 고를 수 없는 강한 후보
    return mat, keys


def test_spa_pick_uses_chosen_candidate_not_strongest_other():
    mat, keys = _mat()
    p_any = at.spa_pvalue(mat, keys, B=400)
    p_weak = at.spa_pvalue(mat, keys, B=400, pick="weak")
    p_strong = at.spa_pvalue(mat, keys, B=400, pick="ex_strong")
    assert p_any < 0.05                       # '누군가는 낫다' 는 강한 후보 덕에 통과
    assert p_strong == p_any                  # 1등을 고르면 예전과 같다
    assert p_weak > 0.2                       # 약한 후보 자신은 통과 못 함


def test_spa_pick_unknown_falls_back_to_max():
    mat, keys = _mat()
    assert at.spa_pvalue(mat, keys, B=200, pick="없음") == at.spa_pvalue(mat, keys, B=200)
