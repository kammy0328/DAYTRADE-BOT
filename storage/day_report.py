"""장 마감 매매 보고서 (HTML 한 장). data/reports/{market}_{mode}_{날짜}.html

거래 내역·성과 요약에 더해, 연구 일지(journal)에서 신호가 몇 번 나왔고 왜 막혔는지, 시장 필터가 얼마나 잠겼는지,
각 거래의 보유 중 최대 이익·손실(MFE/MAE)까지 한 번에 본다.
"""
from __future__ import annotations

import html
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from core.market import fmt_money, fmt_px
from storage.logger_db import build_report

REASON_KO = {
    "STOP_LOSS": "손절", "TAKE_PROFIT": "익절", "TRAILING_STOP": "추적 손절", "TIME_CUT": "시간 청산",
    "BREAKEVEN": "본절", "MARKET_CLOSE": "장 마감 청산", "KILL_SWITCH": "손실 한도 청산", "MANUAL": "수동 청산",
    "CATASTROPHE": "비상 손절", "REGIME_EXIT": "시장 회복 정리", "PARTIAL": "부분 익절",
}


def _read_journal(path: Path) -> list[dict]:
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def _hm(iso: str | None) -> str:
    if not iso:
        return "-"
    try:
        return datetime.fromisoformat(str(iso)).strftime("%H:%M:%S")
    except ValueError:
        return str(iso)[11:19]


def build_day_report(market: str, mode: str, day: str, trades: list[dict], capital: float,
                     journal_path: Path, cumulative: dict | None = None, strategy: str = "",
                     auto_note: str = "", compare: str = "") -> str:
    m = market
    rep = build_report(trades, capital, day)
    j = _read_journal(journal_path)
    sigs = [x for x in j if x.get("k") == "signal"]
    blocked = Counter((x.get("block") or "").split(":")[0].split("(")[0].strip() for x in sigs if x.get("block"))
    entries = [x for x in j if x.get("k") == "entry"]
    skips = Counter(x.get("why", "") for x in j if x.get("k") == "skip")
    jt = {(x.get("s"), str(x.get("exit_t"))[:19]): x for x in j if x.get("k") == "trade"}
    regime = [x for x in j if x.get("k") == "regime"]
    locked_min = sum(1 for x in regime if x.get("locked"))
    fills = [x for x in j if x.get("k") == "fill"]
    slip_e = [x["ticks"] for x in fills if x.get("purpose") == "ENTRY" and x.get("ticks") is not None]
    slip_x = [x["ticks"] for x in fills if x.get("purpose") == "EXIT" and x.get("ticks") is not None]

    def money(v, signed=False):
        return html.escape(fmt_money(m, v, signed=signed))

    def pct(v):
        return f"{v * 100:+.2f}%" if v is not None else "-"

    rows = []
    for t in trades:
        x = jt.get((t["symbol"], str(t.get("exit_time"))[:19]), {})
        hold = x.get("hold_s")
        rows.append(
            f"<tr><td>{_hm(t.get('entry_time'))}</td><td>{_hm(t.get('exit_time'))}</td>"
            f"<td><b>{html.escape(t.get('name') or t['symbol'])}</b><small>{html.escape(t['symbol'])}</small></td>"
            f"<td class=r>{t['qty']}</td><td class=r>{html.escape(fmt_px(t['symbol'], t['entry_price']))}</td>"
            f"<td class=r>{html.escape(fmt_px(t['symbol'], t['exit_price']))}</td>"
            f"<td class=r>{(str(int(hold // 60)) + '분 ' + str(int(hold % 60)) + '초') if hold else '-'}</td>"
            f"<td class=r>{pct(x.get('mfe_pct'))}</td><td class=r>{pct(x.get('mae_pct'))}</td>"
            f"<td class=r>{(format(x['r_mult'], '+.2f') + 'R') if x.get('r_mult') is not None else '-'}</td>"
            f"<td>{REASON_KO.get(t['reason'], t['reason'])}</td>"
            f"<td class='r {'up' if t['net'] > 0 else 'down' if t['net'] < 0 else ''}'>{money(t['net'], True)}</td></tr>")
    by_reason = "".join(f"<li><span>{REASON_KO.get(k, k)}</span><span>{v['count']}회</span>"
                        f"<b class='{'up' if v['net'] > 0 else 'down' if v['net'] < 0 else ''}'>{money(v['net'], True)}</b></li>"
                        for k, v in sorted(rep["by_reason"].items(), key=lambda kv: -kv[1]["count"]))
    blk = "".join(f"<li><span>{html.escape(k or '-')}</span><b>{n}회</b></li>" for k, n in blocked.most_common(8))
    skp = "".join(f"<li><span>{'호가 차이 넓음' if k == 'spread' else '매도호가가 너무 높음' if k == 'ask_above_cap' else html.escape(k)}</span><b>{n}회</b></li>"
                  for k, n in skips.most_common())
    cu = cumulative or {}
    label = {"KR": "국내", "US": "미국"}.get(m, m)
    mode_ko = {"live": "실거래", "paper": "페이퍼", "demo": "데모"}.get(mode, mode)
    avg = lambda xs: (sum(xs) / len(xs)) if xs else None  # noqa: E731
    se, sx = avg(slip_e), avg(slip_x)
    net_cls = "up" if rep["net"] > 0 else "down" if rep["net"] < 0 else ""
    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>{day} {label} {mode_ko} 매매 보고서</title><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{{margin:0;background:#000;color:#e8e8e8;font:14px/1.5 "Pretendard","Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif}}
main{{max-width:1080px;margin:0 auto;padding:40px 28px 60px}}
h1{{font-size:24px;margin:0 0 4px;letter-spacing:-.01em}} h2{{font-size:15px;margin:34px 0 10px;color:#bdbdbd}}
.muted,small{{color:#8a8a8a}} small{{display:block;font-size:11px}}
.kpi{{display:grid;grid-template-columns:repeat(4,1fr);gap:1px;background:#1c1c1c;border:1px solid #1c1c1c;border-radius:12px;overflow:hidden;margin-top:20px}}
.kpi div{{background:#0a0a0a;padding:14px 16px}} .kpi dt{{font-size:11.5px;color:#8a8a8a}} .kpi dd{{margin:2px 0 0;font-size:20px;font-weight:650;font-variant-numeric:tabular-nums}}
.big{{font-size:44px;font-weight:700;margin:14px 0 0;font-variant-numeric:tabular-nums;letter-spacing:-.02em}}
.up{{color:#ff5c5c}} .down{{color:#4f8cff}}
table{{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:13px}}
th{{text-align:left;font-weight:500;color:#8a8a8a;font-size:11.5px;padding:6px 8px;border-bottom:1px solid #262626}}
td{{padding:8px;border-bottom:1px solid #161616;vertical-align:top}} .r{{text-align:right}} th.r{{text-align:right}}
ul{{list-style:none;margin:0;padding:0}} li{{display:flex;gap:12px;justify-content:space-between;padding:6px 0;border-bottom:1px solid #161616}}
li span:first-child{{flex:1}} .cols{{display:grid;grid-template-columns:1fr 1fr;gap:28px}}
.note{{background:#0d0d0d;border:1px solid #1c1c1c;border-radius:10px;padding:12px 14px;white-space:pre-line}}
@media print{{body{{background:#fff;color:#000}} .kpi div{{background:#fff}}}}
</style></head><body><main>
<h1>{day} {label} 매매 보고서</h1>
<div class="muted">{mode_ko} · 전략 {html.escape(strategy or '-')} · 운용 금액 {money(capital)} · 만든 시각 {datetime.now().strftime('%Y-%m-%d %H:%M')}</div>
<div class="big {net_cls}">{money(rep['net'], True)} <span style="font-size:20px">{pct(rep['net_pct'])}</span></div>
<dl class="kpi">
<div><dt>거래</dt><dd>{rep['trades']}회</dd></div>
<div><dt>승률</dt><dd>{(str(round(rep['win_rate'] * 100)) + '%') if rep['trades'] else '-'}</dd></div>
<div><dt>손익비 (평균 이익 ÷ 평균 손실)</dt><dd>{(format(rep['payoff'], '.2f')) if rep['payoff'] else '-'}</dd></div>
<div><dt>최대 낙폭</dt><dd>{rep['mdd_pct'] * 100:.2f}%</dd></div>
<div><dt>평균 이익</dt><dd class=up>{money(rep['avg_win'], True) if rep['wins'] else '-'}</dd></div>
<div><dt>평균 손실</dt><dd class=down>{money(rep['avg_loss'], True) if rep['losses'] else '-'}</dd></div>
<div><dt>수수료·세금</dt><dd>{money(rep['costs'])}</dd></div>
<div><dt>누적 손익 ({cu.get('days', 0)}거래일)</dt><dd class="{'up' if cu.get('net', 0) > 0 else 'down' if cu.get('net', 0) < 0 else ''}">{money(cu.get('net', 0), True)}</dd></div>
</dl>

<h2>거래 내역</h2>
{'<table><thead><tr><th>진입</th><th>청산</th><th>종목</th><th class=r>수량</th><th class=r>진입가</th><th class=r>청산가</th><th class=r>보유</th><th class=r>최대 이익</th><th class=r>최대 손실</th><th class=r>R</th><th>사유</th><th class=r>손익</th></tr></thead><tbody>' + ''.join(rows) + '</tbody></table>' if rows else '<p class=muted>오늘은 거래가 없습니다.</p>'}

<div class="cols">
<section><h2>청산 사유별</h2><ul>{by_reason or '<li class=muted>-</li>'}</ul></section>
<section><h2>신호와 진입</h2><ul>
<li><span>전략 신호</span><b>{len(sigs)}회</b></li><li><span>실제 주문</span><b>{len(entries)}회</b></li>
<li><span>시장 필터로 신규 매수 잠긴 시간</span><b>{locked_min}분</b></li>
<li><span>체결 불리함 (진입 / 청산, 틱)</span><b>{'-' if se is None else format(se, '+.1f')} / {'-' if sx is None else format(sx, '+.1f')}</b></li>
</ul></section>
</div>
<div class="cols">
<section><h2>신호가 막힌 이유</h2><ul>{blk or '<li class=muted>막힌 신호 없음</li>'}</ul></section>
<section><h2>주문 직전 포기</h2><ul>{skp or '<li class=muted>없음</li>'}</ul></section>
</div>
{('<h2>실제 vs 같은 날 리플레이</h2><div class="note">' + html.escape(compare) + '</div>') if compare else ''}
{('<h2>다음 거래일 전략</h2><div class="note">' + html.escape(auto_note) + '</div>') if auto_note else ''}
<p class="muted" style="margin-top:40px">최대 이익·최대 손실은 보유 중 가장 유리했던·불리했던 가격 기준, R 은 처음 손절폭 대비 손익 배수입니다.</p>
</main></body></html>"""


def write_day_report(engine) -> Path | None:
    """엔진에서 호출: 오늘(현지 날짜) 보고서를 파일로 쓴다."""
    from config.settings import DATA_DIR
    day = engine.day.isoformat()
    try:
        trades = engine.db.trades_for_day(day)
        jpath = engine.journal.base / f"{engine.market.lower()}_{engine.mode}_{day}.jsonl"
        html_text = build_day_report(engine.market, engine.mode, day, trades, engine.risk.capital, jpath,
                                     engine.db.cumulative(), engine.auto_label(),
                                     engine.tuner.status if engine.tuner else "", engine.last_compare)
        v = getattr(engine, "variant", "")
        tag = engine.mode + (f"_{v}" if v in ("cand", "penny") else "")   # 후보 페이퍼·동전주 탭은 따로
        out = DATA_DIR / "reports" / f"{engine.market.lower()}_{tag}_{day}.html"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html_text, encoding="utf-8")
        return out
    except Exception:  # noqa: BLE001 — 보고서 실패가 매매를 막으면 안 됨
        return None
