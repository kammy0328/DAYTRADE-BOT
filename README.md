# 단타봇 (토스증권 Open API · 1~5분봉 장중 단타)

1분/5분봉 단기 모멘텀을 잡아 진입하고, 손절·트레일링·타임컷·킬 스위치로 계좌 리스크를 통제하는 자동매매 프로그램입니다.
Python `asyncio` 엔진 + 블랙 테마 데스크톱 UI(pywebview).

> 이 프로그램은 투자 수익을 보장하지 않습니다. 전략 파라미터는 검증 전 기본값이며, 실거래 전에 반드시 **페이퍼 모드**와 **백테스트**로 확인하세요.

## 빠른 시작

```bat
python -m pip install -r requirements.txt
copy .env.example .env
python main.py --mode demo        :: API 키 없이 가상 시세로 전체 흐름 확인
```

| 모드 | 시세 | 주문 | 용도 |
|---|---|---|---|
| `demo` | 가상(가상 종목명) | 가상 체결 | 화면·흐름 확인. 시계 6배속(`--speed`) |
| `paper` | 토스 실시간 | 가상 체결 | 실제 시장으로 전략 검증 (토스는 모의투자 서버가 없음) |
| `live` | 토스 실시간 | **실제 주문** | 실행 후 UI에서 `실거래 시작` → `시작` 입력해야 진입 시작 |

옵션: `--browser`(기본 브라우저로 열기), `--headless`(창 없이), `--port 8765`

## 토스증권 준비

1. 토스증권 WTS(PC 웹) 로그인 → 설정 → Open API → `client_id`, `client_secret` 발급 → `.env`에 입력
2. 같은 메뉴의 **허용 IP 관리**에 이 PC의 공인 IP 등록 (안 하면 403). 집 인터넷은 IP가 바뀔 수 있어서, 403이 나면 봇이 매매를 멈추고 텔레그램으로 알립니다.
3. `BOT_MODE=paper`로 며칠 돌려 로그·리포트 확인 → 그다음 `live`

## 구조

```
config/settings.py        모든 임계값·시간·한도 (UI 설정 화면에서 일부 수정 → data/user_settings.json)
core/                     모델, KST 시계·장 단계, 호가단위, 이벤트 버스, NTP 점검
broker/
  base_client.py          브로커 추상 인터페이스 (시세 / 주문 분리)
  rate_limiter.py         API 그룹별 토큰버킷 (피크 09:00~09:10 한도, 429 Retry-After, 헤더로 한도 학습)
  toss_client.py          토스 REST + WebSocket 구현
  paper_broker.py         가상 체결 (부분체결·슬리피지·수수료·거래세·조건주문 시뮬레이션)
  demo_market.py          데모용 가상 시세
market_data/
  scanner.py              거래대금 랭킹 → 정적/동적 필터 → 스코어 → WS 구독 교체
  candle_builder.py       틱 → 1분/5분봉, VWAP, RVOL, ATR
  regime_filter.py        지수 급락·5분봉 20이평 하회 시 신규매수 잠금, 종목 단기 급락 감지
strategy/momentum_breakout.py   N봉 고점 돌파 / VWAP 회복 진입
execution/
  order_manager.py        주문 상태머신, 정정·시장가 전환, 중복주문 방지
  risk_manager.py         킬 스위치, 사이징, 손절·본전·트레일링·부분익절·타임컷
  portfolio.py            봇 포지션 장부 (순손익 = 수수료·세금 포함)
  reconciler.py           잔고·미체결 대사, 베이스라인 분리, 안전 모드
storage/logger_db.py      SQLite 로그 + 재시작 복구 상태 + 일일 리포트
notify/telegram.py        텔레그램 알림
ui/                       로컬 대시보드 (127.0.0.1 전용, 세션 토큰)
engine.py                 전체 조립·스케줄
backtest/runner.py        같은 엔진으로 과거 1분봉 재생 + 파라미터 그리드
tests/                    단위 테스트 29개
```

## 지시서 대비 추가·변경한 것

토스 API 실제 스펙(v1.2.x)에 맞춰 조정했습니다.

- **페이퍼 모드 기본**: 토스는 모의투자 환경이 없어서 실시간 시세 + 가상 체결 모드를 따로 만들었습니다.
- **서버측 비상 손절**: 진입이 체결되면 토스 조건주문(SINGLE, 시장가 매도)을 평균가 -3%에 걸어둡니다. 봇이나 PC가 죽어도 증권사 쪽에 손절이 남습니다. 청산·부분청산 때마다 수량을 맞춰 다시 겁니다. (국내는 KRX 정규장에서만 발동)
- **봇 포지션과 기존 보유 분리**: 장 시작 시 보유 수량을 베이스라인으로 저장하고, 봇은 자기가 산 수량만 관리·청산합니다. `SCANNER_EXCLUDE_SYMBOLS`로 아예 제외할 종목도 지정할 수 있습니다.
- **재시작 복구**: 당일 실현손익, 종목별 진입 횟수, 킬 스위치, 포지션(스톱·트레일링 상태 포함)을 SQLite에 저장했다가 복원합니다.
- **장 마감 시간표**: 15:10 신규 진입 마감 → 15:15 청산 시작 → 15:19 남은 물량 시장가 강제 → 15:20 종가 단일가. 토스 장 운영 캘린더로 조기개장·휴장 반영.
- **장 초반 관망**: 09:00~09:05 진입 금지 (주문조회 API 한도도 이때 절반).
- **VI 대응**: 매수 유의사항 API의 VI 정보를 진입 직전에 다시 확인, 해제 후 5분간 재진입 보류.
- **호가단위 자동 보정**, **수수료·거래세 포함 순손익**, 수수료율은 API에서 받아옴.
- **정정 = 새 orderId**: 토스는 정정 시 주문을 새 ID로 대체하므로 내부 주문 하나가 여러 브로커 ID를 추적합니다.
- **clientOrderId 멱등키**: 네트워크 오류로 재시도해도 중복 주문이 생기지 않습니다.
- **WS 규칙 준수**: 선언형(전체 목록 재전송) 구독, 60초 PING, 장중 무수신 시 재연결, 재연결 뒤 REST로 주문 재동기화, 토큰 재발급 시 선제 재연결.
- **수동 패닉 버튼**, **진입 일시정지**, **실거래 시작 확인 절차**.
- 시계 점검: NTP 실패 시 토스 응답 `Date` 헤더로 오차 확인.

## 주요 설정 (기본값)

| 항목 | 기본 | 의미 |
|---|---|---|
| `risk.capital` | 1,000만 | 손실 한도·비중 계산 기준 |
| `risk.daily_loss_limit` | 2.5% | 실현+미실현 순손익이 -2.5%면 킬 스위치 |
| `risk.max_positions` / `max_weight` | 2 / 40% | 동시 보유 / 종목당 비중 |
| `risk.stop_loss_pct` | 1.2% | 고정 손절 (스윙저점과 더 타이트한 쪽, 최소 0.6%) |
| `risk.take_profit_pct` | 2% | 도달 시 절반 익절 + 트레일링 |
| `risk.trail_activate_pct` / `trail_pct` | 1% / 0.8% | 트레일링 시작 / 고점 대비 반락 |
| `risk.time_cut_min` | 4분 | 그때까지 +0.3% 미만이면 청산 |
| `scanner.change_min~max` | +2~+12% | 등락률 범위, +22% 이상 추격 금지 |
| `regime.index_drop_lock` | -1.5% | 지수 급락 시 신규 매수 잠금 |

## 테스트 · 백테스트

```bat
python -m pytest -q
python -m backtest.runner --symbols 005930,000660 --fetch --days 20
python -m backtest.runner --symbols 005930 --grid risk.stop_loss_pct=0.01,0.012,0.015 risk.trail_pct=0.006,0.008
```

## exe 빌드

```bat
build\build.bat
```
`dist\DaytradeBot\DaytradeBot.exe` 옆에 `.env`를 두고 실행합니다. 로그·DB는 같은 폴더의 `data\`에 쌓입니다.

## 실거래 전 확인할 것

- [ ] 페이퍼 모드로 최소 며칠, 리포트의 승률·손익비·MDD 확인
- [ ] `.env`의 `RISK_SELL_TAX_RATE`를 현재 증권거래세율로 설정
- [ ] 소액(운용자금·종목당 최대 투입 축소)으로 첫 실거래
- [ ] 조건주문(비상 손절)이 토스 앱에서 보이는지, 청산 후 사라지는지 확인
- [ ] 텔레그램 알림 수신 확인 (킬 스위치, WS 장기 단절, 장 마감 청산 완료, IP 차단, 일일 리포트)

차트: [TradingView Lightweight Charts](https://www.tradingview.com/lightweight-charts/) (Apache-2.0) · 폰트: Pretendard (OFL)
