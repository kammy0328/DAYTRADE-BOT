(() => {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const T = window.UI_TOKEN;
  // 화면 오류를 프로그램 기록(bot.log)에 남긴다 (12-23: 설정 버튼 오류가 기록에 안 남아 원인을 바로 못 찾았다)
  const jsSeen = new Set();
  function jsErr(e, where) {
    try {
      const msg = String((e && (e.stack || e.message)) || e).slice(0, 600), k = (where || "") + msg.slice(0, 120);
      if (/ResizeObserver loop/.test(msg)) return;                 // 브라우저가 내는 무해한 경고
      if (jsSeen.has(k) || jsSeen.size > 30) return;
      jsSeen.add(k);
      fetch(`/api/jserr?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ msg, where: where || "", view: (typeof S !== "undefined" && S) ? `${S.view || ""}/${S.market || ""}` : "" }) }).catch(() => {});
    } catch (_) { /* 기록 실패는 무시 */ }
  }
  window.addEventListener("error", (ev) => jsErr(ev.error || ev.message, "error"));
  window.addEventListener("unhandledrejection", (ev) => jsErr(ev.reason, "promise"));
  // 통화별 숫자 표기 (국내: 원 정수 / 미국: $ 소수 2자리)
  const isUSD = () => S.cur === "USD";
  // 미국 $1 미만(동전주)은 0.0001 단위 호가라 소수 4자리까지
  const won = (v) => (v == null || isNaN(v) ? "-" : isUSD()
    ? Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: Math.abs(v) < 1 && v !== 0 ? 4 : 2 })
    : Math.round(v).toLocaleString("ko-KR"));
  const signed = (v) => (v > 0 ? "+" : v < 0 ? "−" : "") + (isUSD() ? "$" : "") + won(Math.abs(v));
  const money = (v) => (isUSD() ? "$" + won(v) : won(v) + "원");
  const unit = () => (isUSD() ? "" : "원");
  const pct = (v, d = 2) => (v == null || isNaN(v) ? "-" : (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v * 100).toFixed(d) + "%");
  const cls = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
  // 미국장 금액 옆에 원화 환산 (토스 환율)
  const krw = (v, sign = false) => {
    const fx = S.fx;
    if (!isUSD() || !fx || v == null || isNaN(v)) return "";
    const w = Math.round(v * fx);
    return "≈ " + (sign ? (w > 0 ? "+" : w < 0 ? "−" : "") : "") + Math.abs(w).toLocaleString("ko-KR") + "원";
  };
  // 미국 탭: 달러 금액 아래에 원화 환산을 크게 (≈ 원)
  function krwLine(el, v, sign = false, cls = "") {
    if (!el) return;
    const t = krw(v, sign);
    el.hidden = !t;
    if (t && el.textContent !== t) el.textContent = t;
    el.className = el.className.split(" ").filter((c) => !["up", "down", "flat"].includes(c)).join(" ") + (cls ? " " + cls : "");
  }
  const REASON = {
    STOP_LOSS: "손절", TRAILING_STOP: "트레일링 청산", TAKE_PROFIT: "부분 익절", TIME_CUT: "타임컷",
    MARKET_CLOSE: "장 마감 청산", KILL_SWITCH: "손실 한도 청산", MANUAL: "수동 청산", CATASTROPHE: "비상 손절",
    REGIME_EXIT: "시장 회복 정리",
  };
  const MODE = { demo: "데모", paper: "페이퍼", live: "실거래" };

  const S = { snap: null, selected: null, rows: new Map(), cards: new Map(), lastExit: {}, logFilter: "now",
              chart: null, candle: null, vwap: null, lines: [], lastBar: null, settings: {},
              market: null, markets: [], states: {}, logs: {}, cur: "KRW", pstates: {}, cstates: {}, pv: {} };
  try { S.pv = JSON.parse(localStorage.getItem("dtb.pv") || "{}") || {}; } catch (e) { S.pv = {}; }
  // 실거래 옆 페이퍼: 시장마다 '실거래 | 페이퍼 | 후보' 중 무엇을 보는지. 서버 쪽 키는 "KR_P"(지금 전략)·"KR_C"(후보 전략)
  const mkInfo = (m) => (S.markets || []).find((x) => x.market === m) || {};
  const paperOn = (m) => !!mkInfo(m).paper_on || !!(S.pstates || {})[m];
  const candOn = (m) => !!mkInfo(m).cand_on || !!(S.cstates || {})[m];
  const view = (m = S.market) => { const v = S.pv[m]; return v === true ? "paper" : v || "live"; };
  const vk = (m = S.market) => { const v = view(m); return v === "paper" && paperOn(m) ? m + "_P" : v === "cand" && candOn(m) ? m + "_C" : m; };
  const sk = (s) => (s && s.shadow ? s.market + (s.variant === "cand" ? "_C" : s.variant === "penny" ? "_N" : "_P") : s && s.market);
  const isShadowKey = (k) => /_[PC]$/.test(k || "");
  const mkName = (k) => (k.startsWith("US") ? "미국" : "국내") + (k.endsWith("_P") ? " 페이퍼" : k.endsWith("_C") ? " 후보" : k.endsWith("_N") ? " 동전주" : "");
  let toastT = null;
  function toast(msg, bad) {
    const t = document.getElementById("miniToast");
    if (!t || !msg) return;
    t.textContent = msg; t.classList.toggle("bad", !!bad); t.hidden = false;
    clearTimeout(toastT); toastT = setTimeout(() => { t.hidden = true; }, 4200);
  }

  async function apiAll(cmd) {
    const r = await fetch(`/api/cmd?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cmd, market: "all" }) });
    return r.json();
  }
  async function apiM(cmd, arg, market) {        // 시장을 정해서 (검색처럼 지금 탭과 상관없이)
    try {
      const r = await fetch(`/api/cmd?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cmd, arg, market }) });
      return r.json();
    } catch (e) { return { ok: false }; }
  }
  async function api(cmd, arg) {
    const r = await fetch(`/api/cmd?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cmd, arg, market: vk() }) });
    return r.json();
  }

  // ------------------------------------------------------------ 숫자 롤링
  function rollNumber(el, text) {
    if (el.dataset.text === text) return;
    const prev = el.dataset.text || "";
    el.dataset.text = text;
    const chars = [...text];
    if (prev.length !== text.length || el.children.length !== chars.length + 1) {
      el.innerHTML = "";
      chars.forEach((c) => el.appendChild(makeChar(c)));
      const u = document.createElement("span"); u.className = "unit"; u.textContent = unit(); el.appendChild(u);
      requestAnimationFrame(() => chars.forEach((c, i) => setChar(el.children[i], c)));
      return;
    }
    chars.forEach((c, i) => {
      const node = el.children[i];
      const isDigit = /\d/.test(c);
      if (isDigit !== node.classList.contains("digit")) el.replaceChild(makeChar(c), node), setChar(el.children[i], c);
      else setChar(node, c);
    });
  }
  function makeChar(c) {
    if (/\d/.test(c)) {
      const d = document.createElement("span"); d.className = "digit";
      const col = document.createElement("span"); col.className = "col";
      for (let i = 0; i < 10; i++) { const s = document.createElement("span"); s.textContent = i; col.appendChild(s); }
      d.appendChild(col); return d;
    }
    const s = document.createElement("span"); s.className = "ch"; s.textContent = c; return s;
  }
  function setChar(node, c) {
    if (!node.classList.contains("digit")) { node.textContent = c; return; }
    if (node._c === c) return;
    // 1~2초마다 바뀌는 끝자리는 천천히 굴리면 늘 반쯤 걸쳐 보여서 읽을 수 없다 → 자주 바뀌는 자리는 빠르게
    const now = performance.now();
    node.firstChild.style.transitionDuration = node._t && now - node._t < 2500 ? ".12s" : "";
    node._t = now; node._c = c;
    node.firstChild.style.transform = `translateY(${-Number(c) * 1.12}em)`;
  }

  // ------------------------------------------------------------ 상단
  function renderTop(s) {
    const m = $("#mode");
    // 위쪽 모드 표시는 프로그램 전체 모드 (미국만 페이퍼여도 국내가 실거래면 '실거래')
    const gmode = Object.values(S.states || {}).some((st) => st && st.mode === "live") ? "live" : s.mode;
    m.textContent = MODE[gmode];
    m.className = "mode " + (gmode === "live" ? "live" : "");
    // 이 시장이 실거래면 '실거래 | 페이퍼' 전환 (다시 시작 없이 따로 돈다). 전체가 페이퍼면 예전 모드 버튼
    const base = (S.states || {})[S.market];
    // 실거래 | 페이퍼 | 후보 는 국내·미국 화면에서만. 전체·장기 투자는 시장 하나가 아니라 숨기고,
    // 코인은 토스에 코인 주문이 없어 항상 가상 매매라 '코인 페이퍼' 표시만 (누를 수 없음)
    const stockView = groupOf() === "stock";
    const seg = !!(base && base.mode === "live") && stockView && !S.market.endsWith("_N");
    // 12-09: 실거래 중이면 왼쪽 모드 버튼(실행 모드 바꾸기)과 오른쪽 '실거래 | 페이퍼 | 후보'(보기 전환)에 '실거래'가 두 번 보여
    // 헷갈렸다 → 실거래 중엔 왼쪽 버튼을 숨기고 실행 모드는 설정에서 바꾼다. 페이퍼·데모로 돌 때만 왼쪽에 경고처럼 보인다
    m.hidden = gmode === "live";      // 12-11: 실행 모드 바꾸기 기능은 없앰 (페이퍼·데모로 돌 때 표시만)
    $("#mseg").hidden = !seg;
    // 동전주 탭: 전환 대신 지금 상태 (가상 매매 / 실거래) 와 실거래 조건
    const lt = $("#laneTag");
    const lane = stockView && S.market.endsWith("_N") ? (S.states[S.market] || {}).lane : null;
    lt.hidden = !lane;
    if (lane) {
      const sh = lane.share ? ` · 총자산 ${Math.round(lane.share * 100)}%` : "";
      const t = (lane.mode === "live" ? "실거래" : "가상 매매") + sh;
      if (lt.textContent !== t) lt.textContent = t;
      lt.className = "lane-tag" + (lane.mode === "live" ? " live" : "");
      lt.title = lane.text || "";
    }
    if (seg) {
      const cur = vk().endsWith("_P") ? "paper" : vk().endsWith("_C") ? "cand" : "live";
      $("#mseg").querySelectorAll("button").forEach((b) => {
        const on = b.dataset.v === cur;
        b.classList.toggle("on", on); b.setAttribute("aria-pressed", String(on));
      });
      requestAnimationFrame(() => movePill(false, "#mseg"));
      const cl = mkInfo(S.market).cand_label || ((S.cstates[S.market] || {}).cand || {}).label;
      $("#msegC").hidden = !candOn(S.market);
      const cu = (S.cstates[S.market] || {}).entry_until;
      $("#msegC").title = cl ? `후보 전략 페이퍼: ${cl}${cu ? ` · 신규 매수는 ${cu}(현지)까지` : ""} · 지금 전략 페이퍼와 같은 시세·같은 금액으로 나란히` : "";
      $("#msegP").title = paperOn(S.market)
        ? `${mkName(S.market)} 페이퍼 · 항상 자동 매매, 가상 운용 금액은 실거래와 따로`
        : `${mkName(S.market)} 페이퍼를 다시 켜는 중`;
      $("#msegP").classList.toggle("busy", !paperOn(S.market));     // 다시 켜는 중일 때만 흐리게
    }
    const mixed = gmode === "live" && Object.values(S.states || {}).some((st) => st && st.mode !== "live");
    m.title = mixed ? "실거래 · 미국은 페이퍼 (설정 > 시장별 모드)" : "실행 모드 바꾸기";
    $("#clock").textContent = (s.now || "").slice(11, 19);
    const ph = $("#phase");
    const waiting = ["CLOSED", "AFTER", "PREOPEN"].includes(s.phase) && s.next_open && s.now;
    if (waiting) {
      const sec = Math.max(0, Math.round((Date.parse(s.next_open) - Date.parse(s.now)) / 1000));
      const h = Math.floor(sec / 3600), mm = Math.floor((sec % 3600) / 60), ss = sec % 60;
      const left = h ? `${h}시간 ${String(mm).padStart(2, "0")}분` : `${mm}분 ${String(ss).padStart(2, "0")}초`;
      ph.innerHTML = "";
      ph.append(document.createTextNode(s.phase_label));
      const c = document.createElement("span"); c.className = "countdown"; c.textContent = `개장까지 ${left}`;
      ph.append(c);
    } else {
      // 장 마감 1시간 전부터 남은 시간 (10분 안쪽은 초까지)
      const sec = s.close_at && s.now ? Math.round((Date.parse(s.close_at) - Date.parse(s.now)) / 1000) : -1;
      const near = ["OPENING", "TRADING", "NO_NEW_ENTRY", "LIQUIDATION", "CLOSING_AUCTION"].includes(s.phase) && sec > 0 && sec <= 3600;
      if (near) {
        const mm = Math.floor(sec / 60), ss = sec % 60;
        ph.innerHTML = "";
        ph.append(document.createTextNode(s.phase_label));
        const c = document.createElement("span"); c.className = "countdown close";
        c.textContent = `마감까지 ${sec < 600 ? `${mm}분 ${String(ss).padStart(2, "0")}초` : `${mm}분`}`;
        ph.append(c);
      } else ph.textContent = s.phase_label;
    }
    S.mode = gmode;
    const live = ["PREOPEN", "OPENING", "TRADING", "NO_NEW_ENTRY", "LIQUIDATION", "CLOSING_AUCTION"].includes(s.phase);
    const rg = $("#regime");
    let rgText, rgCls;
    if (!s.regime.enabled) { rgText = "시장 필터 꺼짐"; rgCls = "chip regime"; }
    else if (s.regime.locked) {
      const iv = s.regime.inverse;
      const tail = !iv ? s.regime.reason
        : iv.held.length ? `인버스 보유 중`
        : iv.mode === "hold" && iv.wait_s > 0 ? `${Math.ceil(iv.wait_s / 60)}분 뒤 인버스` : "인버스 대기";
      // 이유는 왼쪽 알림과 마우스를 올렸을 때 보이므로 칩은 짧게 (길면 잘림)
      rgText = iv && iv.held.length ? "매수 잠금 · 인버스 보유" : "매수 잠금"; rgCls = "chip regime rlock";
      void tail;
    }
    else if (!live || !s.regime.indices.some((i) => i.price > 0)) { rgText = "시장 필터 대기"; rgCls = "chip regime"; }
    else { rgText = "시장 정상 · 매수 가능"; rgCls = "chip regime ok"; }
    if (rg.textContent !== rgText) rg.textContent = rgText;
    if (rg.className !== rgCls) rg.className = rgCls;
    const ivn = s.regime.inverse && s.regime.inverse.names.join(", ");
    rg.title = s.regime.locked
      ? `신규 매수 잠금: ${s.regime.reason}` + (s.regime.inverse ? ` (${(s.regime.inverse.held || []).length ? "인버스 보유 중" : "인버스 대기"})` : "")
        + `\n지수가 회복하면 자동으로 풀립니다`
        + (ivn ? `\n\n하락장 대응: 잠금이 ${s.regime.inverse.wait_min}분 넘게 이어지면 ${ivn}를 사서 잠금 동안 보유하고, 시장이 회복되면 정리합니다` : "")
        + (s.regime.inverse?.guard ? `\n지금은 멈춤: ${s.regime.inverse.guard}` : "")
      : "지수가 급락하거나 5분봉 20이평 아래에 오래 머물면 신규 매수를 멈춥니다"
        + (s.regime.inverse?.guard ? `\n인버스 실거래 멈춤: ${s.regime.inverse.guard}` : "");
    // 지수 카드는 그 시장 실거래 엔진 것 하나로 (페이퍼·후보·동전주 화면에서도 같은 숫자, 바꿔도 다시 불러오지 않음)
    const ixBase = S.market.replace(/_N$/, "");
    const ixSrc = (S.states[ixBase] && S.states[ixBase].regime) || s.regime;
    renderIndices(ixSrc, s);
    const c = $("#conn");
    const t = s.toss || { state: "demo", label: "데모" };
    const st = t.state === "ok" ? "ok" : t.state === "ws" ? (live ? "bad" : "idle")
      : ["ip", "auth", "nokey"].includes(t.state) ? "err" : "idle";
    c.className = "conn " + st;
    $("#connText").textContent = t.label;
    c.title = `토스 Open API: ${t.label}` + (t.state === "ok" && s.conn.subscribed ? ` · 실시간 시세 ${s.conn.subscribed}종목` : "")
      + (s.conn.last_error ? `\n최근 오류: ${s.conn.last_error}` : "");
    if (s.fx_krw) S.fx = s.fx_krw;
    S.halted = S.halted || {};
    const key = sk(s);
    if (!(S.pendingRunUntil > Date.now())) S.halted[key] = s.risk.manual_pause;
    const halted = !!S.halted[key];
    const mk = mkName(key);
    const hb = $("#btnHalt");
    hb.classList.toggle("running", !halted);
    hb.setAttribute("aria-pressed", String(halted));
    // 버튼은 이 탭 시장 것만: 다른 시장 상태·모드는 위쪽 탭에 이미 보인다
    $("#runLabel").textContent = "자동매매";
    $("#runSub").textContent = s.variant === "penny" ? (s.mode === "live" ? "동전주 실거래 · 항상 켜짐" : "동전주 가상 · 항상 켜짐")
      : s.shadow ? "페이퍼 · 항상 켜짐" : s.risk.live_lock ? `${mk} ${halted ? "꺼짐" : "켜짐"} · 실거래 잠금` : halted ? `${mk} 꺼짐` : `${mk} 켜짐`;
    $("#runSub").hidden = !$("#runSub").textContent;
    hb.classList.toggle("always", !!s.shadow);
    hb.disabled = !!s.shadow;
    hb.title = s.variant === "penny" ? "동전주 탭은 항상 자동 매매입니다. 가상 매매로 검증을 넘으면 저절로 실거래로 올라갑니다"
      : s.shadow ? "페이퍼는 알고리즘 개선용 기록을 위해 항상 자동 매매로 돌아갑니다"
      : halted ? `${mk} 자동 매매 시작 (다른 시장은 그 탭에서 따로 켭니다)` : `${mk} 자동 매매 정지: 신규 매수 중단, 보유 종목은 손절·익절대로 계속 관리`;
    const held = s.shadow ? (s.positions || []).length
      : Object.values(S.states || {}).reduce((a, st) => a + ((st && st.positions) || []).length, 0) || (s.positions || []).length;
    $("#closeSub").textContent = held ? `보유 ${held}종목 시장가로` : "보유 없음";
    $("#btnClose").disabled = !held;
    $("#btnClose").classList.toggle("has", !!held);
    const au = $("#auto");
    if (s.auto) {
      // 지금 쓰는 전략은 항상 보여주고, 다음 거래일 전략 계산은 진행 상황만 짧게 덧붙인다
      let prog = "";
      if (s.auto.tuning) {
        const st = s.auto.status || "";
        const m = st.match(/(\d+)\/(\d+)/);
        prog = s.auto.exploring ? (m ? ` · 조합 탐색 ${m[1]}/${m[2]}` : " · 조합 탐색 준비 중")
          : m ? ` · 계산 ${m[1]}/${m[2]}${s.auto.eta_s ? ` · ${etaText(s.auto.eta_s)}` : ""}` : st.includes("시세") ? " · 다음 전략용 시세 받는 중" : " · 다음 전략 계산 중";
      }
      au.textContent = (s.auto.trade ? `전략: ${s.auto.label}` : "전략: 오늘은 관망") + prog;
      const dc = s.auto.doctor;
      const q = s.auto.queue || {};
      const qtxt = q.now || (q.wait || []).length ? `\n\nPC 계산 순서 (한 번에 하나씩)\n지금: ${q.now || "없음"}${(q.wait || []).length ? `\n다음: ${q.wait.join(" → ")}` : ""}` : "";
      au.title = (s.auto.status || "봇이 최근 성적으로 고른 오늘의 전략") + qtxt + (s.auto.compare ? `\n\n실제 vs 리플레이\n${s.auto.compare}` : "")
        + (dc && dc.verdict ? `\n\n자동 진단: ${dc.verdict}\n${dc.text}\n→ ${dc.action}` : "");
      au.classList.toggle("warn", !!(dc && ["신호를 놓침", "체결 차이", "시장 국면"].includes(dc.verdict)));
      au.classList.toggle("busy", !!s.auto.tuning);
    }
    const notes = [];
    // 12-09: 동전주 탭 상태 문구를 안내 줄에 늘 띄우면 탭에 들어올 때마다 줄이 생겨 화면이 37px 밀렸다 → 위쪽 '가상 매매' 표시로
    const dc0 = s.auto && s.auto.doctor;
    if (dc0 && ["신호를 놓침", "체결 차이", "시장 국면"].includes(dc0.verdict)) notes.push(`자동 진단: ${dc0.verdict} → ${dc0.action}`);
    if (s.status) notes.push(s.status);
    if (s.risk.auto_hold) notes.push(s.risk.auto_hold);
    if (s.risk.safe_mode) notes.push(`안전 모드: ${s.risk.safe_mode}. 잔고가 다시 맞으면 자동으로 풀립니다.`);
    if (s.risk.event_factor < 1 && s.risk.event_reason) notes.push(`경제 일정: 지금 매수 수량 절반 (${s.risk.event_reason})`);
    if (s.risk.vol_factor < 1 && s.risk.vol_reason) notes.push(`변동성 큰 동안 매수 수량 절반: ${s.risk.vol_reason}`);
    if (s.guard && s.guard.level === 1) notes.push(`실거래 안전장치: 수량 절반 (${s.guard.text}). 차이가 0.5%p 안으로 돌아오면 원래대로.`);
    if (s.risk.paused) notes.push(`신규 진입 일시 중단: ${s.risk.pause_reason}`);
    if (s.risk.slow_reason) notes.push(s.risk.slow_reason);
    renderCapTip(s);
    renderSit(s);
    const n = $("#notice");
    n.classList.toggle("show", notes.length > 0);
    if (notes.length) { const nt = notes.join("  ·  "); if ($("#noticeText").textContent !== nt) $("#noticeText").textContent = nt; }
  }

  // ------------------------------------------------------------ 숫자 바뀜 강조 · 부드러운 숫자
  function bumpText(el, text) {
    if (!el || el.textContent === text) return;
    const had = el.textContent && el.textContent !== "-";
    el.textContent = text;
    if (had && performance.now() > (S.noBumpUntil || 0)) { el.classList.remove("bump"); void el.offsetWidth; el.classList.add("bump"); }
  }
  const etaText = (sec) => { const m = Math.round((sec || 0) / 60); return !sec ? "" : m < 1 ? "곧 끝" : m >= 60 ? `약 ${Math.floor(m / 60)}시간 ${String(m % 60).padStart(2, "0")}분 남음` : `약 ${m}분 남음`; };
  const reduceMotion = () => window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  function tweenNumber(el, to, fmt, dur = 650) {
    const from = el.dataset.v === "" || el.dataset.v == null ? NaN : Number(el.dataset.v);
    el.dataset.v = to;
    if (el._raf) cancelAnimationFrame(el._raf);
    if (from === to && el.textContent) return;
    if (!isFinite(from)) {                     // 처음 보일 때: 앞 자리는 두고 살짝 굴러 올라오게
      if (reduceMotion()) { el.textContent = fmt(to); return; }
      return tweenFrom(el, to * 0.985, to, fmt, 900);
    }
    if (reduceMotion()) { el.textContent = fmt(to); return; }
    tweenFrom(el, from, to, fmt, dur);
  }
  function tweenFrom(el, from, to, fmt, dur) {
    const t0 = performance.now();
    const step = (t) => {
      const k = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - k, 3);
      el.textContent = fmt(from + (to - from) * e);
      if (k < 1) el._raf = requestAnimationFrame(step);
    };
    el._raf = requestAnimationFrame(step);
  }

  // ------------------------------------------------------------ 지수 카드 (국내: 코스피·코스닥 / 미국: S&P 500·나스닥 100 ETF)
  function renderIndices(reg) {
    const box = $("#idx");
    const cards = (reg && reg.cards) || [];
    cards.forEach((c, i) => {
      let el = box.children[i];
      if (!el || el.dataset.sym !== c.symbol) {
        const n = document.createElement("div");
        n.className = "ix ix-enter"; n.dataset.sym = c.symbol;
        n.style.animationDelay = (i * 70) + "ms";
        n.innerHTML = `<div class="ix-txt"><div class="ix-head"><span class="ix-name"></span><span class="ix-tag"></span></div>
          <div class="ix-val"></div><div class="ix-chg"><span class="tri">▲</span><span class="df"></span><span class="pc"></span></div></div>
          <div class="ix-chart"><svg class="ix-spark" viewBox="0 0 100 40" preserveAspectRatio="none" aria-hidden="true">
            <path class="area"/><path class="base"/><path class="line" pathLength="1"/></svg><i class="ix-dot"></i></div>`;
        if (el) box.replaceChild(n, el); else box.appendChild(n);
        el = n;
      }
      fillIndex(el, c);
    });
    while (box.children.length > cards.length) box.lastChild.remove();
  }
  function fillIndex(el, c) {
    const usd = c.etf;
    const fmtP = (v) => (usd ? "$" : "") + Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    el.querySelector(".ix-name").textContent = c.name;
    const tag = el.querySelector(".ix-tag");
    const tagHtml = c.live ? `<i class="live-dot"></i>${usd ? `${c.symbol} ETF · ` : ""}실시간`
      : c.day ? `${usd ? c.symbol + " ETF · " : ""}${c.day.slice(5).replace("-", "/")} 종가` : (usd ? `${c.symbol} ETF` : "");
    if (tag.innerHTML !== tagHtml) tag.innerHTML = tagHtml;
    el.title = usd ? `${c.name} 지수를 따라가는 ${c.symbol} ETF 가격 (토스 API 에 미국 지수 시세가 없어 ETF 로 대신 표시)` : `${c.name} 지수`;
    const val = el.querySelector(".ix-val");
    el.classList.toggle("loading", c.price == null);
    if (c.price == null) {
      val.textContent = "불러오는 중"; val.dataset.v = "";
      if (!el.querySelector(".ix-skel")) el.insertAdjacentHTML("beforeend", '<i class="ix-skel"></i>');
    } else {
      const sk = el.querySelector(".ix-skel"); if (sk) sk.remove();
      const prev = Number(val.dataset.v);
      tweenNumber(val, c.price, fmtP);
      if (isFinite(prev) && prev && prev !== c.price && !reduceMotion()) {
        val.classList.remove("tick-up", "tick-down"); void val.offsetWidth;
        val.classList.add(c.price > prev ? "tick-up" : "tick-down");
        clearTimeout(val._tk); val._tk = setTimeout(() => val.classList.remove("tick-up", "tick-down"), 220);
      }
    }
    const ch = el.querySelector(".ix-chg");
    const dir = c.chg == null ? "" : c.chg > 0 ? "up" : c.chg < 0 ? "down" : "";
    ch.className = "ix-chg " + dir;
    el.classList.toggle("up", dir === "up"); el.classList.toggle("down", dir === "down");
    ch.querySelector(".tri").style.visibility = dir ? "visible" : "hidden";
    ch.querySelector(".df").textContent = c.diff == null ? "-" : (usd ? "$" : "") + Math.abs(c.diff).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    ch.querySelector(".pc").textContent = c.chg == null ? "-" : pct(c.chg);
    drawSpark(el.querySelector(".ix-spark"), c.spark || [], c.prev);
  }
  function drawSpark(svg, pts, prev) {
    const W = 100, H = 40, P = 4;
    const line = svg.querySelector(".line"), area = svg.querySelector(".area"), base = svg.querySelector(".base");
    const dot = svg.parentNode.querySelector(".ix-dot");
    if (pts.length < 2) {
      line.removeAttribute("d"); area.removeAttribute("d"); dot.hidden = true;
      base.setAttribute("d", `M0 ${H / 2} L${W} ${H / 2}`); svg._n = 0; return;
    }
    const vals = prev ? pts.concat([prev]) : pts;
    let lo = Math.min(...vals), hi = Math.max(...vals);
    if (hi - lo < 1e-9) { hi += 1; lo -= 1; }
    const y = (v) => (P + (H - 2 * P) * (1 - (v - lo) / (hi - lo))).toFixed(2);
    const x = (i) => ((i / (pts.length - 1)) * W).toFixed(2);
    const d = pts.map((v, i) => `${i ? "L" : "M"}${x(i)} ${y(v)}`).join(" ");
    const first = !svg._n;
    line.setAttribute("d", d);
    area.setAttribute("d", `${d} L${W} ${H} L0 ${H} Z`);
    base.setAttribute("d", prev ? `M0 ${y(prev)} L${W} ${y(prev)}` : "");
    dot.hidden = false;
    dot.style.top = (Number(y(pts[pts.length - 1])) / H * 100) + "%";
    if (first) { svg.classList.remove("draw"); void svg.getBoundingClientRect(); svg.classList.add("draw"); }
    svg._n = pts.length;
  }

  // ------------------------------------------------------------ 지금 상황 (한 줄 요약 + 보유·매수 대기·관망·제외)
  // 한 줄 요약은 항상 보이고, 누르면 종목별 내역이 화면 위에 펼쳐진다 (아래 감시 종목·차트 크기는 그대로)
  let sitOpen = false;
  function sitToggle(open) {
    sitOpen = open;
    $("#sit").classList.toggle("closed", !open);
    $("#sitBar").setAttribute("aria-expanded", String(open));
    $("#sitMore").textContent = open ? "닫기" : "종목별 보기";
  }
  sitToggle(false);
  $("#sitBar").addEventListener("click", () => sitToggle(!sitOpen));
  document.addEventListener("click", (e) => { if (sitOpen && !$("#sit").contains(e.target)) sitToggle(false); });
  document.addEventListener("keydown", (e) => { if (sitOpen && e.key === "Escape") sitToggle(false); });
  function sitList(ul, items, sub) {
    const key = JSON.stringify(items.map((i) => [i.symbol, sub(i)]));
    if (ul.dataset.k === key) return;
    ul.dataset.k = key;
    ul.innerHTML = items.length ? "" : '<li class="none">없음</li>';
    items.slice(0, 8).forEach((i) => {
      const li = document.createElement("li");
      li.innerHTML = `<button type="button"><b>${escapeHtml(i.name)}</b><small>${escapeHtml(sub(i))}</small></button>`;
      li.querySelector("button").addEventListener("click", (e) => { e.stopPropagation(); select(i.symbol); });
      ul.appendChild(li);
    });
    if (items.length > 8) ul.insertAdjacentHTML("beforeend", `<li class="none">외 ${items.length - 8}종목</li>`);
  }
  // 수급: 외국인+기관 순매수(장중 잠정), 프로그램 순매수. 단위 주 → 만주
  function flowTxt(f) {
    if (!f || (f.fi == null && f.program == null)) return "";
    const q = (v) => (v > 0 ? "+" : v < 0 ? "−" : "") + (Math.abs(v) >= 10000 ? (Math.abs(v) / 10000).toFixed(1) + "만" : Math.round(Math.abs(v)).toLocaleString("ko-KR")) + "주";
    const parts = [];
    if (f.foreigner != null || f.institution != null) parts.push(`외인·기관 ${q(f.fi || 0)}`);
    if (f.program != null) parts.push(`프로그램 ${q(f.program)}`);
    return parts.join(" · ");
  }
  function renderSit(s) {
    const t = s.sit;
    if (!t) return;
    renderStory(t.story);
    if ($("#sitHead").textContent !== t.head) bumpText($("#sitHead"), t.head);
    $("#sitDot").className = "sit-dot " + t.tone;
    $("#sitMk").textContent = `${t.market.text} · ${t.market.locked ? "매수 잠금" : "시장 정상"}`;
    $("#sitMk").className = "sit-mk" + (t.market.locked ? " warn" : "");
    const g = t.groups, nOut = Object.values(g.out).reduce((a, l) => a + l.length, 0);
    const chips = [["보유", g.held.length, "held"], ["매수 대기", g.ready.length, "ready"], ["관망", g.wait.length, "wait"], ["제외", nOut, "out"]];
    const ck = JSON.stringify(chips);
    if ($("#sitChips").dataset.k !== ck) {
      $("#sitChips").dataset.k = ck;
      $("#sitChips").innerHTML = chips.map(([l, n, c]) => `<span class="sc ${c}${n ? "" : " zero"}">${l} <b>${n}</b></span>`).join("");
    }
    sitList($("#sitHeld"), g.held, (i) => pct(i.pnl_pct || 0, 2));
    sitList($("#sitReady"), g.ready, (i) => [i.why.replace("돌파 대기 · ", ""), flowTxt(i.flow)].filter(Boolean).join(" · "));
    sitList($("#sitWait"), g.wait, (i) => [i.why, flowTxt(i.flow)].filter(Boolean).join(" · "));
    const outs = Object.entries(g.out).flatMap(([why, l]) => l.map((i) => ({ ...i, why })));
    sitList($("#sitOut"), outs, (i) => i.why);
    $("#sitTodo").textContent = t.todo;
    const td = t.today;
    $("#sitToday").textContent = `오늘 진입 ${td.entries}회 · 청산 ${td.trades}건` + (td.near ? ` · 아깝게 놓친 신호 ${td.near}건` : "");
  }

  // ------------------------------------------------------------ 운용 금액 조정 제안 (운용 금액 아래 알림)
  let ctArm = null;
  const ctKey = (s, a) => `${s.market}:${a.kind}:${a.to}`;
  function renderCapTip(s) {
    let a = s.cap_advice;
    const box = $("#capTip");
    // 후보 수가 기준선 근처에서 오르내리면 알림이 깜빡이지 않게 2분 동안 유지 (운용 금액이 바뀌면 바로 갱신)
    const capNow = s.risk && (s.risk.capital_set != null ? s.risk.capital_set : s.risk.capital);
    if (a) S.ctLast = { a, m: s.market, cap: capNow, until: Date.now() + 120e3 };
    else if (S.ctLast && S.ctLast.m === s.market && S.ctLast.cap === capNow && S.ctLast.until > Date.now()) a = S.ctLast.a;
    const hidden = !a || (S.ctHide || {})[ctKey(s, a)] > Date.now();
    if (hidden) { if (!box.hidden) { box.classList.remove("in"); setTimeout(() => { box.hidden = true; }, 250); } return; }
    box.dataset.k = ctKey(s, a);
    box.className = "cap-tip " + a.kind + (box.hidden ? "" : " in");
    if ($("#ctTitle").textContent !== a.title) $("#ctTitle").textContent = a.title;
    $("#ctWhy").textContent = a.why;
    const ap = $("#ctApply");
    ap.hidden = a.to == null;
    if (!ctArm) ap.textContent = "적용";
    if (box.hidden) { box.hidden = false; requestAnimationFrame(() => box.classList.add("in")); }
  }
  $("#ctApply").addEventListener("click", async () => {
    const s = S.snap, a = s && (s.cap_advice || (S.ctLast && S.ctLast.m === s.market ? S.ctLast.a : null)), b = $("#ctApply");
    if (!a || a.to == null) return;
    if (!ctArm) { b.textContent = s.mode === "live" ? "한 번 더 누르면 적용" : "한 번 더"; ctArm = setTimeout(() => { ctArm = null; b.textContent = "적용"; }, 5000); return; }
    clearTimeout(ctArm); ctArm = null; b.disabled = true;
    const r = await api("set_capital", a.to).catch(() => ({ ok: false, msg: "연결 오류" }));
    b.disabled = false;
    if (r.ok) { b.textContent = "적용했습니다"; S.ctHide = { ...(S.ctHide || {}), [ctKey(s, a)]: Date.now() + 60e3 }; }
    else { $("#ctWhy").textContent = r.msg || "적용하지 못했습니다"; b.textContent = "적용"; }
  });
  $("#ctX").addEventListener("click", () => {
    const s = S.snap, a = s && (s.cap_advice || (S.ctLast && S.ctLast.m === s.market ? S.ctLast.a : null));
    if (a) S.ctHide = { ...(S.ctHide || {}), [ctKey(s, a)]: Date.now() + 12 * 3600e3 };
    $("#capTip").classList.remove("in"); setTimeout(() => { $("#capTip").hidden = true; }, 250);
  });

  // ------------------------------------------------------------ 손익 런웨이
  function renderRunway(r, phase) {
    const pnl = r.pnl, lim = r.loss_limit;
    const el = $("#pnlNum");
    rollNumber(el, signed(pnl));
    el.className = "pnl-num " + cls(Math.round(pnl));
    $("#pnlPct").textContent = pct(r.pnl_pct);
    $("#pnlPct").className = cls(r.pnl_pct);
    $("#realized").textContent = signed(r.realized);
    $("#unrealized").textContent = signed(r.unrealized);
    $("#pnlKrw").hidden = true; $("#pnlKrwSep").hidden = true;            // 작은 글씨 대신 큰 줄로
    krwLine($("#pnlKrwBig"), pnl, true, cls(Math.round(pnl * (S.fx || 1))));
    S.capital = r.capital;
    const set = r.capital_set != null ? r.capital_set : r.capital;
    bumpText($("#capBtn"), (r.capital_max || r.capital_auto ? "자동 · " : "") + money(set));
    const capped = r.capital < set - 1e-6;
    const tr = r.tier, trTxt = tr ? `${tr.max_positions}종목 · 종목당 ${Math.round(tr.weight * 100)}%` : "";
    // 페이퍼: 운용 금액 하나로 합친다 (가상 계좌라 '주문가능'이 따로 없음). 보유 중이면 남은 가상 현금만 덧붙임
    const sh = !!(S.snap && S.snap.shadow);
    const cash = sh && S.snap.account ? S.snap.account.buying_power : null;
    const held = sh && (S.snap.positions || []).length;
    $("#capSub").textContent = capped ? `주문가능 한도로 ${money(r.capital)}만 사용`
      : (r.capital_auto ? r.capital_auto + " · " : "") + trTxt + (held && cash != null ? ` · 현금 ${money(cash)}` : "");
    krwLine($("#capKrw"), set);
    $("#capSub").title = tr ? `운용 금액에 맞춰 자동으로 정합니다: 최대 ${tr.max_positions}종목, 한 종목에 최대 ${Math.round(tr.weight * 100)}%, 한 번 손절 시 손실 한도 ${(tr.risk * 100).toFixed(1)}%` : "";
    $("#capSub").className = capped ? "warn" : "";
    const left = lim, right = Math.max(-lim, pnl * 1.12);
    const span = right - left || 1;
    const x = (v) => Math.min(100, Math.max(0, ((v - left) / span) * 100));
    const zx = x(0), px = x(pnl);
    $(".track-zero").style.left = zx + "%";
    $(".zero-label").style.left = zx + "%";
    $(".track-danger").style.width = x(lim * 0.75) + "%";
    const f = $("#trackFill");
    f.style.left = Math.min(zx, px) + "%"; f.style.width = Math.abs(px - zx) + "%";
    f.style.background = pnl >= 0 ? "var(--up)" : "var(--down)";
    const mk = $("#trackMarker");
    mk.style.left = px + "%"; mk.className = "track-marker " + cls(pnl);
    $("#track").classList.toggle("near", pnl <= lim * 0.6);
    $("#killLabel").textContent = `일일 손실 한도 ${pct(r.loss_limit_pct, 1)} · ${signed(lim)}`;
    $("#gainLabel").textContent = signed(right);
    const dist = pnl - lim;
    // 장이 끝나면 '한도까지 남은 돈' 대신 오늘 결과를 보여 준다 (한도는 다음 장에 새로 시작)
    const closed = phase === "AFTER" || phase === "CLOSED";
    $("#runway").classList.toggle("closed", closed);
    $("#trackNote").textContent = closed
      ? `${phase === "AFTER" ? "장 마감" : "장 시작 전"} · 오늘 손익 ${signed(pnl)}${r.kill.active ? " · 손실 한도에 닿았던 날" : ""} · 손실 한도는 다음 장에 새로 시작`
      : r.kill.active ? `손실 한도 도달 · ${r.kill.reason}`
      : `손실 한도까지 ${money(dist)} 남음 · 보유 ${r.positions}/${r.max_positions}종목`;
  }

  // ------------------------------------------------------------ 감시 종목
  function renderNear(n) {
    const by = (n && n.by) || {}, tot = Object.values(by).reduce((a, b) => a + b, 0);
    $("#near").hidden = !tot;
    if (!tot) return;
    const parts = Object.entries(by).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${(n.ko || {})[k] || k} ${v}`);
    const last = (n.last || [])[0];
    const txt = `오늘 ${tot}건 · ${parts.join(" · ")}` + (last ? ` · 최근 ${last.t.slice(11, 16)} ${last.name} (${last.ko})` : "");
    if ($("#nearText").textContent !== txt) bumpText($("#nearText"), txt);
  }
  function renderWatch(list, at) {
    const box = $("#watch");
    $("#watchCount").textContent = at ? `${list.length}종목 · ${at.slice(5, 10).replace("-", "/")} ${at.slice(11, 16)} 기준` : `${list.length}종목`;
    box.classList.toggle("stale", !!at);
    const seen = new Set();
    list.sort((a, b) => (b.held - a.held) || (!!a.block - !!b.block) || (b.score - a.score));
    // FLIP: 순서가 바뀌는 행은 원래 자리에서 새 자리로 미끄러지게
    const before = new Map();
    if (!reduceMotion() && S.watchSeeded) for (const [sym, row] of S.rows) before.set(sym, row.getBoundingClientRect().top);
    const bulk = !S.watchSeeded;          // 처음 그리거나 시장을 바꾼 직후: 위에서부터 차례로 등장
    let added = 0;
    list.forEach((w, i) => {
      seen.add(w.symbol);
      let row = S.rows.get(w.symbol);
      if (!row) {
        row = document.createElement("div");
        row.className = "row enter"; row.tabIndex = 0; row.dataset.sym = w.symbol;
        row.style.animationDelay = bulk ? Math.min(i, 14) * 28 + "ms" : (added++ * 40) + "ms";
        row.addEventListener("animationend", (e) => { if (e.animationName === "rowIn") { row.classList.remove("enter"); row.style.animationDelay = ""; } });
        // 처음 그릴 때가 아니라 장중에 새로 들어온 종목이면 잠깐 강조했다가 서서히 사라지게
        if (S.watchSeeded && !at) { row.classList.add("fresh"); setTimeout(() => row.classList.remove("fresh"), 6000); }
        row.innerHTML = `<span class="nm"><b><span class="t"></span><span class="held-tag" hidden>보유</span><span class="mat" hidden></span><i class="en"></i></b><small></small></span><span class="px"></span><span class="chg"></span><span class="rv"></span>`;
        row.addEventListener("click", () => select(w.symbol));
        row.addEventListener("keydown", (e) => { if (e.key === "Enter") select(w.symbol); });
        S.rows.set(w.symbol, row);
      }
      // 사라지는 중인 행은 건너뛰고 자리 맞추기
      let at_ = [...box.children].filter((r) => !r.classList.contains("leaving"))[i];
      if (at_ !== row) box.insertBefore(row, at_ || null);
      const en = w.en || (isUSD() ? w.symbol : "");
      const t = row.querySelector(".t"); if (t.textContent !== w.name) t.textContent = w.name;
      row.querySelector(".held-tag").hidden = !w.held;
      const ei = row.querySelector(".en"); if (ei.textContent !== en) { ei.textContent = en; ei.title = en; }
      const sm = row.querySelector("small");
      const smt = w.block ? w.block : w.wait ? w.wait : `VWAP ${won(w.vwap)} ${w.price >= (w.vwap || 0) ? "위" : "아래"}`;
      if (sm.textContent !== smt) sm.textContent = smt;
      sm.className = w.block ? "" : w.wait && !w.wait.startsWith("돌파 대기") ? "soft" : "ready";
      const ft = flowTxt(w.flow);
      // 재료 (Claude 판단): 호재·악재·주의만 작게, 자세한 건 마우스를 올리면
      const mt = row.querySelector(".mat"), m = w.mat;
      const show = !!(m && (m.risk || m.label === "호재" || m.label === "악재"));
      mt.hidden = !show;
      if (show) {
        mt.textContent = m.risk ? "주의" : m.label;
        mt.className = "mat " + (m.risk ? "risk" : m.label === "호재" ? "good" : "bad");
      }
      const mtt = m ? `재료 ${m.label || "판단 전"}${m.risk ? " · 주의" : ""}${m.summary ? ": " + m.summary : ""}${m.why ? "\n" + m.why : ""}\n`
        + (m.items || []).map((x) => `· [${x.src}] ${x.title}`).join("\n") : "";
      row.title = [ft ? `오늘 수급 (장중 잠정): ${ft}` : "", mtt].filter(Boolean).join("\n\n");
      sm.title = !w.wait ? "" : w.wait.startsWith("변동폭") ? "1분 평균 변동폭이 사고팔 때 드는 비용(수수료·세금)의 2배보다 작아 돌파가 나와도 사지 않습니다"
        : w.wait.startsWith("VWAP 과열") ? "가격이 VWAP(오늘 평균 체결가)보다 너무 높아 추격 매수하지 않습니다. 눌렸다가 다시 오를 때를 기다립니다"
        : "직전 5개 1분봉 고점을 거래량이 크게 늘면서 넘는 양봉이 나오면 삽니다";
      setPrice(row, w.price);
      const ch = row.querySelector(".chg");
      ch.textContent = pct(w.change, 1); ch.className = "chg " + cls(w.change);
      const rv = row.querySelector(".rv");
      rv.textContent = w.rvol ? w.rvol.toFixed(1) : "-"; rv.className = "rv" + (w.rvol >= 3 ? " hot" : "");
      row.classList.toggle("sel", S.selected === w.symbol);
    });
    for (const [sym, row] of S.rows) {
      if (seen.has(sym)) continue;
      S.rows.delete(sym);
      if (reduceMotion() || !row.animate) { row.remove(); continue; }
      row.classList.add("leaving");
      const h = row.offsetHeight;
      const a = row.animate([{ opacity: 1, height: h + "px" }, { opacity: 0, height: "0px", paddingTop: "0px", paddingBottom: "0px" }],
        { duration: 280, easing: "cubic-bezier(.2,.7,.1,1)" });
      a.onfinish = () => row.remove();
    }
    if (before.size) {
      for (const [sym, top] of before) {
        const row = S.rows.get(sym);
        if (!row || !row.isConnected) continue;
        const dy = top - row.getBoundingClientRect().top;
        if (Math.abs(dy) > 1 && Math.abs(dy) < 900 && row.animate)
          row.animate([{ transform: `translateY(${dy}px)` }, { transform: "none" }], { duration: 360, easing: "cubic-bezier(.2,.7,.1,1)" });
      }
    }
    if (list.length) S.watchSeeded = true;
    // 고른 종목이 감시 목록·보유에서 빠지면(장 전 목록 → 장중 목록) 첫 종목으로 바꾼다. 예전엔 빠진 종목 차트가 빈 채로 남았다
    const held = (S.snap?.positions || []).some((p) => p.symbol === S.selected) || (S.myOpen && S.myOpen === S.selected) || (S.anaSym && S.anaSym === S.selected);   // 내 주식·검색한 종목 차트는 유지
    if (list.length && (!S.selected || (!held && !list.some((w) => w.symbol === S.selected)))) select(list[0].symbol, true);
  }
  function setPrice(row, price) {
    const px = row.querySelector(".px");
    const prev = Number(px.dataset.v || 0);
    if (prev === price) return;
    px.dataset.v = price; px.textContent = won(price);
    const t = performance.now();
    if (prev && t - (Number(px.dataset.ft) || 0) > 650) {
      px.dataset.ft = t;
      px.classList.remove("flash-up", "flash-down"); void px.offsetWidth;
      px.classList.add(price > prev ? "flash-up" : "flash-down");
    }
  }
  function onTicks(batch) {
    for (const [sym, price] of Object.entries(batch)) {
      const row = S.rows.get(sym);
      if (row) setPrice(row, price);
      if (sym === S.selected && S.lastBar && S.candle) {
        const b = S.lastBar;
        b.close = price; b.high = Math.max(b.high, price); b.low = Math.min(b.low, price);
        S.candle.update(b);
      }
    }
  }

  // ------------------------------------------------------------ 차트
  function initChart() {
    const el = $("#chart");
    const LW = window.LightweightCharts;
    if (!LW) return;
    S.chart = LW.createChart(el, {
      autoSize: true,
      layout: { background: { color: "#000" }, textColor: "#6b6b70", fontSize: 11,
                fontFamily: '"Pretendard Variable", Pretendard, sans-serif', attributionLogo: false },
      grid: { vertLines: { color: "rgba(255,255,255,.035)" }, horzLines: { color: "rgba(255,255,255,.035)" } },
      rightPriceScale: { borderColor: "rgba(255,255,255,.08)", scaleMargins: { top: .08, bottom: .12 } },
      timeScale: { borderColor: "rgba(255,255,255,.08)", timeVisible: true, secondsVisible: false, rightOffset: 4, barSpacing: 7 },
      crosshair: { mode: 0, vertLine: { color: "rgba(255,255,255,.25)", labelBackgroundColor: "#1a1a1a" },
                   horzLine: { color: "rgba(255,255,255,.25)", labelBackgroundColor: "#1a1a1a" } },
      localization: { priceFormatter: (p) => won(p) },
    });
    S.candle = S.chart.addCandlestickSeries({
      upColor: "#ff5c5c", downColor: "#4f8cff", borderVisible: false, wickUpColor: "#ff5c5c", wickDownColor: "#4f8cff",
      priceLineColor: "rgba(255,255,255,.35)",
    });
    S.vwap = S.chart.addLineSeries({ color: "rgba(214,214,214,.85)", lineWidth: 1, priceLineVisible: false,
                                     lastValueVisible: false, crosshairMarkerVisible: false });
    try { S.chart.timeScale().subscribeVisibleLogicalRangeChange(() => requestAnimationFrame(drawFills)); } catch (e) { /* 이전 버전 */ }
  }
  const OFF = () => (S.snap && S.snap.utc_offset != null ? S.snap.utc_offset : 9 * 3600);  // 차트는 시장 현지 시각
  // 봉 단위 (12-11 요청): 1분은 실시간 그대로, 나머지는 토스 1분봉을 묶거나 일봉
  const TF = { "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1d": 86400 };
  const TF_KO = { "1m": "1분봉", "3m": "3분봉", "5m": "5분봉", "15m": "15분봉", "30m": "30분봉", "60m": "60분봉", "1d": "일봉" };
  try { S.tf = localStorage.getItem("ui.tf") || "1m"; } catch (e) { S.tf = "1m"; }
  if (!TF[S.tf]) S.tf = "1m";
  // 실시간 1분봉 소식을 고른 봉 단위에 합친다 (1분이 아닐 때)
  function mergeMinute(p) {
    if (!S.candle || !S.lastBar || !p.bars?.length || S.tf === "1d") return;
    const m = p.bars[p.bars.length - 1], sec = TF[S.tf], off = OFF();
    const t = Math.floor((m.t + off) / sec) * sec;               // 화면 시각 (현지)
    const b = S.lastBar;
    if (t > b.time) S.lastBar = { time: t, open: m.o, high: m.h, low: m.l, close: m.c };
    else if (t === b.time) { b.high = Math.max(b.high, m.h); b.low = Math.min(b.low, m.l); b.close = m.c; }
    else return;
    S.candle.update(S.lastBar);
  }
  // 현재가 옆: 1틱(호가 단위)이 얼마인지 · 지금 1분봉이 닫히기까지 남은 시간 (12-09 요청)
  function chartTag() {
    const el = $("#chTag");
    if (!el) return;
    const b = S.lastBar;
    if (!S.candle || !S.chart || !b) { el.hidden = true; return; }
    const y = S.candle.priceToCoordinate(b.close);
    const now = Date.now() / 1000;
    const live = b.time - OFF() >= Math.floor(now / 60) * 60 - 60;      // 지금 만들어지는 봉이면 남은 시간
    const parts = [];
    if (S.tick) parts.push(`1틱 ${S.tickText || money(S.tick)}${b.close ? ` (${(S.tick / b.close * 100).toFixed(2)}%)` : ""}`);
    let w = 56;
    try { w = S.chart.priceScale("right").width(); } catch (e) { /* 이전 버전 */ }
    // 봉 마감까지 남은 시간: 현재가 가격표 바로 옆 같은 높이 (12-11 요청), 고른 봉 단위 기준
    const lf = $("#chLeft");
    const sec = TF[S.tf] || 60;
    const off = OFF();
    const cur = Math.floor((now + off) / sec) * sec - off;          // 지금 만들어지는 봉의 시작 (UTC)
    const liveTf = sec < 86400 && b.time - off >= cur - sec && S.mktOpen !== false;
    if (lf) {
      if (liveTf && y != null) {
        const left = Math.max(0, Math.ceil(cur + sec - now));
        const h = Math.floor(left / 3600), m = Math.floor((left % 3600) / 60), s2 = left % 60;
        lf.textContent = h ? `${h}:${String(m).padStart(2, "0")}:${String(s2).padStart(2, "0")}` : `${m}:${String(s2).padStart(2, "0")}`;
        lf.title = "이 봉이 닫히기까지";
        lf.style.right = `${w + 2}px`;
        lf.style.top = `${Math.round(y) - 9}px`;
        lf.hidden = false;
      } else lf.hidden = true;
    }
    if (y == null || !parts.length) { el.hidden = true; return; }
    el.textContent = parts.join(" · ");
    el.style.right = `${w + 4}px`;
    el.style.top = `${Math.round(y) - 30}px`;               // 현재가 선 위 (봉 마감 표시와 겹치지 않게)
    el.hidden = false;
  }
  setInterval(() => { chartTag(); drawFills(); }, 1000);
  // 봉 단위 고르기 (기억해 둠)
  (function initTf() {
    const seg = $("#tfSeg");
    if (!seg) return;
    const mark = () => seg.querySelectorAll("button").forEach((x) => { x.classList.toggle("on", x.dataset.tf === S.tf); x.setAttribute("aria-pressed", String(x.dataset.tf === S.tf)); });
    mark();
    seg.addEventListener("click", (ev) => {
      const b = ev.target.closest("button[data-tf]");
      if (!b || b.dataset.tf === S.tf) return;
      S.tf = b.dataset.tf;
      try { localStorage.setItem("ui.tf", S.tf); } catch (e) { /* 저장 못 해도 됨 */ }
      mark();
      if (S.selected) select(S.selected, true);
    });
    // 1분이 아닌 봉은 1분마다 다시 받아 맞춘다 (실시간 소식이 없는 종목도 갱신)
    setInterval(() => { if (S.selected && S.tf !== "1m" && !document.hidden) api("select", { symbol: S.selected, tf: S.tf }).then((r) => { if (r?.chart && r.chart.symbol === S.selected && S.tf !== "1m") setChart(r.chart); }); }, 60000);
  })();
  function setChart(p) {
    if (!S.candle || !p || p.symbol !== S.selected) return;
    const note = $("#chartNote");
    if (!p.bars.length) {
      // 첫 실행·장 전: 분봉이 아직 없으면 몇 번 다시 받아 본다 (빈 차트로 남지 않게)
      const tries = S.chartRetry && S.chartRetry.sym === p.symbol ? S.chartRetry.n : 0;
      note.hidden = false;
      note.textContent = tries < 3 ? "분봉을 불러오는 중" : "이 종목은 아직 분봉이 없습니다";
      if (tries < 3) {
        S.chartRetry = { sym: p.symbol, n: tries + 1 };
        setTimeout(() => { if (S.selected === p.symbol && !S.lastBar) select(p.symbol, true); }, 2500 * (tries + 1));
      }
    } else {
      note.hidden = true;
      S.chartRetry = null;
    }
    const bars = p.bars.map((b) => ({ time: b.t + OFF(), open: b.o, high: b.h, low: b.l, close: b.c }));
    S.candle.setData(bars);
    S.vwap.setData(S.tf === "1d" ? [] : p.bars.filter((b) => b.vw != null).map((b) => ({ time: b.t + OFF(), value: b.vw })));
    S.lastBar = bars.length ? { ...bars[bars.length - 1] } : null;
    S.tick = p.tick || null; S.tickText = p.tick_text || null;
    setMarks(p, bars);
    chartTag();
    if (S.fitFor !== p.symbol + S.tf) {
      S.fitFor = p.symbol + S.tf;
      const ts = S.chart.timeScale();
      ts.applyOptions({ barSpacing: bars.length < 60 ? 12 : 7 });
      ts.scrollToRealTime();
    }
    updatePriceLines();
  }
  // 오늘 이 종목의 매수(▲ 아래)·매도(▼ 위) 체결 위치와 거래 요약
  function setMarks(p, bars) {
    if (!S.candle.setMarkers) return;
    const times = new Set(bars.map((b) => b.time));
    // 12-11 요청: 체결가 자리에 작은 상자 (매수 빨간 B · 매도 파란 S), 자세한 내용은 마우스를 올리면
    const marks = (p.fills || []).map((f) => {
      const sec = TF[S.tf] || 60;
      let t = Math.floor((f.ts + OFF()) / sec) * sec;
      if (!times.has(t)) { const near = bars.filter((b) => b.time <= t).pop(); if (!near) return null; t = near.time; }
      const buy = f.side === "BUY";
      const who = f.mine ? "내 " : f.lane ? "추세 " : "봇 ";
      return { time: t, price: f.px, buy,
               title: `${who}${buy ? "매수" : "매도"} ${won(f.px)}${f.qty ? ` · ${Math.round(f.qty).toLocaleString()}주` : ""}` +
                 `${f.at ? ` · ${f.at}` : ""}${!buy && f.reason ? " · " + (REASON[f.reason] || f.reason) : ""}` };
    }).filter(Boolean).sort((a, b) => a.time - b.time);
    S.candle.setMarkers([]);
    S.fillMarks = marks;
    drawFills();
    const tr = p.trades || [];
    const net = tr.reduce((a, t) => a + (t.net || 0), 0);
    const el = $("#chartTrades");
    if (!el) return;
    if (!tr.length && !marks.length) { el.textContent = p.history ? "지난 장 1분봉" : ""; el.className = "muted"; return; }
    el.textContent = `오늘 이 종목 ${tr.length}회 · ${signed(net)}` + (p.history ? " · 지난 장 1분봉" : "");
    el.className = cls(net);
  }
  // 체결 상자 그리기: 차트를 옮기거나 확대하면 다시 자리 잡기
  function drawFills() {
    const host = $("#chart");
    if (!host || !S.chart || !S.candle) return;
    let layer = host.querySelector(".fills-layer");
    if (!layer) { layer = document.createElement("div"); layer.className = "fills-layer"; host.appendChild(layer); }
    const marks = S.fillMarks || [];
    while (layer.children.length > marks.length) layer.lastChild.remove();
    while (layer.children.length < marks.length) { const d = document.createElement("span"); d.className = "fx"; layer.appendChild(d); }
    let w = 56;
    try { w = S.chart.priceScale("right").width(); } catch (e) { /* 이전 버전 */ }
    const maxX = host.clientWidth - w - 6;
    const used = new Map();                                   // 같은 봉에 여러 번이면 옆으로 조금씩
    const ts = S.chart.timeScale();
    marks.forEach((m, i) => {
      const el = layer.children[i];
      const x = ts.timeToCoordinate(m.time), y = S.candle.priceToCoordinate(m.price);
      if (x == null || y == null || x < 0 || x > maxX) { el.hidden = true; return; }
      const k = `${m.time}`;
      const n = used.get(k) || 0; used.set(k, n + 1);
      el.hidden = false;
      el.textContent = m.buy ? "B" : "S";
      el.className = `fx ${m.buy ? "b" : "s"}`;
      el.title = m.title;
      el.style.left = `${Math.round(x - 7 + n * 15)}px`;
      el.style.top = `${Math.round(y - 8)}px`;
    });
  }
  function updatePriceLines() {
    if (!S.candle) return;
    S.lines.forEach((l) => S.candle.removePriceLine(l)); S.lines = [];
    const pos = (S.snap?.positions || []).find((p) => p.symbol === S.selected);
    const mine = (S.snap?.my?.rows || []).find((r) => r.symbol === S.selected);
    if (!pos && mine && mine.avg) {                   // 내 주식 평균단가: 연한 회색 점선 (12-11 요청)
      S.lines.push(S.candle.createPriceLine({ price: mine.avg, color: "rgba(200, 200, 205, .55)", lineWidth: 1, lineStyle: 1,
                                              axisLabelVisible: true, title: "내 평균" }));
    }
    if (!pos) return;
    S.lines.push(S.candle.createPriceLine({ price: pos.avg_price, color: "#bdbdbd", lineWidth: 1, lineStyle: 2, title: "평균" }));
    if (pos.stop_price) S.lines.push(S.candle.createPriceLine({ price: pos.stop_price, color: "#4f8cff", lineWidth: 1, lineStyle: 0, title: pos.trail_active ? "트레일" : "스톱" }));
  }
  async function select(sym, auto = false) {
    if (!auto) S.userPickAt = performance.now();
    S.selected = sym;
    for (const [s, row] of S.rows) row.classList.toggle("sel", s === sym);
    const w = (S.snap?.watch || []).find((x) => x.symbol === sym)
      || (S.snap?.positions || []).find((x) => x.symbol === sym)
      || (S.snap?.my?.rows || []).find((x) => x.symbol === sym);
    $("#chartTitle").textContent = `${w ? w.name : sym}${w && w.en ? " · " + w.en : ""} · ${TF_KO[S.tf]}`;
    if (S.fitFor !== sym && !reduceMotion()) { const ch = $("#chart"); ch.classList.add("swap"); void ch.offsetWidth; }
    const tf = S.tf;
    const res = await api("select", tf === "1m" ? sym : { symbol: sym, tf });
    requestAnimationFrame(() => $("#chart").classList.remove("swap"));
    if (res.ok === false && res.msg) toast(res.msg, true);
    if (res.chart && tf === S.tf) setChart(res.chart);
  }

  // ------------------------------------------------------------ 포지션
  function renderPositions(list, s) {
    const box = $("#positions");
    $("#posCount").textContent = `${list.length} / ${s.risk.max_positions}`;
    $("#posEmpty").hidden = list.length > 0 || box.querySelector(".card.leaving");
    const seen = new Set();
    for (const p of list) {
      seen.add(p.symbol);
      let c = S.cards.get(p.symbol);
      if (c && c.dataset.leaving) {          // 사라지던 카드에 같은 종목이 다시 오면 새로 만든다 (사라지던 건 그대로 정리)
        S.cards.delete(p.symbol); c = null;
      }
      if (!c) {
        // 12-11: 다른 화면에 갔다 오면 인버스가 2개 → 표에 없는 같은 종목 카드가 남아 있으면 지운다
        box.querySelectorAll(".card").forEach((x) => { if (x.dataset.sym === p.symbol && !x.dataset.leaving) x.remove(); });
        c = document.createElement("article");
        c.className = "card enter";
        c.dataset.sym = p.symbol;
        c.innerHTML = `<div class="in">
          <div class="card-top"><div class="nm"><b></b><small></small></div><div class="ret"><b></b><small></small></div></div>
          <div class="gauge"><div class="rail"></div><div class="seg"></div><div class="avg"></div><div class="stop"></div><div class="peak"></div><div class="now"></div></div>
          <div class="gauge-labels"><span class="gl-stop"></span><span class="gl-peak"></span></div>
          <div class="card-foot"><div class="tags"></div><span class="timer"><svg viewBox="0 0 20 20"><circle class="bg" cx="10" cy="10" r="8"/><circle class="fg" cx="10" cy="10" r="8" stroke-dasharray="50.27" stroke-dashoffset="0"/></svg><span class="tt"></span></span><button class="btn sm ghost">청산</button></div>
        </div><div class="stamp"></div>`;
        c.querySelector(".card-foot button").addEventListener("click", async (ev) => {   // 실거래 돈이 움직이니 두 번 눌러야 청산
          const b = ev.currentTarget;
          if (b.dataset.armed !== "1") {
            b.dataset.armed = "1"; b.textContent = "정말 청산?"; b.classList.add("danger");
            setTimeout(() => { if (b.isConnected) { b.dataset.armed = ""; b.textContent = "청산"; b.classList.remove("danger"); } }, 5000);
            return;
          }
          b.disabled = true; b.textContent = "청산 중…";
          const r = await api("close", p.symbol);
          if (r && r.ok === false) { toast(r.msg || "청산하지 못했습니다", true); b.disabled = false; b.textContent = "청산"; b.dataset.armed = ""; b.classList.remove("danger"); }
          else toast(`${p.name || p.symbol} 청산 주문을 냈습니다`);
        });
        c.querySelector(".nm").addEventListener("click", () => select(p.symbol));
        box.prepend(c);
        S.cards.set(p.symbol, c);
        // 새 포지션이 생기면, 사용자가 최근에 직접 고른 종목이 없을 때 차트를 그 종목으로 전환
        if (!S.userPickAt || performance.now() - S.userPickAt > 30000) select(p.symbol, true);
        requestAnimationFrame(() => requestAnimationFrame(() => c.classList.remove("enter")));
      }
      fillCard(c, p, s);
    }
    const mine = new Set(S.cards.values());          // 맵에 없는 카드(이전 화면에서 남은 것)는 바로 지운다
    box.querySelectorAll(".card").forEach((x) => { if (!mine.has(x) && !x.dataset.leaving) x.remove(); });
    for (const [sym, c] of S.cards) {
      if (seen.has(sym) || c.dataset.leaving) continue;
      const ex = S.lastExit[sym];
      c.querySelector(".stamp").innerHTML = ex ? `<span class="${cls(ex.ret)}">${REASON[ex.reason] || "청산"} ${pct(ex.ret)}</span>` : "청산 완료";
      c.classList.add("stamped");
      c.dataset.leaving = "1";
      setTimeout(() => c.classList.add("leaving"), 1500);
      // 2초 사이 화면을 비우고 같은 종목 카드를 새로 만들었으면, 그 새 카드는 지우지 않는다 (예전엔 맵에서 빠져 하나 더 생김)
      setTimeout(() => { c.remove(); if (S.cards.get(sym) === c) S.cards.delete(sym); $("#posEmpty").hidden = S.cards.size > 0; }, 2000);
    }
    updatePriceLines();
  }
  // 내 주식 (토스에서 직접 산 주식): 수익률 + 손절선 아래면 손절·보류 버튼
  function renderMy(my) {
    const box = $("#myBox");
    if (!box) return;
    const rows = (my && my.rows) || [];
    box.hidden = !my || (!rows.length && !(my.sold || []).length && !(my.hidden || []).length);
    if (box.hidden) return;
    $("#mySum").innerHTML = rows.length ? `<b class="${cls(my.pnl)}">${signed(my.pnl)}</b> <span class="${cls(my.pct)}">${pct(my.pct, 1)}</span>` : "";
    for (const [id, k] of [["#myStop", "stop_pct"], ["#myTp", "tp_pct"], ["#mySpike", "run_pct"]]) {
      const sel = $(id);
      if (sel && document.activeElement !== sel) sel.value = String(+my[k] || 0);
    }
    const key = JSON.stringify(rows.map((r) => [r.symbol, r.qty, Math.round(r.last * 100), r.below, r.asked, r.held_today,
      r.stop_pct, r.up, r.up_held, r.day_chg == null ? null : Math.round(r.day_chg * 1000),
      r.run_chg == null ? null : Math.round(r.run_chg * 1000), S.myOpen === r.symbol, r.sig && r.sig.verdict, r.last_buy, r.last_sell]));
    const list = $("#myList");
    if (list.dataset.key === key) return;
    list.dataset.key = key;
    list.innerHTML = rows.map((r) => {
      const sym = escapeHtml(r.symbol);
      const warn = r.below && !r.held_today;
      const hot = !r.below && r.up && !r.up_held && r.pct > 0;     // 손실 중이면 매도 권유 색을 쓰지 않음
      let acts = "", tag = "";
      if (warn) {
        acts = `<div class="my-act"><button class="btn sm danger" data-sell="${sym}">손절 ${r.qty.toLocaleString()}주</button><button class="btn sm ghost" data-hold="${sym}">오늘은 보류</button></div>`;
        tag = `<span class="my-tag bad">손절선 아래</span>`;
      } else if (hot) {
        acts = `<div class="my-act"><button class="btn sm good" data-sell="${sym}">전부 매도 ${r.qty.toLocaleString()}주</button>` +
          (r.qty >= 2 ? `<button class="btn sm ghost" data-sell="${sym}" data-frac="0.5">절반 매도</button>` : "") +
          `<button class="btn sm ghost" data-hold="${sym}" data-kind="up">계속 보유</button></div>`;
        tag = `<span class="my-tag good">${r.up === "tp" ? `익절 알림 +${Math.round(r.tp_pct * 100)}% 넘음` : `30분 급등 ${pct(r.run_chg, 1)} (기준 +${Math.round(r.run_pct * 100)}%)`} · 지금 팔면 약 ${signed(r.net_if_sold)}</span>`;
      } else if (r.sig && r.sig.verdict === "손절 신호") {
        acts = `<div class="my-act"><button class="btn sm danger" data-sell="${sym}">손절 ${r.qty.toLocaleString()}주</button><button class="btn sm ghost" data-hold="${sym}" data-kind="sig">오늘은 보류</button></div>`;
        tag = `<span class="my-tag bad">차트 손절 신호 · ${escapeHtml(r.sig.why || "")}</span>`;
      } else if (r.below && r.held_today) tag = `<span class="my-tag">오늘 손절 보류</span>`;
      else if (r.up && r.up_held) tag = `<span class="my-tag">오늘 계속 보유</span>`;
      const day = (r.day_chg == null ? "" : ` · 오늘 <span class="${cls(r.day_chg)}">${pct(r.day_chg, 1)}</span>`) +
        (r.run_chg != null && Math.abs(r.run_chg) >= 0.005 ? ` · 30분 <span class="${cls(r.run_chg)}">${pct(r.run_chg, 1)}</span>` : "");
      const open = S.myOpen === r.symbol;
      const when = [r.last_buy ? `매수 ${r.last_buy}` : "", r.last_sell ? `매도 ${r.last_sell}` : ""].filter(Boolean).join(" · ");
      return `<div class="my-row${warn ? " warn" : hot ? " hot" : ""}${open ? " open" : ""}"><div class="my-nm" data-open="${sym}" role="button" tabindex="0" title="차트와 분석 보기"><b>${escapeHtml(r.name)}</b><small>${r.qty.toLocaleString()}주 · 매입 ${won(r.avg * r.qty)} · 평균 ${won(r.avg)} → ${won(r.last)}${day}${r.stop_pct > 0 ? ` · 손절 ${won(r.stop_px)}` : ""}</small>${when ? `<small class="my-when">최근 ${when}</small>` : ""}</div>
        <div class="my-ret ${cls(r.pct)}"><b>${pct(r.pct, 1)}</b><small>${signed(r.pnl)}</small></div>${tag}${acts}${open ? insightHtml(r) + `<div class="my-act"><button class="btn sm ghost" data-hide="${sym}" title="토스 잔고는 그대로 두고 이 목록·알림·텔레그램에서만 뺍니다">목록에서 빼기</button></div>` : ""}</div>`;
    }).join("") || `<p class="muted my-none">지금 직접 산 주식이 없습니다</p>`;
    const hid = my.hidden || [];
    if (hid.length) list.innerHTML += `<p class="muted my-hidden">뺀 종목: ${hid.map((h) => `${escapeHtml(h.name)} <button class="btn sm ghost" data-unhide="${escapeHtml(h.symbol)}">다시 보이기</button>`).join(" ")}</p>`;
  }
  // 내 주식 분석: 차트 지표 + 증권사 목표가 컨센서스 (이름을 누르면 펼침)
  S.myIns = {};
  const fnum = (v) => (v == null || isNaN(v) ? "-" : won(v));
  function insightHtml(r) {
    const d = S.myIns[r.symbol];
    if (!d) return `<div class="my-ins"><p class="muted">분석 불러오는 중…</p></div>`;
    return `<div class="my-ins">${analysisBody(d)}</div>`;
  }
  const p1 = (v) => (v == null ? "-" : `${v >= 0 ? "+" : "−"}${Math.abs(v * 100).toFixed(1)}%`);
  // 적정 매수가 · 추천 매도가 (과거 일봉으로 방법별로 다시 돌려 고른 것)
  // 손절 판단: 지금 켜진 차트 신호 + 그 신호가 과거(전체 검증 · 이 종목)에 어땠는지
  function stopHtml(se, held) {
    if (!se || !held) return "";
    const tone = { "손절 신호": "bad", "손절선 아래": "bad", "버티는 쪽": "good", "주의": "warn" }[se.verdict] || "";
    let h = `<h4>손절 판단</h4><p class="kv"><span>판단</span><b class="sv ${tone}">${escapeHtml(se.verdict)}</b>` +
      (se.loss != null ? ` <span>평균 대비</span><b class="${cls(se.loss)}">${p1(se.loss)}</b>` : "") + `</p>`;
    h += `<p class="small">${escapeHtml(se.why || "")}</p>`;
    if (se.on && se.on.length) {
      h += `<table class="rec-t"><thead><tr><th>지금 켜진 신호</th><th>과거 결과</th><th>${se.h}일 더 버티면</th><th>이 종목</th></tr></thead><tbody>` +
        se.on.map((x) => `<tr><td>${escapeHtml(x.label)}</td><td>${escapeHtml(x.glob || "검증 전")}${x.glob_t != null ? ` (t ${x.glob_t.toFixed(1)})` : ""}</td>` +
          `<td class="${cls(x.glob_vs)}">${x.glob_vs != null ? p1(x.glob_vs) + " (평소 대비)" : "-"}</td>` +
          `<td class="${cls(x.own_vs)}">${x.own_vs != null ? p1(x.own_vs) + ` · ${x.own_n}번` : "-"}</td></tr>`).join("") + `</tbody></table>`;
    }
    h += `<p class="muted small">신호마다 과거 일봉에서 '다음 날 시가에 팔기' 대신 ${se.h}일 더 들고 있었을 때를 평소와 비교했습니다. ` +
      `t 가 −2 이하면 '손절', +2 이상이면 '버팀'으로 봅니다.</p>`;
    return h;
  }
  // 물타기 판단: 지금 켜진 신호의 과거 결과 + 더 샀을 때 평균단가
  function addHtml(ae, held) {
    if (!ae || !held) return "";
    const tone = { "비추천": "bad", "고려 가능": "good", "근거 약함": "warn" }[ae.verdict] || "";
    let h = `<h4>물타기 판단</h4><p class="kv"><span>판단</span><b class="sv ${tone}">${escapeHtml(ae.verdict)}</b></p>`;
    h += `<p class="small">${escapeHtml(ae.why || "")}</p>`;
    if (ae.on && ae.on.length) {
      h += `<table class="rec-t"><thead><tr><th>지금 켜진 신호</th><th>과거 결과</th><th>${ae.h}일 뒤 평소 대비</th><th>이 종목</th></tr></thead><tbody>` +
        ae.on.map((x) => `<tr><td>${escapeHtml(x.label)}</td><td>${escapeHtml(x.glob || "검증 전")}${x.glob_t != null ? ` (t ${x.glob_t.toFixed(1)})` : ""}</td>` +
          `<td class="${cls(x.glob_vs)}">${x.glob_vs != null ? p1(x.glob_vs) : "-"}</td>` +
          `<td class="${cls(x.own_vs)}">${x.own_vs != null ? p1(x.own_vs) + ` · ${x.own_n}번` : "-"}</td></tr>`).join("") + `</tbody></table>`;
    }
    if (ae.sims && ae.sims.length && ae.loss != null && ae.loss < 0) {
      h += `<p class="muted small">${won(ae.price)}에 더 산다면 (적정 매수가 기준):</p><table class="rec-t"><thead><tr><th>더 사는 양</th><th>금액</th><th>새 평균</th><th>본전까지</th></tr></thead><tbody>` +
        `<tr><td>지금 그대로</td><td>-</td><td>${won(held.avg)}</td><td class="up">${p1(ae.sims[0].need_before)}</td></tr>` +
        ae.sims.map((s) => `<tr><td>${escapeHtml(s.label)} ${Math.round(s.qty).toLocaleString()}주</td><td>${won(s.cost)}</td><td>${won(s.avg)}</td><td class="up">${p1(s.need)}</td></tr>`).join("") +
        `</tbody></table><p class="muted small">물타기는 본전까지 남은 폭을 줄이지만, 같은 종목에 넣은 돈도 그만큼 커집니다. 더 빠지면 손실이 더 빨리 커집니다.</p>`;
    }
    return h;
  }
  function recHtml(rec, held) {
    if (!rec) return "";
    if (rec.error) return `<h4>적정 매수가</h4><p class="muted">${escapeHtml(rec.error)}</p>`;
    const by = (rows, m) => rows.find((x) => x.m === m) || {};
    const b = by(rec.buy, rec.best_buy);
    const basis = rec.src === "전체"
      ? `${S.snap?.market === "US" ? "미국" : "국내"} ${rec.glob_symbols}종목 × 200일 검증에서 가장 나았던 방법${rec.glob_at ? ` (${escapeHtml(String(rec.glob_at).slice(5, 10))})` : ""}`
      : "전체 검증 전이라 이 종목 200일로만 고름 (표본이 작아 참고용)";
    let h = rec.best_buy === "now"
      ? `<h4>적정 매수가</h4><p class="kv"><span>추천</span><b>기다려서 살 근거 없음</b></p><p class="small">지정가로 기다려 사는 방법이 오른 시장·내린 시장 모두에서 '지금 사기'보다 꾸준히 낫지 않았습니다. 산다면 지금 가격(${won(rec.buy_price)}) 기준입니다.</p>`
      : `<h4>적정 매수가</h4><p class="kv"><span>추천</span><b>${won(rec.buy_price)}</b> <span class="muted">${escapeHtml(b.label || "")}</span></p>`;
    h += `<p class="muted small">${basis}. ${rec.buy_w}일 안에 그 값에 닿으면 사고 ${rec.buy_h}일 들고 있다고 본 결과입니다.</p>`;
    h += `<table class="rec-t"><thead><tr><th>방법</th><th>가격</th><th>평균 수익</th><th>체결</th><th>이 종목</th></tr></thead><tbody>` +
      rec.buy.map((x) => `<tr class="${x.m === rec.best_buy ? "best" : ""}"><td>${escapeHtml(x.label)}</td><td>${won(x.price)}</td>` +
        `<td class="${cls(x.glob_mean ?? x.own_mean)}">${p1(x.glob_mean ?? x.own_mean)}</td><td>${x.glob_fill != null ? Math.round(x.glob_fill * 100) + "%" : x.own_fill != null ? Math.round(x.own_fill * 100) + "%" : "-"}</td>` +
        `<td class="${cls(x.own_mean)}">${p1(x.own_mean)}</td></tr>`).join("") + `</tbody></table>`;
    if (held) {
      const s = by(rec.sell, rec.best_sell);
      h += `<h4>추천 매도가</h4>`;
      if (rec.best_sell === "now") h += `<p class="kv"><span>추천</span><b>더 나은 매도 가격 없음</b></p><p class="small">지정가로 기다려 파는 방법이 오른 시장·내린 시장 모두에서 꾸준히 낫지 않았습니다. 팔지 말지는 위의 손절 판단과 직접 판단으로 정하세요.</p>`;
      else if (rec.sell_price != null) h += `<p class="kv"><span>추천</span><b>${won(rec.sell_price)}</b> <span class="muted">${escapeHtml(s.label || "")}</span>${held.avg ? ` <span class="${cls(rec.sell_price / held.avg - 1)}">(내 평균 대비 ${p1(rec.sell_price / held.avg - 1)})</span>` : ""}</p>`;
      else if (rec.best_sell === "trail") h += `<p class="kv"><span>추천</span><b>고점 대비 밀리면 팔기</b> <span class="muted">지금 기준 ${won(rec.sell_stop)} 아래로 마감하면</span></p>`;
      else h += `<p class="kv"><span>추천</span><b>${escapeHtml(s.label || "")}</b></p>`;
      h += `<p class="muted small">오늘 종가 대비 ${rec.sell_w}일 안에 받은 값의 평균으로 비교했습니다.</p>`;
      h += `<table class="rec-t"><thead><tr><th>방법</th><th>가격</th><th>평균</th><th>이 종목</th></tr></thead><tbody>` +
        rec.sell.map((x) => `<tr class="${x.m === rec.best_sell ? "best" : ""}"><td>${escapeHtml(x.label)}</td><td>${x.price != null ? won(x.price) : "-"}</td>` +
          `<td class="${cls(x.glob_mean ?? x.own_mean)}">${p1(x.glob_mean ?? x.own_mean)}</td><td class="${cls(x.own_mean)}">${p1(x.own_mean)}</td></tr>`).join("") + `</tbody></table>`;
    }
    return h;
  }
  function analysisBody(d) {
    const t = d.tech, c = d.cons;
    let h = "";
    if (d.held) {
      h += `<h4>보유</h4><p class="kv"><span>수량</span>${Math.round(d.held.qty).toLocaleString()}주 <span>매입</span><b>${won(d.held.cost)}</b> <span>평균</span>${won(d.held.avg)}` +
        (d.held.pnl != null ? ` <span>평가</span><b class="${cls(d.held.pnl)}">${signed(d.held.pnl)} (${p1(d.held.pct)})</b>` : "") + `</p>`;
    }
    h += stopHtml(d.rec && d.rec.stop_eval, d.held);
    h += addHtml(d.rec && d.rec.add_eval, d.held);
    h += recHtml(d.rec, d.held);
    if (t) {
      const ma = t.ma || {};
      const mas = [5, 20, 60, 120].filter((n) => ma[n]).map((n) => `<span class="${t.price >= ma[n] ? "up" : "down"}">${n}일 ${fnum(ma[n])}</span>`).join(" ");
      const rets = [[5, "1주"], [20, "1달"], [60, "3달"], [120, "6달"]].filter(([k]) => t.ret?.[k] != null)
        .map(([k, l]) => `${l} <span class="${cls(t.ret[k])}">${pct(t.ret[k], 1)}</span>`).join(" · ");
      h += `<h4>차트 (일봉 ${t.days}일)</h4><p><b>${escapeHtml(t.trend)}</b></p>`;
      if (t.notes?.length) h += `<p>${t.notes.map(escapeHtml).join(" · ")}</p>`;
      h += `<p class="kv"><span>이동평균</span>${mas || "-"}</p>`;
      h += `<p class="kv"><span>지지</span>${(t.support || []).map(fnum).join(" · ") || "-"} <span>저항</span>${(t.resistance || []).map(fnum).join(" · ") || "-"}</p>`;
      h += `<p class="kv"><span>범위</span>${fnum(t.lo)} ~ ${fnum(t.hi)}${t.atr_pct ? ` · 하루 변동 약 ${(t.atr_pct * 100).toFixed(1)}%` : ""}${t.vol_ratio ? ` · 거래량 20일 평균의 ${t.vol_ratio.toFixed(1)}배` : ""}</p>`;
      if (rets) h += `<p class="kv"><span>수익률</span>${rets}</p>`;
    } else h += `<p class="muted">일봉을 받지 못했습니다</p>`;
    if (d.fills?.length) {                        // 토스에서 사고판 기록 (최근 것부터)
      h += `<h4>매매 기록</h4><ul class="my-fills">${d.fills.slice(0, 10).map((f) => `<li><span>${escapeHtml(f.at)}</span>` +
        `<b class="${f.side === "BUY" ? "up" : "down"}">${f.mine ? "" : f.lane ? "추세 " : "봇 "}${f.side === "BUY" ? "매수" : "매도"}</b>` +
        `<span>${Math.round(f.qty).toLocaleString()}주 · ${won(f.px)}</span></li>`).join("")}</ul>`;
    } else h += `<h4>매매 기록</h4><p class="muted">토스 주문 내역을 아직 받지 못했습니다 (켜고 몇 분 뒤 보입니다)</p>`;
    h += `<h4>증권사 전망</h4>`;
    if (c && !c.error) {
      const up = c.upside != null ? ` <span class="${cls(c.upside)}">(지금보다 ${pct(c.upside, 1)})</span>` : "";
      h += c.target_avg ? `<p class="kv"><span>평균 목표가</span><b>${fnum(c.target_avg)}</b>${up}</p>` : `<p class="muted">목표가 컨센서스를 찾지 못했습니다</p>`;
      if (c.target_high || c.target_low) h += `<p class="kv"><span>범위</span>${fnum(c.target_low)} ~ ${fnum(c.target_high)}${c.analysts ? ` · ${c.analysts}곳` : ""}</p>`;
      if (c.opinion) h += `<p class="kv"><span>투자의견</span>${escapeHtml(c.opinion)}${c.as_of ? ` · ${escapeHtml(c.as_of)} 기준` : ""}</p>`;
      if (c.summary) h += `<p class="sum">${escapeHtml(c.summary)}</p>`;
      if (c.recent?.length) h += `<ul>${c.recent.slice(0, 3).map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>`;
      if (c.risks?.length) h += `<p class="kv"><span>위험 요인</span>${c.risks.slice(0, 3).map(escapeHtml).join(" · ")}</p>`;
      if (c.sources?.length) h += `<p class="src">출처 ${c.sources.slice(0, 4).map((x) => `<a href="${escapeHtml(x.url)}" data-ext="1">${escapeHtml((x.title || x.url).slice(0, 40))}</a>`).join(" · ")}</p>`;
    } else if (c && c.error) h += `<p class="muted">${escapeHtml(c.error)}</p>`;
    if (d.pending) h += `<p class="muted">Claude 가 증권사 자료를 검색하는 중… (30초쯤)</p>`;
    h += `<p class="foot"><button class="btn sm ghost" data-ins-refresh="${escapeHtml(d.symbol)}">다시 분석</button><span class="muted">과거 자료로 계산한 참고 자료일 뿐 매수·매도 권유가 아닙니다</span></p>`;
    return h;
  }
  async function loadInsight(sym, refresh) {
    const d = await api("my_insight", { symbol: sym, refresh: !!refresh });
    if (!d || !d.ok) { toast(d?.msg || "분석을 불러오지 못했습니다", true); return; }
    S.myIns[sym] = d;
    $("#myList").dataset.key = "";
    if (S.snap) renderMy(S.snap.my);
    if (S.anaSym === sym) showAna(d);
    clearTimeout(S.myInsT);
    if (d.pending && (S.myOpen === sym || S.anaSym === sym)) S.myInsT = setTimeout(() => loadInsight(sym), 6000);   // 검색 끝나면 보이게
  }
  // ------------------------------------------------------------ 종목 검색 → 차트 + 분석 (12-11 요청)
  function showAna(d) {
    $("#anaTitle").textContent = `${d.name || d.symbol} · ${d.symbol}`;
    $("#anaBody").innerHTML = analysisBody(d);
    $("#anaPanel").hidden = false;
  }
  function openAna(sym, name) {
    S.anaSym = sym;
    $("#anaTitle").textContent = `${name || sym} · ${sym}`;
    $("#anaBody").innerHTML = `<p class="muted">분석 불러오는 중…</p>`;
    $("#anaPanel").hidden = false;
    select(sym);
    loadInsight(sym);
  }
  $("#anaClose").addEventListener("click", () => { $("#anaPanel").hidden = true; S.anaSym = null; });
  $("#anaPanel").addEventListener("click", (ev) => {
    const ext = ev.target.closest("a[data-ext]");
    if (ext) { ev.preventDefault(); if (window.pywebview?.api?.open_url) window.pywebview.api.open_url(ext.href); else window.open(ext.href, "_blank", "noopener"); return; }
    const rf = ev.target.closest("[data-ins-refresh]");
    if (rf) { rf.disabled = true; loadInsight(rf.dataset.insRefresh, true); }
  });
  (function initSearch() {
    const q = $("#sq"), list = $("#sqList");
    if (!q) return;
    let t = null, items = [], idx = -1;
    const close = () => { list.hidden = true; q.setAttribute("aria-expanded", "false"); idx = -1; };
    const draw = () => {
      list.innerHTML = items.length ? items.map((it, i) => `<li role="option" data-i="${i}" class="${i === idx ? "on" : ""}" aria-selected="${i === idx}"><b>${escapeHtml(it.name)}</b><span>${it.market === "US" ? "미국" : "국내"} · ${escapeHtml(it.symbol)}${it.type === "ETF" ? " · ETF" : ""}</span></li>`).join("")
        : `<li class="none">찾는 종목이 없습니다</li>`;
      list.hidden = false; q.setAttribute("aria-expanded", "true");
    };
    // 국내·미국 둘 다 찾고, 고르면 그 시장의 주식 탭으로 가서 차트와 분석을 연다 (어느 탭에서든)
    const pick = async (it) => {
      if (!it) return;
      close(); q.value = ""; q.blur();
      if (S.view !== "stock" || S.market !== it.market) { await switchMarket(it.market); await sleep(450); }
      openAna(it.symbol, it.name);
    };
    q.addEventListener("input", () => {
      clearTimeout(t);
      const v = q.value.trim();
      if (!v) { close(); return; }
      t = setTimeout(async () => {
        const mk = (S.markets || []).map((m) => m.market).filter((m) => m === "KR" || m === "US");
        const res = await Promise.all((mk.length ? mk : ["KR"]).map((m) => apiM("search", { q: v }, m).then((r) => (r.items || []).map((x) => ({ ...x, market: m })))));
        if (q.value.trim() !== v) return;
        items = res.flat().slice(0, 20); idx = items.length ? 0 : -1; draw();
      }, 200);
    });
    document.addEventListener("keydown", (ev) => {           // Ctrl+K: 검색 칸으로
      if ((ev.ctrlKey || ev.metaKey) && (ev.key === "k" || ev.key === "K")) { ev.preventDefault(); q.focus(); q.select(); }
    });
    q.addEventListener("keydown", (ev) => {
      if (list.hidden) return;
      if (ev.key === "ArrowDown") { idx = Math.min(items.length - 1, idx + 1); draw(); ev.preventDefault(); }
      else if (ev.key === "ArrowUp") { idx = Math.max(0, idx - 1); draw(); ev.preventDefault(); }
      else if (ev.key === "Enter") { pick(items[idx]); ev.preventDefault(); }
      else if (ev.key === "Escape") close();
    });
    list.addEventListener("mousedown", (ev) => { const li = ev.target.closest("li[data-i]"); if (li) { ev.preventDefault(); pick(items[+li.dataset.i]); } });
    q.addEventListener("blur", () => setTimeout(close, 120));
  })();
  function openMy(sym) {
    S.myOpen = S.myOpen === sym ? null : sym;
    $("#myList").dataset.key = "";
    if (S.snap) renderMy(S.snap.my);
    if (S.myOpen) { select(sym); loadInsight(sym); }
  }
  // 감시 목록에 없는 내 주식 차트는 실시간 봉이 안 와서 30초마다 다시 받는다
  setInterval(() => { if (S.myOpen && S.selected === S.myOpen && S.tf === "1m" && !document.hidden) api("select", S.myOpen).then((r) => { if (r?.chart && S.selected === S.myOpen && S.tf === "1m") setChart(r.chart); }); }, 30000);
  document.addEventListener("keydown", (ev) => {
    const n = ev.target.closest?.("#myList [data-open]");
    if (n && (ev.key === "Enter" || ev.key === " ")) { ev.preventDefault(); openMy(n.dataset.open); }
  });
  document.addEventListener("click", async (ev) => {
    const ext = ev.target.closest("#myList a[data-ext]");
    if (ext) {
      ev.preventDefault();
      if (window.pywebview?.api?.open_url) window.pywebview.api.open_url(ext.href); else window.open(ext.href, "_blank", "noopener");
      return;
    }
    const nm = ev.target.closest("#myList [data-open]");
    if (nm) { openMy(nm.dataset.open); return; }
    const rf = ev.target.closest("#myList [data-ins-refresh]");
    if (rf) { rf.disabled = true; loadInsight(rf.dataset.insRefresh, true); return; }
    const b = ev.target.closest("#myList button");
    if (!b) return;
    if (b.dataset.sell) {
      if (b.dataset.armed !== "1") {                // 한 번 더 눌러야 실행 (텔레그램과 같게)
        b.dataset.armed = "1"; const t0 = b.textContent;
        b.textContent = `정말 ${t0.startsWith("손절") ? "손절" : b.dataset.frac ? "절반 매도" : "전부 매도"} (다시 누르기)`;
        setTimeout(() => { if (b.isConnected) { b.dataset.armed = ""; b.textContent = t0; } }, 6000);
        return;
      }
      b.disabled = true; b.textContent = "주문 중…";
      const r = await api("my_sell", { symbol: b.dataset.sell, frac: b.dataset.frac ? +b.dataset.frac : 1 });
      toast(r.msg, !r.ok); $("#myList").dataset.key = "";
    } else if (b.dataset.hold) {
      const r = await api("my_hold", { symbol: b.dataset.hold, kind: b.dataset.kind || "stop" });
      toast(r.msg, !r.ok); $("#myList").dataset.key = "";
    } else if (b.dataset.hide || b.dataset.unhide) {
      const r = await api("my_hide", { symbol: b.dataset.hide || b.dataset.unhide, hide: !!b.dataset.hide });
      toast(r.msg, !r.ok); if (b.dataset.hide) S.myOpen = null; $("#myList").dataset.key = "";
    }
  });
  for (const id of ["myStop", "myTp", "mySpike"]) {
    document.getElementById(id)?.addEventListener("change", async (ev) => {
      const r = await api("my_stop", { key: ev.target.dataset.key, pct: +ev.target.value });
      toast(r.msg, !r.ok); $("#myList").dataset.key = "";
    });
  }
  function fillCard(c, p, s) {
    c.querySelector(".nm b").textContent = p.name;
    c.querySelector(".nm small").textContent = `${p.qty.toLocaleString()}주 · 평균 ${won(p.avg_price)}${p.adopted ? " · 인수" : ""}`;
    const rb = c.querySelector(".ret b");
    rb.textContent = pct(p.pnl_pct); rb.className = cls(p.pnl_pct);
    c.querySelector(".ret small").textContent = signed(p.unrealized + (p.realized || 0)) + unit();
    const lo = Math.min(p.stop_price || p.avg_price * 0.985, p.last_price, p.avg_price) * 0.999;
    const hi = Math.max(p.peak_price, p.last_price, p.avg_price * 1.02) * 1.001;
    const x = (v) => Math.min(100, Math.max(0, ((v - lo) / (hi - lo)) * 100));
    c.querySelector(".avg").style.left = x(p.avg_price) + "%";
    c.querySelector(".stop").style.left = x(p.stop_price) + "%";
    c.querySelector(".peak").style.left = x(p.peak_price) + "%";
    const now = c.querySelector(".now");
    now.style.left = x(p.last_price) + "%";
    now.style.background = p.last_price >= p.avg_price ? "var(--up)" : "var(--down)";
    const seg = c.querySelector(".seg");
    const a = x(p.avg_price), b = x(p.last_price);
    seg.style.left = Math.min(a, b) + "%"; seg.style.width = Math.abs(b - a) + "%";
    seg.style.background = p.last_price >= p.avg_price ? "var(--up)" : "var(--down)";
    c.querySelector(".gl-stop").textContent = `${p.trail_active ? "트레일 스톱" : "스톱"} ${won(p.stop_price)}`;
    c.querySelector(".gl-peak").textContent = `고점 ${won(p.peak_price)}`;
    const tags = [];
    if (p.trail_active) tags.push('<span class="tag trail">트레일링</span>');
    if (p.partial_taken) tags.push('<span class="tag">부분 익절함</span>');
    if (p.catastrophe) tags.push('<span class="tag">서버 손절 대기</span>');
    if (p.exiting) tags.push('<span class="tag warn">청산 주문 중</span>');
    c.querySelector(".tags").innerHTML = tags.join("");
    c.classList.toggle("exiting", !!p.exiting);
    const limit = (s.time_cut_min || 4) * 60;
    const timer = c.querySelector(".timer");
    const fg = c.querySelector(".fg");
    if (p.trail_active) {
      timer.hidden = true;
    } else {
      timer.hidden = false;
      const frac = Math.min(1, p.held_s / limit);
      fg.style.strokeDashoffset = String(50.27 * frac);
      const left = Math.max(0, limit - p.held_s);
      c.querySelector(".tt").textContent = left > 0 ? `타임컷 ${Math.floor(left / 60)}:${String(Math.floor(left % 60)).padStart(2, "0")}` : "타임컷 판정";
      timer.classList.toggle("late", frac > .75);
    }
  }

  // ------------------------------------------------------------ 로그
  function addLog(l, prepend = true) {
    const li = document.createElement("li");
    const kind = l.level === "warn" || l.level === "error" ? l.level : (l.cat === "fill" ? "fill" : l.cat === "signal" ? "signal" : "info");
    li.className = kind;
    li.dataset.f = kind === "warn" || kind === "error" ? "warn" : kind === "fill" || kind === "signal" ? "trade" : "other";
    li.innerHTML = `<time>${(l.ts || "").slice(11, 19)}</time><i></i><span></span>`;
    li.querySelector("span").textContent = l.msg;
    applyFilter(li);
    const box = $("#log");
    if (prepend) box.prepend(li); else box.appendChild(li);
    while (box.children.length > 300) box.lastChild.remove();
    logEmpty();
  }
  function applyFilter(li) {
    if (li.classList.contains("log-empty")) return;
    li.hidden = S.logFilter !== "all" && li.dataset.f !== S.logFilter;
  }
  const LOG_EMPTY = { all: "아직 기록이 없습니다", trade: "오늘 체결·매수 신호가 아직 없습니다", warn: "경고가 없습니다" };
  function logEmpty() {
    const box = $("#log");
    let e = box.querySelector(".log-empty");
    const any = [...box.children].some((li) => !li.hidden && !li.classList.contains("log-empty"));
    if (any) { if (e) e.hidden = true; return; }
    if (!e) { e = document.createElement("li"); e.className = "log-empty"; }
    box.appendChild(e);                                         // 항상 맨 아래
    e.textContent = LOG_EMPTY[S.logFilter] || LOG_EMPTY.all;
    e.hidden = false;
  }
  function setLogTab(f) {
    S.logFilter = f;
    document.querySelectorAll(".activity .tab").forEach((x) => x.classList.toggle("on", x.dataset.f === f));
    $("#story").hidden = f !== "now";
    $("#log").hidden = f === "now";
    if (f !== "now") { document.querySelectorAll("#log li").forEach(applyFilter); logEmpty(); $("#log").scrollTop = 0; }
    try { localStorage.setItem("logTab", f); } catch (e) { /* 저장 못 해도 동작 */ }
  }
  document.querySelectorAll(".activity .tab").forEach((t) => t.addEventListener("click", () => setLogTab(t.dataset.f)));
  try { const f = localStorage.getItem("logTab"); if (f) setLogTab(f); } catch (e) { /* 기본: 지금 하는 일 */ }
  // 지금 하는 일: 엔진이 만든 문장을 항목별로 (바뀐 줄만 갱신)
  function renderStory(story) {
    if (!story || !story.length) return;
    const box = $("#story"), key = JSON.stringify(story);
    if (box.dataset.k === key) return;
    box.dataset.k = key;
    box.innerHTML = "";
    for (const l of story) {
      const d = document.createElement("div");
      if (l.warn) d.className = "warn";
      const dt = document.createElement("dt"); dt.textContent = l.k;
      const dd = document.createElement("dd"); dd.textContent = l.t;
      d.append(dt, dd); box.appendChild(d);
    }
  }

  // ------------------------------------------------------------ 리포트
  function renderReport(r) {
    if (!r) return;
    $("#reportDay").textContent = r.day;
    bumpText($("#stTrades"), String(r.trades));
    bumpText($("#stWin"), r.trades ? Math.round(r.win_rate * 100) + "%" : "-");
    bumpText($("#stPayoff"), r.trades && r.losses && r.payoff != null ? r.payoff.toFixed(2) : r.trades && !r.losses ? "손실 없음" : "-");
    bumpText($("#stMdd"), r.trades ? (r.mdd_pct * 100).toFixed(2) + "%" : "-");
    const key = JSON.stringify(r.by_reason || {});
    if (S.reasonsKey === key) return;          // 같은 내용이면 다시 그리지 않음 (깜빡임 방지)
    S.reasonsKey = key;
    const ul = $("#reasons"); ul.innerHTML = "";
    Object.entries(r.by_reason || {}).sort((a, b) => b[1].count - a[1].count).forEach(([k, v]) => {
      const li = document.createElement("li");
      li.innerHTML = `<span>${REASON[k] || k}</span><span>${v.count}회</span><b class="${cls(v.net)}">${signed(v.net)}</b>`;
      ul.appendChild(li);
    });
  }

  // 이번 달 토스 기준 판매수익 = 단타 봇 + 중기 추세·밤사이 + 직접 매매 (토스 앱 '판매수익'과 같은 계산)
  function renderTossMonth(s) {
    const box = $("#tossMonth");
    if (!box) return;
    const t = s.shadow ? null : s.toss_month;
    box.hidden = !t || t.total == null;
    if (box.hidden) return;
    $("#tmTotal").textContent = signed(t.total);
    $("#tmTotal").className = cls(t.total);
    const parts = [["단타 봇", t.bot], ["직접 매매", t.mine]];
    if (Math.abs(t.lane || 0) >= 1) parts.push(["중기·밤사이", t.lane]);
    $("#tmParts").innerHTML = parts.map(([k, v]) => `${k} <span class="${cls(v)}">${signed(v || 0)}</span>`).join(" · ");
    const w = [];
    if (t.error) w.push(`토스 주문 내역을 읽지 못했습니다 (${t.error}). 마지막으로 읽은 값입니다`);
    (t.checks || []).slice(0, 3).forEach((c) => w.push(`${c.day.slice(5)} ${c.name || c.symbol}: 앱 ${signed(c.app)} · 토스 ${signed(c.toss)} (차이 ${signed(c.diff)})`));
    if ((t.missing || []).length) w.push(`원가를 모르는 종목 ${t.missing.length}개는 일부만 계산했습니다`);
    $("#tmWarn").hidden = !w.length;
    $("#tmWarn").innerHTML = w.length ? (t.checks || []).length ? `봇 장부와 토스 계산이 다른 곳 · ${w.map(escapeHtml).join("<br>")}` : w.map(escapeHtml).join("<br>") : "";
    $("#tmRows").innerHTML = (t.rows || []).map((r) => `<li><span>${escapeHtml(r.name || r.symbol)}</span><span class="muted">${r.n}건${Math.abs(r.mine) >= 1 && Math.abs(r.bot) >= 1 ? " · 봇+직접" : Math.abs(r.mine) >= 1 ? " · 직접" : ""}</span><b class="${cls(r.pnl)}">${signed(r.pnl)}</b></li>`).join("");
    $("#tmBtn").title = `${t.month} · 토스 주문 내역으로 계산 (${(t.at || "").slice(11, 16)} 기준) · 눌러서 종목별 보기`;
  }
  document.getElementById("tmBtn")?.addEventListener("click", () => {
    const rows = $("#tmRows"); rows.hidden = !rows.hidden;
    $("#tmBtn").setAttribute("aria-expanded", String(!rows.hidden));
  });

  function renderMoney(s) {
    const cu = s.cumulative;
    if (cu) {
      const el = $("#cumNet");
      bumpText(el, cu.trades ? signed(cu.net) : "-");
      el.classList.toggle("up", cu.net > 0); el.classList.toggle("down", cu.net < 0);
      const pctTxt = cu.trades && S.capital ? ` · ${pct(cu.net / S.capital)}` : "";
      krwLine($("#cumKrw"), cu.trades ? cu.net : null, true, cls(cu.net));
      $("#cumSub").textContent = cu.trades ? `${cu.days}거래일 ${cu.trades}회${pctTxt}` : "아직 거래 없음";
    }
    renderTossMonth(s);
    const a = s.account || {};
    const bp = $("#bpNum"), sub = $("#bpSub");
    // 페이퍼: '토스 주문가능' 칸을 숨기고 운용 금액 칸 하나로 (가상 현금은 보유 중일 때 운용 금액 아래에)
    bp.closest("div").hidden = !!s.shadow;
    $("#capBtn").closest("div").querySelector("dt").textContent = s.shadow ? "가상 운용 금액" : "운용 금액";
    $("#capBtn").title = s.shadow ? "페이퍼 가상 운용 금액 바꾸기 (실거래 금액은 그대로)" : "봇이 굴릴 금액 바꾸기";
    if (s.shadow) return;
    if (s.toss && s.toss.state === "demo") { bp.textContent = "-"; sub.textContent = "데모 모드"; sub.className = ""; return; }
    if (a.buying_power == null) { bp.textContent = "조회 중"; sub.textContent = a.error ? `조회 실패 (${a.error})` : ""; return; }
    bumpText(bp, money(a.buying_power));
    krwLine($("#bpKrw"), a.buying_power);
    const notes = [];
    if (s.mode === "live" && S.capital > a.buying_power * 1.001 && !(s.positions || []).length) notes.push("운용 금액이 주문가능보다 큽니다");
    if (s.mode === "paper") notes.push("페이퍼는 가상 자금으로 매매");
    sub.textContent = notes.join(" · ");
    sub.className = notes.some((n) => n.includes("큽니다")) ? "warn" : "";
  }

  // 토스 주문가능: 누르면 바로 다시 읽기 (입금·환전 직후). 평소엔 1분마다 자동
  $("#bpNum").title = "누르면 토스 잔고를 바로 다시 읽습니다 (평소엔 1분마다)";
  $("#bpNum").style.cursor = "pointer";
  $("#bpNum").addEventListener("click", async () => {
    if (S.snap && S.snap.shadow) return;                // 페이퍼는 가상 현금이라 다시 읽을 계좌가 없다
    $("#bpSub").textContent = "다시 읽는 중…"; $("#bpSub").className = "";
    try { await apiAll("refresh_account"); } catch (e) { /* 다음 갱신에 반영 */ }
  });

  // 운용 금액 바꾸기
  const CAP_HELP = $("#capHelp").textContent;
  $("#capBtn").addEventListener("click", () => {
    if (S.snap && S.snap.variant === "cand") { toast("후보 페이퍼의 금액은 지금 전략 페이퍼와 같게 자동으로 맞춥니다 (같은 조건으로 비교)"); return; }
    const usd = isUSD();
    $("#capUnit").textContent = usd ? "(달러)" : "(원)";
    $("#capInput").value = S.capital || "";
    $("#capMsg").textContent = "";
    const q = $("#capQuick"); q.innerHTML = "";
    const sh = !!(S.snap && S.snap.shadow);               // 페이퍼: 실제 계좌와 따로인 가상 금액
    const bp = sh ? null : S.lastSnap && S.lastSnap.account && S.lastSnap.account.buying_power;
    const opts = sh ? (usd ? [2000, 3000, 7000, 15000] : [3000000, 5000000, 10000000, 20000000])
      : usd ? [100, 500, 1000, 3000] : [100000, 500000, 1000000, 5000000];
    $("#capHelp").textContent = sh
      ? "페이퍼의 가상 운용 금액입니다. 실거래 금액·토스 주문가능과 따로이고, 거래당 위험(0.5%)·일일 손실 한도(2.5%)가 이 금액 기준입니다. 리플레이와 같은 기준(국내 1,000만원 · 미국 $7,000)이면 성적을 바로 비교할 수 있습니다."
      : CAP_HELP;
    // 최대: 주문가능 전액을 운용 금액으로, 이후 조회할 때마다 자동으로 따라감
    const mx = document.createElement("button"); mx.type = "button"; mx.className = "max";
    mx.textContent = bp != null ? `최대 (주문가능 전액 ${money(bp)}, 자동)` : "최대 (주문가능 전액, 자동)";
    mx.addEventListener("click", async () => {
      const r = await api("set_capital", "max");
      if (r.ok) $("#capDialog").close(); else $("#capMsg").textContent = r.msg || "저장 실패";
    });
    if (!sh) q.appendChild(mx);
    // 모두 자동: 단타(주문가능 전액) · 동전주(총자산 5%) · 코인(총자산 5%) · 장기 모으기(하루 금액)를 한 번에
    const au = document.createElement("button"); au.type = "button"; au.className = "max";
    au.textContent = "모두 자동 (단타·동전주·코인·장기 모으기)";
    au.addEventListener("click", async () => {
      const r = await api("set_capital", "auto");
      if (r.ok) { $("#capDialog").close(); toast(r.msg || "운용 금액을 모두 자동으로 맞췄습니다"); } else $("#capMsg").textContent = r.msg || "저장 실패";
    });
    q.prepend(au);
    // 주문가능 금액의 25·50·75% + 정해진 금액들. 실거래는 주문가능 이하만, 페이퍼는 제한 없음
    const live = S.mode === "live" && !sh;
    const floor = (v) => (usd ? Math.floor(v) : Math.floor(v / 1000) * 1000);
    const items = [];
    if (bp > 0) [0.25, 0.5, 0.75].forEach((f) => { const v = floor(bp * f); if (v > 0) items.push([v, `${f * 100}% · ${money(v)}`]); });
    opts.filter((v) => !live || bp == null || v <= bp).forEach((v) => items.push([v, money(v)]));
    const seen = new Set();
    items.filter(([v]) => !seen.has(v) && seen.add(v)).sort((a, b) => a[0] - b[0]).forEach(([v, label]) => {
      const b = document.createElement("button"); b.type = "button";
      b.textContent = label;
      b.addEventListener("click", () => { $("#capInput").value = v; $("#capInput").focus(); });
      q.appendChild(b);
    });
    $("#capDialog").showModal();
  });
  $("#capCancel").addEventListener("click", () => $("#capDialog").close());
  $("#capForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const r = await api("set_capital", Number($("#capInput").value));
    if (r.ok) $("#capDialog").close(); else $("#capMsg").textContent = r.msg || "저장 실패";
  });

  function renderHistory(h) {
    if (!h) return;
    const key = JSON.stringify(h);
    if (S.histKey === key) return;
    S.histKey = key;
    const days = $("#history");
    days.innerHTML = "";
    if (!h.days.length) days.innerHTML = '<li class="empty">아직 거래 기록이 없습니다</li>';
    h.days.forEach((d) => {
      const li = document.createElement("li");
      li.innerHTML = `<span>${d.day.slice(5).replace("-", "/")}</span><span>${d.trades}회 · 승 ${d.wins}</span><b class="${cls(d.net)}">${signed(d.net)}</b>`;
      days.appendChild(li);
    });
    const tr = $("#recentTrades");
    tr.innerHTML = "";
    if (!h.trades.length) tr.innerHTML = '<li class="empty">아직 거래 기록이 없습니다</li>';
    h.trades.forEach((t) => {
      const li = document.createElement("li");
      const when = (t.exit_time || "").slice(5, 16).replace("-", "/").replace("T", " ");
      li.innerHTML = `<span>${when}</span><span>${escapeHtml(t.name || t.symbol)} <small>${REASON[t.reason] || t.reason}</small></span><b class="${cls(t.net)}">${signed(t.net)}</b>`;
      li.title = "누르면 그 거래를 다시 봅니다 (그날 1분봉 · 매수·매도 위치 · 그때의 판단)";
      li.tabIndex = 0;
      li.addEventListener("click", () => openTrade(t));
      li.addEventListener("keydown", (e) => { if (e.key === "Enter") openTrade(t); });
      tr.appendChild(li);
    });
  }

  // ------------------------------------------------------------ 거래 다시 보기
  const TR = { chart: null, candle: null, vwap: null };
  const EVK = { signal: "신호", entry: "매수 주문", exit: "매도 주문", fill: "체결", skip: "건너뜀" };
  async function openTrade(t) {
    const m = vk(), dlg = $("#trdDialog");
    $("#trdTitle").textContent = `${t.name || t.symbol} 거래 다시 보기`;
    $("#trdSub").textContent = "불러오는 중…"; $("#trdNet").textContent = ""; $("#trdStats").innerHTML = ""; $("#trdEv").innerHTML = ""; $("#trdSrc").textContent = "";
    if (!dlg.open) dlg.showModal();
    const q = new URLSearchParams({ t: T, m, day: t.day, s: t.symbol, entry: t.entry_time });
    const r = await fetch(`/api/trade?${q}`).then((x) => (x.ok ? x.json() : null)).catch(() => null);
    if (!r || !r.ok) { $("#trdSub").textContent = (r && r.msg) || "불러오지 못했습니다"; return; }
    const tr = r.trade, usd = r.currency === "USD";
    const px = (v) => (usd ? "$" + Number(v).toFixed(2) : Math.round(v).toLocaleString("ko-KR") + "원");
    const hm = (iso) => (iso || "").slice(11, 16);
    $("#trdSub").textContent = `${tr.day} · 매수 ${hm(tr.entry_time)} ${px(tr.entry_price)} → 매도 ${hm(tr.exit_time)} ${px(tr.exit_price)} · ${tr.qty}주 · ${REASON[tr.reason] || tr.reason}`;
    const n = $("#trdNet"); n.textContent = (usd ? (tr.net >= 0 ? "+$" : "−$") + Math.abs(tr.net).toFixed(2) : signed(tr.net)); n.className = cls(tr.net);
    const ret = tr.entry_price * tr.qty ? tr.net / (tr.entry_price * tr.qty) : 0;
    const mins = Math.round((Date.parse(tr.exit_time) - Date.parse(tr.entry_time)) / 60000);
    $("#trdStats").innerHTML = `<span>수익률<b class="${cls(ret)}">${pct(ret)}</b></span><span>보유<b>${mins}분</b></span>`
      + `<span>보유 중 최고<b class="up">${r.mfe == null ? "-" : pct(r.mfe)}</b></span><span>보유 중 최저<b class="down">${r.mae == null ? "-" : pct(r.mae)}</b></span>`
      + `<span>비용<b>${px(tr.costs || 0)}</b></span>`;
    const LW = window.LightweightCharts;
    if (LW && !TR.chart) {
      TR.chart = LW.createChart($("#trdChart"), {
        autoSize: true,
        layout: { background: { color: "#000" }, textColor: "#6b6b70", fontSize: 11, fontFamily: '"Pretendard Variable", Pretendard, sans-serif', attributionLogo: false },
        grid: { vertLines: { color: "rgba(255,255,255,.03)" }, horzLines: { color: "rgba(255,255,255,.03)" } },
        rightPriceScale: { borderColor: "rgba(255,255,255,.08)" }, timeScale: { borderColor: "rgba(255,255,255,.08)", timeVisible: true, secondsVisible: false },
        crosshair: { mode: 0 },
      });
      TR.candle = TR.chart.addCandlestickSeries({ upColor: "#ff5c5c", downColor: "#4f8cff", borderVisible: false, wickUpColor: "#ff5c5c", wickDownColor: "#4f8cff",
        priceLineVisible: false });
      TR.vwap = TR.chart.addLineSeries({ color: "#f2b33d", lineWidth: 1, priceLineVisible: false, lastValueVisible: false });
    }
    // 차트는 시장 현지 시각 그대로 보이게: ISO 문자열의 시각을 UTC 로 읽는다
    const loc = (iso) => Math.floor(Date.parse(iso.slice(0, 19) + "Z") / 1000);
    if (TR.candle) {
      TR.candle.applyOptions({ priceFormat: usd ? { type: "price", precision: 2, minMove: 0.01 } : { type: "price", precision: 0, minMove: 1 } });
      TR.candle.setData((r.bars || []).map((b) => ({ time: loc(b.t), open: b.o, high: b.h, low: b.l, close: b.c })));
      TR.vwap.setData((r.bars || []).filter((b) => b.vwap).map((b) => ({ time: loc(b.t), value: b.vwap })));
      const mk = [{ time: Math.floor(loc(tr.entry_time) / 60) * 60, position: "belowBar", color: "#ff5c5c", shape: "arrowUp", text: "매수" },
                  { time: Math.floor(loc(tr.exit_time) / 60) * 60, position: "aboveBar", color: "#4f8cff", shape: "arrowDown", text: "매도" }];
      if (TR.candle.setMarkers) TR.candle.setMarkers((r.bars || []).length ? mk : []);
      if ((r.bars || []).length) {
        const a = loc(tr.entry_time) - 45 * 60, b = loc(tr.exit_time) + 30 * 60;
        requestAnimationFrame(() => { try { TR.chart.timeScale().setVisibleRange({ from: a, to: b }); } catch (e) { TR.chart.timeScale().fitContent(); } });
      }
    }
    $("#trdSrc").textContent = !(r.bars || []).length ? "이 날의 1분봉 기록이 없습니다 (일지는 120일 보관)"
      : r.src === "cache" ? "분봉: 자동 판단용 캐시" : "분봉: 그날 연구 일지 · 노란 선 VWAP";
    const ev = $("#trdEv");
    (r.events || []).forEach((e) => {
      const li = document.createElement("li");
      const what = e.k === "signal" ? `${e.why || ""}${e.block ? ` · 보류: ${e.block}` : ""}`
        : e.k === "entry" ? `${e.px != null ? px(e.px) : ""} ${e.qty || ""}주`
        : e.k === "exit" ? `${REASON[e.reason] || e.reason || ""} ${e.otype === "MARKET" ? "시장가" : e.px != null ? px(e.px) : ""}`
        : e.k === "fill" ? `${e.purpose === "ENTRY" ? "매수" : "매도"} ${e.qty || ""}주 ${e.px != null ? px(e.px) : ""}${e.ticks != null ? ` · 기준가 대비 ${Number(e.ticks).toFixed(1)}틱` : ""}`
        : `${e.why || ""}`;
      li.innerHTML = `<span>${(e.t || "").slice(11, 19)}</span><span>${EVK[e.k] || e.k}</span><i>${escapeHtml(what)}</i>`;
      ev.appendChild(li);
    });
    if (!(r.events || []).length) ev.innerHTML = '<li class="empty">이 거래의 판단 기록이 일지에 없습니다</li>';
  }
  $("#trdClose").addEventListener("click", () => $("#trdDialog").close());

  // ------------------------------------------------------------ 킬 스위치
  let killShown = false;
  function renderKill(r) {
    document.body.classList.toggle("killed", r.kill.active);
    const k = $("#kill");
    if (r.kill.active && !killShown) {
      killShown = true;
      $("#killReason").textContent = r.kill.reason;
      k.hidden = false; k.classList.remove("dismissed");
    }
    if (!r.kill.active) { killShown = false; k.hidden = true; }
  }
  $("#killDismiss").addEventListener("click", () => $("#kill").classList.add("dismissed"));

  // ------------------------------------------------------------ 설정 > 토스 허용 IP
  async function ipApi(body) {
    return fetch(`/api/allowed_ip?t=${T}`, body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {})
      .then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
  }
  function ipShow(r) {
    if (!r || !r.ok) { $("#ipHint").textContent = r?.msg || ""; return; }
    $("#ipNow").textContent = r.now || "확인 못 함";
    if (document.activeElement !== $("#ipVal")) $("#ipVal").value = r.ip || "";
    const b = $("#ipBadge");
    b.textContent = !r.ip ? "비교 안 함" : r.match ? "일치" : "다름";
    b.className = "sv-badge" + (r.ip && r.match ? " on" : "");
    $("#ipHint").textContent = r.msg || (r.ip && !r.match && r.now ? "지금 PC 와 다릅니다. 신규 진입이 멈춰 있습니다." : "");
  }
  async function ipLoad() { ipShow(await ipApi()); }
  $("#ipUseNow").addEventListener("click", () => { const v = $("#ipNow").textContent; if (/^[0-9a-f.:]+$/i.test(v)) $("#ipVal").value = v; });
  $("#ipSave").addEventListener("click", async () => {
    const b = $("#ipSave"); b.disabled = true;
    const r = await ipApi({ action: "save", ip: $("#ipVal").value.trim() });
    b.disabled = false; ipShow(r); toast(r.msg, !r.ok);
  });


  // ------------------------------------------------------------ 창 조절 (제목줄 없는 창)
  // 버튼·더블클릭은 서버를 거쳐 창을 조절한다 (pywebview 자바스크립트 연결이 늦게 붙어도 동작)
  const win = (action) => fetch(`/api/window?t=${T}`, { method: action ? "POST" : "GET",
    headers: { "Content-Type": "application/json" }, body: action ? JSON.stringify({ action }) : undefined })
    .then((r) => (r.ok ? r.json() : {})).catch(() => ({}));
  (async () => {
    let w = {};
    for (let i = 0; i < 10 && !w.windowed; i++) {          // 창이 뜬 뒤 제목줄을 없애므로 잠깐 기다렸다 확인
      w = await win("");
      if (!w.windowed) await new Promise((r) => setTimeout(r, 500));
    }
    if (!w.windowed || !$("#winctl")) return;
    document.body.classList.add("windowed");
    $("#winctl").hidden = false;
    const setMax = (m) => { $("#wMax").title = m ? "이전 크기" : "최대화"; document.body.classList.toggle("winmax", !!m); };
    setMax(w.max);
    // 12-11: 아이콘을 버튼 누를 때만 바꿔서, 끌어서 원래 크기로 돌아오거나 최소화했다 돌아오면 실제와 어긋났다
    //  → 창 크기가 바뀌거나 다시 보일 때마다 실제 상태를 읽는다
    let rsT = null;
    const syncMax = () => { clearTimeout(rsT); rsT = setTimeout(async () => { const r = await win(""); if (r.windowed) setMax(r.max); }, 150); };
    window.addEventListener("resize", syncMax);
    window.addEventListener("focus", syncMax);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) syncMax(); });
    window.__winShown = syncMax;
    $("#wMin").addEventListener("click", () => win("minimize"));
    $("#wTray").addEventListener("click", async () => { const r = await win("tray"); if (r.ok === false) toast(r.msg, true); });
    $("#wMax").addEventListener("click", async () => setMax((await win("toggle")).max));
    $("#wClose").addEventListener("click", async () => {
      const r = await win("close");
      if (r.ask && window.__askClose) window.__askClose();
      else if (r.tray && r.ok === false) toast(r.msg, true);
    });
    // 위쪽 막대 끌기 = Windows 기본 창 이동 (스냅·최대화 해제 포함). 버튼·입력칸 위에서는 끌지 않는다
    const NOT = "button, input, a, select, textarea, .row, .seg, .chip, .ver, .gear, .mode, .lane-tag";
    let down = null;
    document.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || !e.target.closest || e.target.closest(NOT) || !e.target.closest(".drag-region")) return;
      down = { x: e.screenX, y: e.screenY };
    });
    document.addEventListener("mousemove", (e) => {
      if (!down || !(e.buttons & 1)) { down = null; return; }
      if (Math.abs(e.screenX - down.x) + Math.abs(e.screenY - down.y) < 4) return;   // 살짝 움직이면 시작 (클릭은 무시)
      down = null;
      win("drag");
    });
    document.addEventListener("mouseup", () => { down = null; });
    document.addEventListener("dblclick", async (e) => {
      if (!e.target.closest || e.target.closest(NOT) || !e.target.closest(".drag-region")) return;
      window.getSelection && window.getSelection().removeAllRanges();
      setMax((await win("toggle")).max);
    });
  })();

  // ------------------------------------------------------------ 업데이트 (버전 표시는 항상, 새 버전이면 강조)
  let UPD = null;
  // 12-11: 한 번 누르면 끝날 때까지 다시 안 눌리게 (설치가 시작되면 프로그램이 꺼질 때까지 모든 업데이트 버튼 잠금)
  let updLock = false, updStarted = false;
  function lockUpdate(on, label) {
    updLock = on;
    for (const id of ["updOk", "utGo", "fxGo"]) { const b = document.getElementById(id); if (b) b.disabled = on; }
    const vb = $("#btnUpdate");
    vb.disabled = on && updStarted;
    if (label) vb.textContent = label;
    document.body.classList.toggle("upd-busy", on);
  }
  async function checkUpdate(refresh = false) {
    const u = await fetch(`/api/update?t=${T}${refresh ? "&refresh=1" : ""}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
    if (!u) return;
    UPD = u;
    if (updStarted) return;                         // 설치 중엔 버튼 글자를 되돌리지 않음
    // 12-25: 화면만 바뀐 업데이트가 자동이나 텔레그램으로 적용되면 열려 있던 화면은 옛 파일 그대로였다 → 버전이 바뀌면 새로 불러옴
    if (S.updLoaded == null) S.updLoaded = u.current;
    else if (u.current && u.current !== S.updLoaded) {
      S.updLoaded = u.current;
      document.body.classList.add("leaving"); setTimeout(() => location.reload(), 260);
      return;
    }
    renderFix(u);
    const b = $("#btnUpdate");
    b.textContent = u.available ? `업데이트 v${u.latest}` : `v${u.current}`;
    b.classList.toggle("new", !!u.available);
    b.title = u.available ? `새 버전 v${u.latest} (지금 v${u.current})` : `지금 버전 v${u.current}`;
    // 새 버전 안내: 버전 버튼을 누르지 않아도 오른쪽 아래에 뜬다. '나중에'는 같은 버전을 6시간 동안 숨김
    const hideUntil = (S.updLater || {})[u.latest] || 0;
    const show = !!u.available && u.installable !== false && Date.now() > hideUntil && !$("#updDialog").open;
    const t = $("#updToast");
    if (show) {
      $("#utTitle").textContent = `새 버전 v${u.latest} 이 있습니다 (지금 v${u.current})`;
      $("#utNotes").textContent = (u.notes || "업데이트를 누르면 내용을 확인한 뒤 설치합니다") + updHow(u);
    }
    // 지난 업데이트가 시작 점검을 통과하지 못해 되돌려졌으면 한 번 알림 (설치 점검 안내 자리)
    if (u.notice && !S.updNoticeShown) {
      S.updNoticeShown = true;
      renderFix({ ...u, issues: [u.notice] });
      $("#fxTitle").textContent = "업데이트를 되돌렸습니다";
      $("#fxGo").hidden = true;
    }
    if (show && t.hidden) { t.hidden = false; requestAnimationFrame(() => t.classList.add("in")); }
    else if (!show && !t.hidden) { t.classList.remove("in"); setTimeout(() => { t.hidden = true; }, 300); }
  }
  // 이번 업데이트가 어떻게 설치되는지 한 줄 (화면만 → 다시 켜지 않음 / 설치 파일 미리 받아 둠)
  function updHow(u) {
    // 12-25 자동 업데이트: 켜져 있으면 왜 아직 설치하지 않았는지 (PC 사용 중 · 장이 열려 있음 등) 같이 보여 준다
    const auto = u.auto && u.auto_why && !/없음|꺼짐|설치 중/.test(u.auto_why) ? ` · 자동 설치 대기: ${u.auto_why}` : "";
    if (u.ui_only) return " · 화면만 바뀜: 다시 켜지 않고 바로 적용 (매매는 그대로)" + auto;
    if (auto) return auto;
    if (u.prefetched) return " · 설치 파일을 미리 받아 둬서 바로 설치됩니다";
    return "";
  }
  // 설치 점검: 빠지거나 깨진 파일이 있으면 '다시 설치' (같은 버전이라도 최신 설치 파일로)
  let fixArm = null, fixHidden = false;
  function renderFix(u) {
    const t = $("#fixToast"), iss = (u && u.issues) || [];
    if (!iss.length || fixHidden) { t.hidden = true; t.classList.remove("in"); return; }
    $("#fxTitle").textContent = `설치 점검: 문제 ${iss.length}건`;
    $("#fxNotes").textContent = iss.join(" · ");
    $("#fxGo").hidden = u.installable === false;
    if (t.hidden) { t.hidden = false; requestAnimationFrame(() => t.classList.add("in")); }
  }
  $("#fxGo").addEventListener("click", async () => {
    const b = $("#fxGo");
    if (updLock) return;
    if (!fixArm) { b.textContent = "한 번 더 누르면 설치"; fixArm = setTimeout(() => { fixArm = null; b.textContent = "다시 설치"; }, 5000); return; }
    clearTimeout(fixArm); fixArm = null; lockUpdate(true); b.textContent = "설치 파일 받는 중…";
    const r = await fetch(`/api/update?t=${T}&now=1&force=1`, { method: "POST" }).then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
    $("#fxNotes").textContent = r.msg || "";
    if (!r.ok) { lockUpdate(false); b.textContent = "다시 설치"; }
    else { updStarted = true; lockUpdate(true, "설치 중…"); b.textContent = "설치 중… 곧 다시 켜집니다"; }
  });
  $("#fxLater").addEventListener("click", () => { fixHidden = true; renderFix(null); });
  $("#utGo").addEventListener("click", () => { if (updLock) return; $("#updToast").classList.remove("in"); $("#updToast").hidden = true; $("#btnUpdate").click(); });
  $("#utLater").addEventListener("click", () => {
    S.updLater = { ...(S.updLater || {}), [UPD && UPD.latest]: Date.now() + 6 * 3600e3 };
    $("#updToast").classList.remove("in"); setTimeout(() => { $("#updToast").hidden = true; }, 300);
  });
  setInterval(() => { if ($("#lock").hidden) checkUpdate(); }, 5 * 60e3);
  $("#btnUpdate").addEventListener("click", async () => {
    if (updStarted) {                              // 이미 설치를 시작함: 진행 상황만 보여 줌
      $("#updTitle").textContent = "업데이트를 설치하는 중입니다";
      $("#updMsg").textContent = "프로그램이 곧 꺼졌다가 새 버전으로 다시 켜집니다. 버튼을 다시 누르지 않아도 됩니다.";
      $("#updOk").hidden = true; $("#updNotes").hidden = true;
      if (!$("#updDialog").open) $("#updDialog").showModal();
      return;
    }
    await checkUpdate(true);
    const u = UPD || {};
    $("#updMsg").textContent = u.pending ? "보유가 정리되거나 장이 끝나면 자동으로 설치하도록 예약되어 있습니다." : "";
    $("#updOk").dataset.now = u.pending ? "1" : "";
    $("#updOk").textContent = u.pending ? "그래도 지금 설치" : "지금 업데이트";
    $("#updOk").hidden = !(u.available && u.installable);
    $("#updNotes").hidden = !(u.available && u.notes);
    $("#updNotes").textContent = u.notes ? `바뀐 점: ${u.notes}` : "";
    if (u.available && u.installable && !u.pending) $("#updMsg").textContent = updHow(u).replace(/^ · /, "");
    if (u.available && u.installable) {
      $("#updTitle").textContent = `새 버전 v${u.latest} 이 있습니다 (지금 v${u.current})`;
    } else if (u.available) {
      $("#updTitle").textContent = `새 버전 v${u.latest} 이 있습니다`;
      $("#updMsg").textContent = "이 실행 파일은 자동 설치를 지원하지 않습니다. 설치 파일(DaytradeBot-Setup.exe)로 설치하면 다음부터 버튼 하나로 업데이트됩니다.";
    } else {
      $("#updTitle").textContent = u.current === "dev" ? "개발용 빌드입니다" : `최신 버전입니다 (v${u.current})`;
      $("#updMsg").textContent = u.error || "";
    }
    $("#updDialog").showModal();
  });
  $("#updCancel").addEventListener("click", () => $("#updDialog").close());
  $("#updForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (updLock || updStarted) return;             // 엔터·두 번 클릭으로 다시 보내지 않게
    const now = $("#updOk").dataset.now === "1";
    lockUpdate(true);
    $("#updMsg").textContent = UPD && UPD.ui_only ? "화면 파일을 받는 중…"
      : UPD && UPD.prefetched ? "설치를 시작합니다…" : "설치 파일을 받는 중… (몇십 초 걸릴 수 있습니다)";
    const r = await fetch(`/api/update?t=${T}${now ? "&now=1" : ""}`, { method: "POST" }).then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
    $("#updMsg").textContent = r.msg || "";
    if (r.ok && !r.pending) {                      // 설치 시작됨(또는 화면 새로 고침): 끝까지 잠가 둠
      updStarted = true;
      lockUpdate(true, r.reload ? "화면 업데이트 중…" : "설치 중…");
      $("#updOk").textContent = r.reload ? "새로 불러오는 중…" : "설치 중… 곧 다시 켜집니다";
    } else lockUpdate(false);
    // 장중 보유 중이면 '보유 정리 후 자동 설치'로 예약된다. 그래도 지금 설치하려면 한 번 더
    if (r.pending) { $("#updOk").dataset.now = "1"; $("#updOk").textContent = "그래도 지금 설치"; }
    if (!r.ok) { $("#updOk").hidden = true; checkUpdate(); }
    if (r.ok && r.reload) {                       // 화면만 업데이트: 창만 새로 불러옴 (서버·매매는 그대로)
      $("#updOk").hidden = true;
      setTimeout(() => { document.body.classList.add("leaving"); setTimeout(() => location.reload(), 260); }, 900);
    }
  });

  // ------------------------------------------------------------ 키보드 단축키
  // ↑↓ 감시 종목 이동 · Home/End 처음/끝 · ←→ 또는 1/2 국내/미국 · P 보유 종목 차례로 · ? 단축키 도움말
  // (매매에 영향을 주는 정지·포지션 종료는 실수 방지를 위해 단축키를 두지 않음)
  function moveSel(delta, toEnd) {
    const rows = [...document.querySelectorAll("#watch .row")];
    if (!rows.length) return;
    let i = rows.findIndex((r) => r.dataset.sym === S.selected);
    if (toEnd === "home") i = 0; else if (toEnd === "end") i = rows.length - 1;
    else i = i < 0 ? 0 : Math.max(0, Math.min(rows.length - 1, i + delta));
    select(rows[i].dataset.sym);
    rows[i].scrollIntoView({ block: "nearest" });
  }
  function cycleHeld() {
    const held = (S.snap?.positions || []).map((p) => p.symbol);
    if (!held.length) return;
    const i = held.indexOf(S.selected);
    select(held[(i + 1) % held.length]);
  }
  document.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (document.querySelector("dialog[open]") || !$("#lock").hidden) return;
    const ae = document.activeElement;
    if (ae && /^(INPUT|TEXTAREA|SELECT)$/.test(ae.tagName) && ae.offsetParent !== null) return;
    const k = e.key;
    if (["coin", "dash", "hold", "cspot", "cfut"].includes(S.view) && !["0", "1", "2", "3", "4", "ArrowLeft", "ArrowRight", "?"].includes(k)) return;
    if (k === "ArrowDown" || k === "j") { e.preventDefault(); moveSel(1); }
    else if (k === "ArrowUp" || k === "k") { e.preventDefault(); moveSel(-1); }
    else if (k === "Home") { e.preventDefault(); moveSel(0, "home"); }
    else if (k === "End") { e.preventDefault(); moveSel(0, "end"); }
    else if (k === "ArrowLeft" || k === "1") { if (S.markets.some((m) => m.market === "KR")) switchMarket("KR"); }
    else if (k === "ArrowRight" || k === "2") { if (S.markets.some((m) => m.market === "US")) switchMarket("US"); }
    else if (k === "3") showView("coin");
    else if (k === "4") showView("hold");
    else if (k === "0") showView("dash");
    else if (k === "p" || k === "P") cycleHeld();
    else if (k === "?") $("#keysDialog").showModal();
  });

  $("#keysBtn").addEventListener("click", () => $("#keysDialog").showModal());

  // ------------------------------------------------------------ 설정 → 주문 테스트 (사용자가 직접 실행)
  const TEST_DEF = { KR: ["114800", "KODEX 인버스 · 1주 약 1,300원 · ETF 라 매도 거래세 없음"], US: ["F", "Ford · 1주 약 $12"] };
  const OPEN_PH = ["OPENING", "TRADING", "NO_NEW_ENTRY", "LIQUIDATION"];
  let tstArmTimer = null, tstRunning = false;
  function tstState() {
    const s = S.snap || {};
    const why = S.lock !== false ? "실거래 잠금이 켜져 있어 할 수 없습니다."
      : s.mode !== "live" ? "실거래 모드에서만 할 수 있습니다. 페이퍼는 가상 체결이라 실제 주문 경로를 거치지 않습니다."
      : !OPEN_PH.includes(s.phase) ? `정규장 시간에만 할 수 있습니다 (지금: ${s.phase_label || "-"}).` : "";
    return why;
  }
  function tstRefresh() {
    // 12-23: 동전주 탭(KR_N·US_N)에서 설정을 누르면 TEST_DEF[m] 이 없어 오류 → 설정 창이 안 열렸다. 기본 시장으로 본다
    const m0 = String(S.market || "KR").replace(/_N$/, ""), m = TEST_DEF[m0] ? m0 : "KR";
    $("#tstMarket").textContent = (m === "US" ? "미국" : "국내") + "  (다른 시장은 위 탭을 바꾼 뒤)";
    if (!$("#tstSym").value || $("#tstSym").dataset.m !== m) { $("#tstSym").value = TEST_DEF[m][0]; $("#tstSym").dataset.m = m; }
    const why = tstState();
    $("#tstHint").textContent = why || ($("#tstSym").value.toUpperCase() === TEST_DEF[m][0] ? TEST_DEF[m][1] : "매수 후 바로 매도하므로 호가 차이만큼 아주 작은 손실이 날 수 있습니다.");
    $("#tstHint").className = "muted set-hint" + (why ? " warn" : "");
    $("#tstBtn").disabled = !!why || tstRunning;
  }
  function tstDisarm() { clearTimeout(tstArmTimer); $("#tstBtn").classList.remove("armed"); $("#tstBtn").textContent = "1주 사고 바로 팔기"; }
  $("#btnSettings").addEventListener("click", () => {
    // 한 칸이 오류가 나도 설정 창은 열리게 (12-23: 한 함수 오류로 창 전체가 안 열렸다)
    const safe = (f) => { try { const r = f(); if (r && r.catch) r.catch((e) => jsErr(e, "settings")); } catch (e) { jsErr(e, "settings"); } };
    safe(() => { if (!tstRunning) { $("#tstSteps").innerHTML = ""; $("#tstMsg").textContent = ""; $("#tstMsg").className = "tst-msg"; } });
    [tstDisarm, tstRefresh, rstDisarm, () => { $("#rstMsg").textContent = ""; }, lkRefresh, () => tgSay(""), tgRefresh, () => aiSay(""),
      aiRefresh, upRefresh, mmRefresh, pvRefresh, ipLoad, () => pcSay(""), pcRefresh].forEach(safe);
    if (!$("#setDialog").open) $("#setDialog").showModal();
  });
  $("#tstSym").addEventListener("input", () => { tstDisarm(); tstRefresh(); });
  $("#setDialog").addEventListener("close", tstDisarm);
  $("#tstBtn").addEventListener("click", async () => {
    const b = $("#tstBtn");
    if (tstState() || tstRunning) return tstRefresh();
    if (!b.classList.contains("armed")) {           // 실수 방지: 한 번 더 눌러야 실제 주문
      b.classList.add("armed"); b.textContent = "한 번 더 누르면 실제로 주문합니다";
      tstArmTimer = setTimeout(tstDisarm, 5000);
      return;
    }
    tstDisarm();
    tstRunning = true; b.disabled = true; b.textContent = "주문 중… (최대 1분)";
    const ol = $("#tstSteps"); ol.innerHTML = '<li class="run">토스에 주문을 보내는 중</li>';
    $("#tstMsg").textContent = ""; $("#tstMsg").className = "tst-msg";
    const sym = $("#tstSym").value.trim().toUpperCase();
    const r = await api("test_order", sym).catch(() => ({ ok: false, msg: "연결 오류" }));
    tstRunning = false; b.textContent = "1주 사고 바로 팔기";
    ol.innerHTML = "";
    (r.steps || []).forEach((t, i) => { const li = document.createElement("li"); li.textContent = t; li.style.animationDelay = i * 60 + "ms"; ol.appendChild(li); });
    $("#tstMsg").textContent = r.msg || (r.ok ? "정상" : "실패");
    $("#tstMsg").className = "tst-msg " + (r.ok ? "ok" : "bad");
    tstRefresh();
  });

  // ------------------------------------------------------------ 실거래 잠금 (위쪽 표시 · 설정 스위치)
  function lkSay(msg, bad) { $("#lkHint").textContent = msg || ""; $("#lkHint").className = "muted set-hint" + (bad ? " warn" : msg ? " good" : ""); }
  function lkAsk(open) {
    $("#lkOpen").classList.toggle("in", open); $("#lkOpen").inert = !open;
    $("#lkWord").value = ""; $("#lkGo").disabled = true;
    if (open) setTimeout(() => $("#lkWord").focus(), 60);
  }
  function lkRender() {
    const on = S.lock !== false, known = S.lock !== undefined, c = $("#lkChip");
    c.hidden = !known;
    c.classList.toggle("off", !on);
    $("#lkTxt").textContent = on ? "실거래 잠금" : "실거래 가능";
    c.title = on ? "실거래 잠금 켜짐: 실제 매수는 나가지 않고 가상 매매만 합니다 (누르면 설정)"
      : "실거래 잠금 꺼짐: 실제 매수가 나갈 수 있습니다 (누르면 설정에서 다시 잠글 수 있습니다)";
    $("#lkBadge").textContent = !known ? "확인 중" : on ? "켜짐" : "꺼짐"; $("#lkBadge").className = "sv-badge" + (known && on ? " on" : "");
    $("#lkBtn").setAttribute("aria-checked", String(on)); $("#lkBtn").classList.toggle("on", on);
    $("#lkState").textContent = on ? "잠겨 있음" : "풀려 있음";
    $("#lkSub").textContent = on ? "실제 매수 안 함" : "실제 매수가 나갈 수 있음";
  }
  function lkSet(v) { if (!v || typeof v.on !== "boolean" || S.lock === v.on) return; S.lock = v.on; lkRender(); if (S.snap) renderTop(S.snap); }
  async function lkRefresh() {
    lkSay(""); lkAsk(false); lkRender();
    lkSet(await fetch(`/api/live_lock?t=${T}`).then((x) => x.json()).catch(() => null));
  }
  async function lkPost(body) {
    const b = $("#lkBtn"); b.disabled = true; $("#lkGo").disabled = true;
    const r = await fetch(`/api/live_lock?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
      .then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류: 바뀌지 않았을 수 있습니다" }));
    b.disabled = false;
    lkSet(r); lkSay(r.msg, !r.ok);
    if (r.ok) lkAsk(false); else $("#lkGo").disabled = $("#lkWord").value.trim() !== "해제";
  }
  $("#lkBtn").addEventListener("click", () => {
    if (S.lock === false) return lkPost({ on: true });              // 잠그는 것은 바로
    lkSay(""); lkAsk(!$("#lkOpen").classList.contains("in"));        // 푸는 것은 확인 문구까지
  });
  $("#lkWord").addEventListener("input", () => { $("#lkGo").disabled = $("#lkWord").value.trim() !== "해제"; });
  $("#lkWord").addEventListener("keydown", (e) => { if (e.key === "Enter") e.preventDefault(); });   // 엔터로 창이 닫히거나 풀리지 않게
  $("#lkGo").addEventListener("click", () => lkPost({ on: false, confirm: $("#lkWord").value.trim() }));
  $("#lkNo").addEventListener("click", () => lkAsk(false));
  $("#lkChip").addEventListener("click", () => { $("#btnSettings").click(); $("#setDialog").scrollTop = 0; });

  // ------------------------------------------------------------ 설정 → PC 운영 (자동 업데이트 · 자동 실행 · 백업) 12-25
  const pcPost = (body) => fetch(`/api/pc?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
    .then((r) => r.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
  function pcSay(msg, bad) { $("#pcMsg").textContent = msg || ""; $("#pcMsg").className = "muted set-hint" + (bad ? " warn" : msg ? " good" : ""); }
  function pcApply(r) {
    if (!r || r.auto_update === undefined) return;
    $("#pcAuto").checked = !!r.auto_update;
    $("#pcAuto").disabled = r.installable === false;
    const as = r.autostart || {};
    $("#pcStart").checked = !!as.on; $("#pcStart").disabled = !as.supported;
    $("#pcStartHint").textContent = !as.supported ? "설치판(Windows)에서만 쓸 수 있습니다."
      : as.on && !as.tray ? "켜져 있습니다 (설치할 때 고른 방식: 로그인하면 창이 열립니다). 껐다 켜면 창 없이 트레이에서 시작합니다."
        : "로그인하면 창 없이 트레이(숨겨진 아이콘)에서 시작합니다. PC 를 다시 켠 뒤 앱을 켜지 않아 기록이 비는 일을 막습니다.";
    const bk = r.backup || {}, kb = (x) => (x >= 1048576 ? (x / 1048576).toFixed(1) + "MB" : Math.max(1, Math.round(x / 1024)) + "KB");
    $("#pcBackupHint").textContent = "하루 한 번 장이 끝난 뒤와 업데이트 직전에 거래·주문·설정·검증 결과를 묶어 둡니다 (최근 " + (bk.keep || 20) + "개 보관, 키 파일은 넣지 않음). "
      + (bk.last ? `마지막 백업 ${bk.last.at} · ${kb(bk.last.size)} · 모두 ${bk.n}개` : "아직 백업이 없습니다.");
  }
  async function pcRefresh() { pcApply(await fetch(`/api/pc?t=${T}`).then((x) => x.json()).catch(() => null)); }
  $("#pcAuto").addEventListener("change", async (ev) => { const r = await pcPost({ action: "auto_update", on: ev.target.checked }); pcApply(r); pcSay(r.msg, !r.ok); });
  $("#pcStart").addEventListener("change", async (ev) => { const r = await pcPost({ action: "autostart", on: ev.target.checked }); pcApply(r); pcSay(r.msg, !r.ok); if (!r.ok) pcRefresh(); });
  $("#pcBackup").addEventListener("click", async () => {
    const b = $("#pcBackup"); b.disabled = true; pcSay("백업하는 중…");
    const r = await pcPost({ action: "backup" });
    b.disabled = false; pcApply(r); pcSay(r.msg, !r.ok);
  });

  // ------------------------------------------------------------ 설정 → 텔레그램 알림
  const tgPost = (body) => fetch(`/api/telegram?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
    .then((r) => r.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
  function tgSay(msg, bad) { $("#tgHint").textContent = msg || ""; $("#tgHint").className = "muted set-hint" + (bad ? " warn" : msg ? " good" : ""); }
  async function tgRefresh() {
    const r = await fetch(`/api/telegram?t=${T}`).then((x) => x.json()).catch(() => null);
    if (!r) return;
    $("#tgBadge").textContent = r.enabled ? "연결됨" : "미설정"; $("#tgBadge").className = "sv-badge" + (r.enabled ? " on" : "");
    $("#tgToken").placeholder = r.token ? `저장된 토큰 ${r.token} (바꿀 때만 입력)` : "123456789:ABC...";
    $("#tgChat").placeholder = r.chat ? `저장됨 ${r.chat}` : "";
    $("#tgTest").hidden = !r.enabled;
    $("#tgDetail").checked = !!r.detail;
    tgKinds(r.kinds || []);
    $("#tgPw").closest(".set-row").hidden = !r.pw;               // 시작 암호는 Windows 암호화를 못 쓰는 PC 에서만
    if (!$("#tgHint").textContent) tgSay(r.enabled ? (r.mode === "demo" ? "데모 모드에서는 알림을 보내지 않습니다 (페이퍼·실거래에서 발송)" : "") : "");
  }
  $("#tgFind").addEventListener("click", async () => {
    const b = $("#tgFind"); b.disabled = true; tgSay("찾는 중…");
    const r = await tgPost({ action: "find", token: $("#tgToken").value.trim() });
    b.disabled = false;
    if (!r.ok) return tgSay(r.msg, true);
    $("#tgChat").value = r.chats[0].id;
    tgSay(r.chats.length > 1 ? `대화방 ${r.chats.length}개: ${r.chats.map((c) => `${c.name || "이름 없음"} ${c.id}`).join(", ")} · 첫 번째를 넣었습니다` : `${r.chats[0].name || "대화방"} (${r.chats[0].id}) 을 찾았습니다. 저장을 누르세요`);
  });
  $("#tgSave").addEventListener("click", async () => {
    const b = $("#tgSave"); b.disabled = true; tgSay("연결 메시지를 보내는 중…");
    const r = await tgPost({ action: "save", token: $("#tgToken").value.trim(), chat_id: $("#tgChat").value.trim(), password: $("#tgPw").value });
    b.disabled = false; $("#tgPw").value = "";
    if (r.ok) { $("#tgToken").value = ""; $("#tgChat").value = ""; }
    tgSay(r.msg, !r.ok); tgRefresh();
  });
  function tgKinds(list) {                          // 알림 종류별 받기/안 받기 (12-23)
    const box = $("#tgKinds");
    box.innerHTML = list.map((k) => `<label class="set-row tg-switch"><span>${escapeHtml(k.label)}</span>`
      + `<input type="checkbox" data-kind="${escapeHtml(k.kind)}" ${k.on ? "checked" : ""}></label>`).join("");
  }
  $("#tgKinds").addEventListener("change", async (ev) => {
    const el = ev.target.closest("input[data-kind]");
    if (!el) return;
    const r = await tgPost({ action: "mute", kind: el.dataset.kind, on: el.checked });
    if (r.ok) { tgKinds(r.kinds || []); tgSay(el.checked ? "이 알림을 다시 받습니다" : "이 알림은 텔레그램으로 보내지 않습니다 (앱 기록에는 남음)"); }
    else { el.checked = !el.checked; tgSay(r.msg, true); }
  });
  $("#tgDetail").addEventListener("change", async (ev) => {
    const r = await tgPost({ action: "detail", on: ev.target.checked });
    tgSay(r.ok ? (ev.target.checked ? "자세한 알림을 켰습니다" : "꼭 필요한 알림만 보냅니다") : r.msg, !r.ok);
  });
  $("#tgTest").addEventListener("click", async () => { const r = await tgPost({ action: "test" }); tgSay(r.ok ? "시험 메시지를 보냈습니다" : r.msg, !r.ok); });

  // ------------------------------------------------------------ 설정 → AI · 재료 (Claude API, DART, 네이버, SEC)
  const aiPost = (body) => fetch(`/api/intel?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
    .then((r) => r.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
  // 업비트 (코인 현물 실거래)
  const upPost = (body) => fetch(`/api/upbit?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
    .then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
  function upSay(msg, bad) { $("#upHint").textContent = msg || ""; $("#upHint").className = "muted set-hint" + (bad ? " warn" : msg ? " good" : ""); }
  async function upRefresh() {
    const r = await fetch(`/api/upbit?t=${T}`).then((x) => x.json()).catch(() => null);
    if (!r) return;
    $("#upBadge").textContent = r.verified ? "연결됨" : r.ready ? "확인 필요" : "미설정"; $("#upBadge").className = "sv-badge" + (r.verified ? " on" : "");
    $("#upAccess").placeholder = r.access ? `저장됨 ${r.access} (바꿀 때만 입력)` : "";
    $("#upTest").hidden = !r.ready;
  }
  $("#upSave").addEventListener("click", async () => {
    const b = $("#upSave"); b.disabled = true; upSay("저장하고 확인하는 중…");
    const r = await upPost({ access: $("#upAccess").value.trim(), secret: $("#upSecret").value.trim() });
    b.disabled = false; $("#upAccess").value = ""; $("#upSecret").value = "";
    upSay(r.msg, !r.ok); upRefresh();
  });
  $("#upTest").addEventListener("click", async () => {
    const b = $("#upTest"); b.disabled = true; upSay("확인하는 중…");
    const r = await upPost({ action: "test" }); b.disabled = false; upSay(r.msg, !r.ok); upRefresh();
  });
  function aiSay(msg, bad) { $("#aiHint").textContent = msg || ""; $("#aiHint").className = "muted set-hint" + (bad ? " warn" : msg ? " good" : ""); }
  async function aiRefresh() {
    const r = await fetch(`/api/intel?t=${T}`).then((x) => x.json()).catch(() => null);
    if (!r || !r.keys) return;
    const k = r.keys, cerr = Object.values(r.markets || {}).map((m) => m.claude_error).find((x) => x);
    const on = !!k.anthropic && !cerr;
    $("#aiBadge").textContent = !k.anthropic ? "미설정" : cerr ? "확인 필요" : "연결됨";
    $("#aiBadge").className = "sv-badge" + (on ? " on" : "");
    $("#aiBadge").title = !k.anthropic ? "Claude API 키를 넣어 주세요" : cerr ? `Claude: ${cerr}` : "Claude API 연결됨"
      + `${k.dart ? " · 국내 공시" : ""}${k.naver_id ? " · 국내 뉴스" : ""}${r.sec_email ? " · 미국 공시" : ""}`;
    const ph = (el, v, d) => { $(el).placeholder = v ? `저장됨 ${v} (바꿀 때만 입력)` : d; };
    ph("#aiAnth", k.anthropic, "sk-ant-..."); ph("#aiDart", k.dart, "국내 공시 (40자)"); ph("#aiNid", k.naver_id, "국내 뉴스"); ph("#aiNsec", k.naver_secret, "");
    $("#aiSec2").value = r.sec_email || ""; $("#aiBudget").value = Number(r.budget) > 0 ? r.budget : "";
    $("#aiPw").closest(".set-row").hidden = !r.pw;
    $("#aiMat").checked = !!r.materials; $("#aiCand").checked = !!r.candidates;
    const u = r.usage || {};
    $("#aiUsage").textContent = `오늘 ${u.calls || 0}번 · $${(u.usd || 0).toFixed(3)}`;
    const errs = Object.values(r.markets || {}).flatMap((m) => m.errors || []);
    if (!$("#aiHint").textContent && errs.length) aiSay(errs.join(" · "), true);
  }
  $("#aiSave").addEventListener("click", async () => {
    const b = $("#aiSave"); b.disabled = true; aiSay("저장하는 중…");
    const r = await aiPost({ action: "save", anthropic_api_key: $("#aiAnth").value.trim(), dart_api_key: $("#aiDart").value.trim(),
      naver_client_id: $("#aiNid").value.trim(), naver_client_secret: $("#aiNsec").value.trim(), sec_email: $("#aiSec2").value.trim(),
      budget: $("#aiBudget").value, materials: $("#aiMat").checked, candidates: $("#aiCand").checked, password: $("#aiPw").value });
    b.disabled = false; $("#aiPw").value = "";
    if (r.ok) ["#aiAnth", "#aiDart", "#aiNid", "#aiNsec"].forEach((x) => { $(x).value = ""; });
    aiSay(r.msg, !r.ok); aiRefresh();
  });
  $("#aiTest").addEventListener("click", async () => {
    const b = $("#aiTest"); b.disabled = true; aiSay("확인하는 중… (Claude·공시·뉴스를 한 번씩 불러 봅니다)");
    const r = await aiPost({ action: "test" }); b.disabled = false; aiSay(r.msg, !r.ok); aiRefresh();
  });

  // ------------------------------------------------------------ 설정 → 페이퍼 (실거래와 따로, 시장마다)
  async function pvRefresh() {
    const st = await fetch(`/api/paper?t=${T}`).then((r) => (r.ok ? r.json() : {})).catch(() => ({}));
    const fmtCap = (r) => (r.capital == null ? "" : " · 가상 운용 " + (r.currency === "USD"
      ? "$" + Number(r.capital).toLocaleString("en-US", { maximumFractionDigits: 2 })
      : Math.round(r.capital).toLocaleString("ko-KR") + "원"));
    const notes = [];
    ["KR", "US", "COIN"].forEach((m) => {
      const r = st[m];
      $("#pv" + m).textContent = !r ? "-" : r.whole ? "전체가 페이퍼로 실행 중" + fmtCap(r)
        : r.on ? "항상 실행 중" + fmtCap(r) : "다시 켜는 중";
      if (r && !r.on) notes.push(r.msg);
      const x = (S.markets || []).find((y) => y.market === m);
      if (x && r && !r.whole) x.paper_on = !!r.on;
    });
    $("#pvHint").textContent = notes.join(" · ") || "가상 운용 금액은 페이퍼 화면의 '운용 금액'을 눌러 바꿉니다. 실거래 금액은 그대로입니다.";
  }

  // ------------------------------------------------------------ 설정 → 시장별 모드 (미국만 페이퍼)
  function mmRefresh() {
    const us = (S.states || {}).US, kr = (S.states || {}).KR;
    const usPaper = !!(us && kr && kr.mode === "live" && us.mode === "paper");
    document.querySelectorAll(".mm-opts button").forEach((b) => b.classList.toggle("sel", (b.dataset.us === "paper") === usPaper));
    $("#mmHint").textContent = !kr ? "" : kr.mode !== "live" ? "지금은 전체가 페이퍼입니다. 실거래로 바꾸면 여기서 고른 대로 미국이 움직입니다."
      : usPaper ? "국내는 실거래, 미국은 가상으로 매매 중입니다." : "국내·미국 모두 실거래입니다.";
  }
  document.querySelectorAll(".mm-opts button").forEach((b) => b.addEventListener("click", async () => {
    const paper = b.dataset.us === "paper";
    $("#mmHint").textContent = "바꾸는 중… (실거래 중이면 엔진을 다시 띄웁니다)";
    const r = await fetch(`/api/market_mode?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ market: "US", paper }) })
      .then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
    $("#mmHint").textContent = r.msg || (r.ok ? "바꿨습니다" : "바꾸지 못했습니다");
    if (r.ok) document.querySelectorAll(".mm-opts button").forEach((x) => x.classList.toggle("sel", (x.dataset.us === "paper") === !!r.us_paper));
  }));

  // ------------------------------------------------------------ 설정 → 가상 기록 초기화 (항목마다 버튼, 두 번 눌러야 실행)
  // 주식 대상: 그 시장 전체가 페이퍼면 그 엔진, 실거래 옆 페이퍼가 켜져 있으면 그 페이퍼
  const rstKey = (m) => (["paper", "demo"].includes(((S.states || {})[m] || {}).mode) ? m : paperOn(m) ? m + "_P" : null);
  const cmdPost = (body) => fetch(`/api/cmd?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
    .then((r) => r.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
  const jsonPost = (url, body) => fetch(`${url}?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
    .then((r) => r.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
  const RST = [
    { id: "KR", label: "국내 주식", sub: "실거래 옆 페이퍼 (또는 전체 페이퍼)",
      key: () => rstKey("KR"), why: "실거래만 돌고 있어 지울 가상 기록이 없습니다",
      run: async () => { const r = await cmdPost({ cmd: "reset_paper", market: rstKey("KR"), arg: { saver: false } }); return r.ok ? `${r.trades}건` : r; } },
    { id: "US", label: "미국 주식", sub: "실거래 옆 페이퍼 (또는 전체 페이퍼)",
      key: () => rstKey("US"), why: "실거래만 돌고 있어 지울 가상 기록이 없습니다",
      run: async () => { const r = await cmdPost({ cmd: "reset_paper", market: rstKey("US"), arg: {} }); return r.ok ? `${r.trades}건` : r; } },
    { id: "KR_N", label: "국내 동전주", sub: "가상 매매",
      key: () => ((S.states.KR_N || {}).mode === "paper" ? "KR_N" : null), why: "실거래 중이거나 아직 켜지지 않았습니다",
      run: async () => { const r = await cmdPost({ cmd: "reset_paper", market: "KR_N", arg: {} }); return r.ok ? `${r.trades}건` : r; } },
    { id: "US_N", label: "미국 동전주", sub: "가상 매매",
      key: () => ((S.states.US_N || {}).mode === "paper" ? "US_N" : null), why: "실거래 중이거나 아직 켜지지 않았습니다",
      run: async () => { const r = await cmdPost({ cmd: "reset_paper", market: "US_N", arg: {} }); return r.ok ? `${r.trades}건` : r; } },
    { id: "KIMP", label: "김프", sub: "김프 헤지 · 테더 가상 매매", key: () => "KIMP",
      run: async () => { const r = await jsonPost("/api/coin", { reset: true }); if (S.view === "coin") pollCoin(); return r.ok ? `${r.n}건` : r; } },
    { id: "CSPOT", label: "코인 현물", sub: "가상 매매 중인 코인만 (실거래 코인은 그대로)", key: () => "CSPOT",
      run: async () => { const r = await jsonPost("/api/lane", { k: "spot", action: "reset" }); return r.ok ? r.msg : r; } },
    { id: "CFUT", label: "코인 선물", sub: "가상 매매", key: () => "CFUT",
      run: async () => { const r = await jsonPost("/api/lane", { k: "fut", action: "reset" }); return r.ok ? r.msg : r; } },
    { id: "SAVE", label: "장기 모으기", sub: "전체가 페이퍼일 때의 가상 모으기",
      key: () => (rstKey("KR") === "KR" ? "SAVE" : null), why: "실거래 모으기는 실제 계좌라 지우지 않습니다",
      run: async () => { const r = await cmdPost({ cmd: "save_config", market: "KR", arg: { reset: true } }); return r.ok ? "" : r; } },
  ];
  const rstArm = {};
  function rstRefresh() {
    const ul = $("#rstList");
    if (!ul.children.length) {
      RST.forEach((it) => {
        const li = document.createElement("li");
        li.dataset.id = it.id;
        li.innerHTML = `<span class="rst-t"><b>${it.label}</b><small></small></span><button type="button" class="btn danger rst-b">초기화</button>`;
        li.querySelector("button").addEventListener("click", () => rstClick(it, li));
        ul.appendChild(li);
      });
    }
    RST.forEach((it) => {
      const li = ul.querySelector(`li[data-id="${it.id}"]`);
      const ok = !!it.key();
      li.classList.toggle("off", !ok);
      li.querySelector("button").disabled = !ok;
      if (!rstArm[it.id]) li.querySelector("small").textContent = ok ? it.sub : it.why || it.sub;
    });
  }
  function rstDisarm(id) {
    const ids = id ? [id] : Object.keys(rstArm);
    ids.forEach((k) => {
      clearTimeout(rstArm[k]); delete rstArm[k];
      const li = $("#rstList").querySelector(`li[data-id="${k}"]`);
      if (li) { const b = li.querySelector("button"); b.classList.remove("armed"); b.textContent = "초기화"; }
    });
    rstRefresh();
  }
  async function rstClick(it, li) {
    const b = li.querySelector("button");
    if (!rstArm[it.id]) {
      rstDisarm();
      b.classList.add("armed"); b.textContent = "한 번 더";
      li.querySelector("small").textContent = "한 번 더 누르면 지웁니다 (되돌릴 수 없음)";
      rstArm[it.id] = setTimeout(() => rstDisarm(it.id), 5000);
      return;
    }
    rstDisarm(it.id); b.disabled = true;
    const r = await it.run();
    const bad = r && typeof r === "object";
    $("#rstMsg").textContent = bad ? `${it.label}: ${r.msg || "실패"}` : `${it.label} 초기화했습니다${r ? ` (${r})` : ""}`;
    $("#rstMsg").className = "tst-msg " + (bad ? "bad" : "ok");
    D.key = ""; pollDash(); rstRefresh();
  }

  // ------------------------------------------------------------ 설정 → 대기 자금 모으기 (국내, 기본 꺼짐)
  const svState = () => (S.states && S.states.KR && S.states.KR.save) || null;
  let svArm = null, svDirty = false;
  async function svApi(arg) {
    const r = await fetch(`/api/cmd?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cmd: "save_config", arg, market: "KR" }) });
    return r.json();
  }
  // 12-09: '직접 정하기' 삭제 → 종목·금액은 프로그램이 정한다 (지수·금 세 종목 똑같이, 하루 금액은 자산 배분 목표로 자동)
  function svForm() { return { auto: true }; }
  function svRefresh(force) {
    const v = svState();
    if (!v) { $("#svHint").textContent = "국내 시장 엔진이 시작되면 쓸 수 있습니다."; $("#svBtn").disabled = true; return; }
    $("#svBtn").disabled = false;
    const live = S.states.KR.mode === "live";
    $("#svBadge").textContent = v.on ? (live ? "켜짐 · 실제 매수" : "켜짐 · 가상") : "꺼짐";
    $("#svBadge").className = "sv-badge" + (v.on ? " on" : "");
    $("#svKind").textContent = live ? "실거래" : "가상";
    renderHold(v);
    const cash = v.on && v.cash ? v.cash.msg : "";                     // 12-23: 사기 전 계좌 돈이 모자라면 입금 안내
    $("#svHint").textContent = v.on ? (cash || v.note || "매 거래일 10시 이후에 살 수 있는지 확인합니다") : "";      // 멈춤 안내는 위 '지금 계획'에 한 번만
    $("#svHint").className = "muted set-hint" + (cash ? " warn" : "");
    const mp = v.on && v.month ? v.month : null;                        // 이번 달 입금 계획 (12-23)
    $("#svMonth").hidden = !(mp && mp.text);                             // 12-25: 실제로 사게 될 것만 세고, 살 차례가 없으면 다음 매수 예상
    if (mp && mp.text) {
      $("#svMonth").textContent = mp.text;
      $("#svMonth").className = "muted set-hint" + (mp.deposit > 0 ? " warn" : "");
    }
    if (!svArm) { $("#svBtn").textContent = v.on ? "멈추기" : "다시 시작"; $("#svBtn").className = "btn wide" + (v.on ? "" : " arm"); }
    svAmtRender(v);
  }
  // 하루 금액: 자동 / 직접 (12-25: 자동 금액이 작으면 몇 달 동안 살 차례가 없어 직접 정할 수 있게 되살림)
  let svAmtEdit = false, svAmtArm = null;
  function svAmtRender(v) {
    const manual = !!v.manual, edit = manual || svAmtEdit;
    $("#svAmtSeg").querySelectorAll("button").forEach((b) => b.classList.toggle("on", (b.dataset.a === "manual") === edit));
    $("#svAmtBox").hidden = !edit;
    const inp = $("#svAmtIn");
    if (edit && document.activeElement !== inp && !svAmtArm && (!inp.value || !svAmtEdit)) inp.value = Math.round(v.amount || 0);
    if (!svAmtArm) $("#svAmtGo").textContent = "적용";
    const h = $("#svAmtHint");
    if (!h.dataset.keep) { h.hidden = !edit || manual; h.textContent = "금액을 넣고 적용을 누르면 그 금액으로 고정됩니다 (1,000원 ~ 1,000,000원, 천 원 단위). 자동을 누르면 프로그램이 다시 정합니다."; h.className = "muted set-hint"; }
  }
  function svAmtSay(msg, bad) { const h = $("#svAmtHint"); h.dataset.keep = "1"; h.hidden = !msg; h.textContent = msg || ""; h.className = "muted set-hint" + (bad ? " warn" : " good"); setTimeout(() => { delete h.dataset.keep; svRefresh(); }, 6000); }
  $("#svAmtSeg").addEventListener("click", async (ev) => {
    const b = ev.target.closest("button"), v = svState();
    if (!b || !v) return;
    clearTimeout(svAmtArm); svAmtArm = null; $("#svAmtGo").classList.remove("armed");
    if (b.dataset.a === "manual") { svAmtEdit = true; $("#svAmtIn").value = Math.round(v.amount || 0); svAmtRender(v); $("#svAmtIn").focus(); $("#svAmtIn").select(); return; }
    svAmtEdit = false; $("#svAmtIn").value = "";
    if (v.manual) { if (await svSend({ auto: true })) svAmtSay("하루 금액을 다시 프로그램이 정합니다"); } else svAmtRender(v);
  });
  async function svAmtApply() {
    const v = svState(), b = $("#svAmtGo");
    if (!v) return;
    const raw = Number($("#svAmtIn").value), amt = Math.round(raw / 1000) * 1000;
    if (!Number.isFinite(raw) || amt < (v.min || 1000) || amt > (v.max || 1000000)) return svAmtSay("하루 금액은 1,000원 ~ 1,000,000원 사이로 넣어 주세요", true);
    $("#svAmtIn").value = amt;
    const live = S.states.KR && S.states.KR.mode === "live";
    if (live && v.on && !svAmtArm) {                 // 실거래로 사는 중이면 한 번 더 눌러야 바뀜
      b.textContent = `한 번 더: 하루 ${amt.toLocaleString("ko-KR")}원`; b.classList.add("armed");
      svAmtArm = setTimeout(() => { svAmtArm = null; b.classList.remove("armed"); b.textContent = "적용"; }, 5000);
      return;
    }
    clearTimeout(svAmtArm); svAmtArm = null; b.classList.remove("armed"); b.textContent = "적용";
    if (await svSend({ amount: amt, manual: true })) { svAmtEdit = false; svAmtSay(`하루 ${amt.toLocaleString("ko-KR")}원으로 정했습니다. 다음 매수 예상은 잠시 뒤 아래에 다시 계산됩니다`); }
  }
  $("#svAmtGo").addEventListener("click", svAmtApply);
  $("#svAmtIn").addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); svAmtApply(); } });
  $("#svAmtIn").addEventListener("input", () => { svAmtEdit = true; });      // 적다 만 값이 2초마다 새로 그릴 때 지워지지 않게
  function svDisarm() { clearTimeout(svArm); svArm = null; }
  const H = { chart: null, val: null, inv: null, key: "" };
  function initHoldChart() {
    const LW = window.LightweightCharts;
    if (H.chart || !LW) return;
    H.chart = LW.createChart($("#holdChart"), {
      autoSize: true,
      layout: { background: { color: "#000" }, textColor: "#6b6b70", fontSize: 11, fontFamily: '"Pretendard Variable", Pretendard, sans-serif', attributionLogo: false },
      grid: { vertLines: { color: "rgba(255,255,255,.035)" }, horzLines: { color: "rgba(255,255,255,.035)" } },
      rightPriceScale: { borderColor: "rgba(255,255,255,.08)" }, timeScale: { borderColor: "rgba(255,255,255,.08)" },
      crosshair: { mode: 0 }, localization: { priceFormatter: (p) => Math.round(p).toLocaleString("ko-KR") + "원" },
    });
    H.inv = H.chart.addLineSeries({ color: "#f2b33d", lineWidth: 2, lineStyle: 2, priceLineVisible: false, lastValueVisible: true });
    H.val = H.chart.addLineSeries({ color: "#ececec", lineWidth: 2, priceLineVisible: false, lastValueVisible: true });
  }
  function renderHold(v) {
    const won0 = (x) => Math.round(x || 0).toLocaleString("ko-KR") + "원";
    const has = v.shares > 0, rate = has && v.invested ? v.gain / v.invested : 0;
    tweenNumber($("#hvValue"), has ? v.value : 0, (x) => won0(x));
    $("#hvInv").textContent = won0(v.invested);
    const g = $("#hvGain"); g.textContent = has ? `${sWon(v.gain)} (${(rate >= 0 ? "+" : "−") + Math.abs(rate * 100).toFixed(2)}%)` : "-"; g.className = has ? cls(Math.round(v.gain)) : "";
    const act = (v.basket || []).filter((i) => i.weight > 0), multi = (v.basket || []).length > 1;
    $("#hvName").textContent = act.map((i) => `${i.name} ${Math.round(i.weight * 100)}%`).join(" · ");
    $("#hvShares").textContent = has ? (multi ? `${(v.basket || []).filter((i) => i.shares).length}종목 · ${v.shares.toLocaleString("ko-KR")}주` : `${v.shares.toLocaleString("ko-KR")}주`) : "아직 없음";
    $("#hvAvg").textContent = has && !multi ? `평균 ${won0(v.avg)} · 지금 ${won0(v.px)}` : `매 거래일 ${won0(v.amount)}씩${v.manual ? " (직접 정함)" : v.auto ? " (자동)" : ""}`;
    // 12-25: '오늘' 칸이 마지막으로 차례를 끝낸 날(지난 금요일 등)을 오늘처럼 보여 줬다 → 한국 날짜로 오늘인지 본다.
    // 살 차례가 멀면 '매수 대기' 대신 다음 매수 예상을 보여 준다 (하루 금액이 작으면 몇 주 동안 안 사는 게 정상)
    const todayK = new Date(Date.now() + 9 * 3600e3).toISOString().slice(0, 10);
    const todayBuys = (v.buys || []).filter((b) => b[0] === todayK);
    const nx = v.on && v.month && v.month.next ? v.month.next : null;
    const nxTxt = nx ? (nx.in <= 0 ? "오늘 살 차례" : `다음 매수 약 ${nx.in}거래일 뒤`) : "";
    $("#hvToday").textContent = !v.on ? "꺼져 있음" : todayBuys.length ? `${todayBuys.reduce((a, b) => a + b[1], 0)}주 매수`
      : v.done_day === todayK ? `오늘은 모으기만 (모은 돈 ${won0(v.carry)})` : nxTxt || "매수 대기";
    $("#hvCarry").textContent = v.on && v.cash ? `입금 필요 ${won0(v.cash.deposit)} (입금되면 삽니다)` : v.on && nx ? `${nx.what} · ${nx.in > 0 ? "모은 돈 " + won0(v.carry) : "10시 이후"}`
      : v.on && v.note ? v.note : v.carry > 0 ? `다음으로 넘긴 돈 ${won0(v.carry)}` : v.on ? "거래일 10시 이후에 삽니다" : "다시 시작하면 다음 거래일부터 삽니다";
    const buys = v.buys || [];
    $("#hvCount").textContent = buys.length ? `${v.n}회` : "";
    $("#hvNoBuys").hidden = buys.length > 0;
    const nm = Object.fromEntries((v.basket || []).map((i) => [i.symbol, i.name]));
    const key = JSON.stringify([buys.length, v.value, (v.basket || []).map((i) => [i.symbol, i.weight, i.px])]);
    if (key !== H.key) {
      H.key = key;
      $("#hvItems").innerHTML = (v.basket || []).length ? (v.basket || []).map((i) => `<div class="hi-r${i.weight > 0 ? "" : " off"}"><b>${escapeHtml(i.name)}</b>
        <span>${Math.round(i.weight * 100)}%</span><span>${i.shares ? i.shares.toLocaleString("ko-KR") + "주" : "-"}</span>
        <span class="${cls(Math.round(i.gain))}">${i.shares ? sWon(i.gain) : i.carry > 0 ? `모으는 중 ${won0(i.carry)}` : "-"}</span></div>`).join("") : "";
      $("#hvBuys").innerHTML = buys.length ? '<div class="hb-h"><span>날짜</span><span>종목</span><span>수량</span><span>가격</span></div>'
        + buys.slice().reverse().slice(0, 120).map(([d, q, px, sym]) => `<div class="hb-r"><span>${d}</span><span>${escapeHtml(nm[sym] || sym || "")}</span><span>${q}주</span><span>${won0(px)}</span></div>`).join("") : "";
      if (H.chart) {
        const pi = [], pv = [];
        (v.series || []).forEach(([d, inv, val]) => { pi.push({ time: d, value: inv }); pv.push({ time: d, value: val }); });
        const today = new Date(Date.now() + 9 * 3600e3).toISOString().slice(0, 10);
        if (pi.length && v.value) { if (pi[pi.length - 1].time < today) { pi.push({ time: today, value: v.invested }); pv.push({ time: today, value: v.value }); } else pv[pv.length - 1].value = v.value; }
        H.inv.setData(pi); H.val.setData(pv);
        const ok = pi.length > 1;                    // 점 하나로는 선이 안 그려져 두 번째 날부터 보여 준다
        $("#holdEmpty").hidden = ok; $("#holdChart").style.visibility = ok ? "visible" : "hidden";
        $("#holdEmpty").textContent = pi.length ? "내일부터 넣은 돈과 평가액의 변화가 그려집니다." : "매수가 쌓이면 넣은 돈과 평가액이 그려집니다.";
        if (ok) H.chart.timeScale().fitContent();
      }
    }
  }
  setInterval(() => { if (S.view === "hold") svRefresh(); }, 2000);
  // ------------------------------------------------------------ 중기 추세 (국내 · 미국)
  const TRD = { at: 0, data: null, key: {}, num: {} };
  async function trendRefresh(force) {
    if (!force && performance.now() - TRD.at < 10000) return;
    TRD.at = performance.now();
    const d = await fetch(`/api/trend?t=${T}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
    if (!d || d.ok === false) {
      ["KR", "US"].forEach((m) => { $(`#tr${m}`).innerHTML = `<p class="muted">${escapeHtml((d && d.msg) || "토스 연결 뒤에 켜집니다")}</p>`; });
      return;
    }
    TRD.data = d;
    ["KR", "US"].forEach((m) => renderTrend(m, d[m]));
    if (d.ON) renderOvernight(d.ON, "ON");
    if (d.ONQ) renderOvernight(d.ONQ, "ONQ");
  }
  function renderOvernight(v, id) {
    const box = $(`#tr${id}`);
    const key = JSON.stringify(v);
    if (TRD.key[id] === key) return;
    TRD.key[id] = key;
    const live = v.mode === "live";
    const won = (x) => Math.round(x || 0).toLocaleString("ko-KR") + "원";
    const ret = v.paper_start ? v.paper_value / v.paper_start - 1 : 0;
    const head = `<div class="tr-head"><h2>밤사이 보유 · ${escapeHtml(v.name)}</h2><span class="sv-badge${live ? " on" : ""}">${live ? "실거래" : "가상"}</span>`
      + `<button type="button" class="ver" data-tr-share="${id}">몫 ${Math.round((v.share || 0) * 100)}%</button></div>`;
    const top = live
      ? `<div class="tr-v">${won(v.live_pnl)}<small>실거래 누적 손익</small></div>`
      : `<div class="tr-v">${won(v.paper_value)}<small class="${cls(ret)}">${v.paper_start ? pct(ret) : ""}</small></div>`;
    const sg = v.sig || {};
    const sig = sg.above == null ? "오늘 15:21 에 판단" : `${sg.day} 150일 평균 ${sg.above ? "위" : "아래"} ${pct(sg.gap)}`;
    const rows = `<div class="tr-list"><div class="tr-r h"><span>종목</span><span>신호</span><span>왕복</span><span>보유</span></div>`
      + `<div class="tr-r"><b>${escapeHtml(v.name)}</b><span class="${sg.above ? "on" : "off"}">${escapeHtml(sig)}</span>`
      + `<span>${v.trips || 0}번</span><span>${(live ? v.live_qty : v.paper_qty) ? (live ? v.live_qty : v.paper_qty) + "주" : "-"}</span></div></div>`;
    const recent = (v.trades || []).filter((t) => t[3] === "SELL").slice(0, 5)
      .map((t) => `${t[0].slice(5)} ${t[6] == null ? "" : pct(t[6])}`).join(" · ");
    const va = v.valid || {};
    const valid = va.why ? `<p class="tr-valid">${va.ok ? "<b>검증 통과</b> · " : "<b>검증 미통과</b> · "}${escapeHtml(va.why.replace(/^검증 실패: /, ""))}</p>` : "";
    box.innerHTML = head + top + `<p class="tr-why">${escapeHtml(v.why || "상태를 확인하는 중")}</p>` + rows + valid
      + `<p class="tr-note">${escapeHtml(v.note || "15:21~15:27 종가 단일가에 사서 다음 날 시가에 팝니다")}${recent ? " · 최근 " + recent : ""}</p>`;
    trTween(box, id, live ? v.live_pnl : v.paper_value, won);
  }
  // 카드를 다시 그린 뒤 큰 숫자만 이전 값 → 새 값으로 (처음 그릴 때는 그대로)
  function trTween(box, id, to, fmt) {
    const el = box.querySelector(".tr-v");
    const prev = TRD.num[id];
    TRD.num[id] = to;
    if (!el || to == null || prev == null || prev === to || reduceMotion()) return;
    const tn = el.firstChild;                      // 숫자 텍스트 노드 (뒤의 <small> 은 그대로)
    if (!tn || tn.nodeType !== 3) return;
    const t0 = performance.now(), dur = 650;
    const step = (t) => {
      const k = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - k, 3);
      tn.textContent = fmt(prev + (to - prev) * e);
      if (k < 1) requestAnimationFrame(step);
    };
    tn.textContent = fmt(prev);
    requestAnimationFrame(step);
    el.classList.remove("bump"); void el.offsetWidth; el.classList.add("bump");
  }
  function renderTrend(m, v) {
    const box = $(`#tr${m}`);
    if (!v) return;
    const key = JSON.stringify(v);
    if (TRD.key[m] === key) return;
    TRD.key[m] = key;
    const krw = m === "KR";
    const money = (x) => (x == null ? "-" : krw ? Math.round(x).toLocaleString("ko-KR") + "원" : "$" + Number(x).toLocaleString("en-US", { maximumFractionDigits: 2 }));
    const live = v.mode === "live";
    const val = live ? v.live_value : v.paper_value;
    const base = live ? v.live_flow : v.paper_start;
    const ret = base ? val / base - 1 : 0;
    const head = `<div class="tr-head"><h2>${krw ? "국내" : "미국"} 중기 추세</h2><span class="sv-badge${live ? " on" : ""}">${live ? "실거래" : "가상"}</span>`
      + `<button type="button" class="ver" data-tr-share="${m}">몫 ${Math.round((v.share || 0) * 100)}%</button></div>`;
    const top = `<div class="tr-v">${money(val)}<small class="${cls(ret)}">${base ? pct(ret) : ""}</small></div>`
      + `<p class="tr-why">${escapeHtml(v.why || "상태를 확인하는 중")}</p>`;
    const rows = (v.items || []).map((i) => {
      const cash = i.above === null && i.gap === null;
      const sig = cash ? "현금 대신" : i.above == null ? "계산 중" : `${i.above ? "위" : "아래"} ${pct(i.gap)}`;
      const held = live ? i.live : i.paper;
      return `<div class="tr-r"><b>${escapeHtml(i.name)}</b><span class="${i.above ? "on" : "off"}">${sig}</span>`
        + `<span>${Math.round((i.weight || 0) * 100)}%</span><span>${held ? held.toLocaleString("ko-KR") + "주" : "-"}</span></div>`;
    }).join("");
    const list = `<div class="tr-list"><div class="tr-r h"><span>종목</span><span>월말 종가 vs ${v.ma}일 평균</span><span>목표</span><span>보유</span></div>${rows}</div>`;
    const va = v.valid || {};
    const valid = va.why ? `<p class="tr-valid">${va.ok ? "<b>긴 기간 검증 통과</b> · " : "<b>검증 미통과</b> · "}${escapeHtml(va.why.replace(/^검증 실패: /, ""))}</p>` : "";
    const next = `다음 맞춤: ${v.next ? v.next.slice(0, 7) : "다음 달"} 첫 거래일 ${krw ? "09:30" : "10:00(현지)"} 이후`;
    const note = `<p class="tr-note">${escapeHtml(v.note || "")}${v.note ? " · " : ""}${next}</p>`;
    box.innerHTML = head + top + list + valid + note;
    trTween(box, m, val, money);
  }
  document.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-tr-share]");
    if (!b) return;
    const m = b.dataset.trShare;
    const cur = Math.round((((TRD.data || {})[m] || {}).share || 0.1) * 100);
    const what = m.startsWith("ON") ? `밤사이 보유(${(((TRD.data || {})[m]) || {}).name || ""})에 총자산의 몇 %를 쓸까요? (5~90, 낮에는 단타가 같은 돈을 씁니다)`
      : `${m === "KR" ? "국내" : "미국"} 중기 추세에 총자산의 몇 %를 쓸까요? (2~50)`;
    const v = prompt(what, String(cur));
    if (v == null) return;
    const r = await jsonPost("/api/trend", { m, share: Number(v) / 100 });
    toast(r.msg || (r.ok ? "바꿨습니다" : "바꾸지 못했습니다"), !r.ok);
    trendRefresh(true);
  });
  setInterval(() => { if (S.view === "hold") trendRefresh(); }, 2000);
  // 프로그램 제안 (수락·거절만): 전체 판단의 hold_plan 을 장기 탭 맨 위에
  let hpArm = null;
  function renderPlan(a) {
    const it = ((a && a.items) || []).find((i) => i.key === "hold_plan");
    const card = $("#hpCard");
    card.hidden = !it;
    const v = svState();
    $("#hpNow").textContent = v ? (v.on ? `지금 계획 (${v.manual ? "금액 직접" : "자동"}): 매 거래일 ${Math.round(v.amount).toLocaleString("ko-KR")}원 · ${(v.basket || []).filter((i) => i.weight > 0).map((i) => `${i.name} ${Math.round(i.weight * 100)}%`).join(" · ")}`
      : "지금 계획: 멈춤 (다시 시작을 누르면 자동 계획으로 삽니다)") : "";
    if (!it) return;
    card.dataset.k = JSON.stringify(it.action.arg);
    $("#hpTitle").textContent = it.title; $("#hpDetail").textContent = it.detail;
    const ul = $("#hpWhy"); const wk = JSON.stringify(it.why);
    if (ul.dataset.k !== wk) { ul.dataset.k = wk; ul.innerHTML = (it.why || []).map((w) => `<li>${escapeHtml(w)}</li>`).join(""); }
    $("#hpWhyBox").querySelector("summary").textContent = `판단 근거 ${(it.why || []).length}가지`;
    if (!hpArm) $("#hpAccept").textContent = it.action.label || "수락";
    S.hpItem = it;
  }
  async function pollPlan() {
    const d = await fetch(`/api/overview?t=${T}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
    if (d) { D.data = d; renderPlan(d.alloc); renderAlloc(d.alloc); }
  }
  setInterval(() => { if (S.view === "hold") pollPlan(); }, 10000);
  $("#hpAccept").addEventListener("click", async () => {
    const it = S.hpItem, b = $("#hpAccept");
    if (!it) return;
    const live = S.states.KR && S.states.KR.mode === "live";
    if (!hpArm) { b.textContent = live ? "한 번 더 누르면 실제로 매수를 시작합니다" : "한 번 더 누르면 수락"; b.classList.add("armed"); hpArm = setTimeout(() => { hpArm = null; b.classList.remove("armed"); b.textContent = it.action.label || "수락"; }, 5000); return; }
    clearTimeout(hpArm); hpArm = null; b.classList.remove("armed"); b.disabled = true;
    const r = await fetch(`/api/cmd?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ cmd: it.action.cmd, arg: it.action.arg, market: "KR" }) })
      .then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
    b.disabled = false;
    if (!r.ok) { $("#hpDetail").textContent = r.msg || "적용하지 못했습니다"; return; }
    await fetch(`/api/alloc?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ key: "hold_plan", applied: true }) });
    if (r.save && S.states.KR) S.states.KR.save = r.save;
    $("#hpCard").hidden = true; S.hpItem = null; H.key = ""; svRefresh(true); pollPlan();
  });
  $("#hpDecline").addEventListener("click", async () => {
    await fetch(`/api/alloc?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ key: "hold_plan", decline: true }) });
    $("#hpCard").hidden = true; S.hpItem = null; pollPlan();
  });
  async function svSend(arg) {
    const r = await svApi(arg).catch(() => ({ ok: false, msg: "연결 오류" }));
    if (!r.ok) { $("#svHint").textContent = r.msg || "저장하지 못했습니다"; $("#svHint").className = "muted set-hint warn"; return false; }
    svDirty = false;
    if (r.save && S.states.KR) S.states.KR.save = r.save;
    svRefresh(true);
    return true;
  }
  $("#svBtn").addEventListener("click", async () => {
    const v = svState(), b = $("#svBtn");
    if (!v) return;
    if (v.on) { svDisarm(); return svSend({ on: false }); }
    const live = S.states.KR.mode === "live", f = svForm();
    if (live && !svArm) {                       // 실거래: 한 번 더 눌러야 켜짐
      b.textContent = `한 번 더 누르면 매 거래일 ${Math.round(v.amount).toLocaleString("ko-KR")}원씩 실제로 삽니다`;
      b.classList.add("armed");
      svArm = setTimeout(() => { svArm = null; b.classList.remove("armed"); svRefresh(); }, 5000);
      return;
    }
    svDisarm(); b.classList.remove("armed");
    await svSend({ ...f, on: true });
  });

  // 창 닫기 확인 (프로그램이 닫기를 막고 이 창을 띄움)
  window.__askClose = () => {
    const sts = Object.entries(S.states || {});
    const pos = sts.flatMap(([m, st]) => ((st && st.positions) || []).map((p) => ({ ...p, m, cur: st.currency })));
    const running = sts.filter(([, st]) => st && st.risk && !st.risk.manual_pause).map(([m]) => (m === "US" ? "미국" : "국내"));
    const mode = (S.snap && S.snap.mode) === "live" ? "실거래" : "페이퍼";
    $("#quitState").textContent = (running.length ? `${mode} 자동 매매 실행 중 (${running.join("·")})` : `${mode} · 자동 매매 정지됨`)
      + ` · 보유 ${pos.length}종목`;
    const ul = $("#quitList"); ul.innerHTML = "";
    pos.forEach((p) => {
      const li = document.createElement("li");
      const usd = p.cur === "USD";
      const fmt = (v) => (usd ? "$" + Number(v).toFixed(2) : Math.round(v).toLocaleString("ko-KR") + "원");
      const u = p.unrealized != null ? p.unrealized : (p.last_price - p.avg_price) * p.qty;
      li.innerHTML = `<span>${p.m === "US" ? "미국" : "국내"}</span><span>${escapeHtml(p.name || p.symbol)} ${p.qty}주</span><b class="${cls(u)}">${(u > 0 ? "+" : u < 0 ? "−" : "") + fmt(Math.abs(u))}</b>`;
      ul.appendChild(li);
    });
    $("#quitNote").textContent = pos.length
      ? (mode === "실거래"
        ? "그대로 닫으면 보유 종목의 손절·익절 관리가 멈춥니다 (토스 서버에 걸어 둔 비상 손절 주문만 남습니다). 다시 켜면 이어서 관리합니다."
        : "그대로 닫으면 가상 포지션은 다시 켤 때 이어서 관리합니다.")
      : "닫으면 자동 매매가 멈춥니다.";
    $("#quitFlat").hidden = !pos.length;
    $("#quitKeep").textContent = pos.length ? "포지션 두고 닫기" : "닫기";
    if (!$("#quitDialog").open) $("#quitDialog").showModal();
  };
  $("#quitCancel").addEventListener("click", () => $("#quitDialog").close());
  $("#quitTray").addEventListener("click", async () => {
    $("#quitDialog").close();
    const r = await win("tray");
    if (r.ok === false) toast(r.msg, true);
  });
  $("#quitKeep").addEventListener("click", () => win("close_keep"));
  $("#quitFlat").addEventListener("click", () => {
    $("#quitFlat").disabled = true; $("#quitNote").textContent = "포지션을 시장가로 정리하는 중… 끝나면 닫힙니다.";
    win("close_flatten");
  });
  $("#btnReport").addEventListener("click", () => {
    const day = $("#reportDay").textContent || "";
    $("#reportTitle").textContent = `${day} ${mkName(S.market)} 매매 보고서`;
    $("#reportFrame").src = `/api/report?t=${T}&m=${vk()}${day ? "&day=" + day : ""}`;
    $("#reportDialog").showModal();
  });
  $("#reportPrint").addEventListener("click", () => { try { $("#reportFrame").contentWindow.print(); } catch (e) { /* */ } });

  // ------------------------------------------------------------ 버튼 (사용자 조작은 정지/시작과 포지션 종료)
  const anyHalted = () => Object.values(S.halted || {}).some(Boolean);
  $("#btnHalt").addEventListener("click", async () => {
    const b = $("#btnHalt");
    if (b.disabled) return;
    const mkt = vk();
    const start = !!(S.halted || {})[mkt];                // 지금 보고 있는 시장(실거래·페이퍼 따로)만 켜고 끈다
    b.disabled = true;                                   // 두 번 눌림 방지
    b.classList.remove("pulse"); void b.offsetWidth; b.classList.add("pulse");
    // 누르는 즉시 화면에 반영하고, 서버 응답·상태가 따라올 때까지 잠깐 화면 값을 유지
    S.halted = { ...(S.halted || {}), [mkt]: !start };
    S.pendingRunUntil = Date.now() + 2500;
    if (S.snap) renderTop(S.snap);
    renderTabs();
    try { const r = await api(start ? "unhalt" : "halt"); if (r && r.msg) toast(r.msg, !r.ok); } finally {
      setTimeout(() => { b.disabled = false; }, 800);
    }
  });
  $("#haltDialog").addEventListener("close", (e) => { if (e.target.returnValue === "ok") apiAll("halt"); });
  $("#btnClose").addEventListener("click", () => $("#closeDialog").showModal());
  $("#closeDialog").addEventListener("close", (e) => {
    if (e.target.returnValue !== "ok") return;
    if (vk() !== S.market || S.market.endsWith("_N")) api("close_all");   // 페이퍼·후보·동전주 탭이면 그쪽 보유만
    else apiAll("close_all");
  });

  // ------------------------------------------------------------ 상태 반영
  // 상단 두 줄: 윗줄 = 대시보드 · 분류(주식·코인·장기 투자), 아랫줄 = 고른 분류의 탭 (같은 모양의 알약 막대)
  const COIN_VIEWS = ["coin", "cspot", "cfut"];
  const groupOf = (v = S.view) => (v === "dash" ? "dash" : v === "hold" ? "hold" : COIN_VIEWS.includes(v) ? "coin" : "stock");
  function movePill(still, sel = "#mkt") {
    const box = $(sel);
    if (!box) return;
    let pill = box.querySelector(".pill");
    if (!pill) { pill = document.createElement("i"); pill.className = "pill"; box.prepend(pill); still = true; }
    const on = [...box.querySelectorAll("button.on")].find((x) => !x.hidden);
    if (!on || box.offsetParent === null) { pill.style.width = "0px"; pill._x = undefined; return; }
    pill.classList.toggle("still", !!still || pill._x === undefined);
    const x = on.offsetLeft;
    pill._x = x;
    pill.style.width = on.offsetWidth + "px";
    pill.style.transform = `translateX(${x}px)`;
    requestAnimationFrame(() => pill.classList.remove("still"));
  }
  let tabsAt = 0;
  function renderTabsSoon() { const t = performance.now(); if (t - tabsAt > 1000) { tabsAt = t; renderTabs(); } }
  function tabBtn(box, key, label, onClick) {
    let b = box.querySelector(`button[data-m="${key}"]`);
    if (!b) {   // 버튼은 한 번만 만들고 이후엔 내용만 갱신 (클릭이 끊기지 않도록)
      b = document.createElement("button");
      b.type = "button"; b.dataset.m = key; b.setAttribute("role", "tab");
      b.innerHTML = `<i class="live"></i><span>${label}</span><small></small>`;
      b.addEventListener("click", onClick);
      box.appendChild(b);
    }
    return b;
  }
  function renderTabs() {
    const g = groupOf();
    document.body.classList.toggle("sub-off", g === "dash" || g === "hold");
    // 윗줄: 대시보드 · 분류
    $("#navDash").classList.toggle("on", g === "dash");
    $("#navDash").setAttribute("aria-pressed", String(g === "dash"));
    const anyStockOn = (S.markets || []).some((m) => {
      const st = S.states[m.market];
      return !((S.halted || {})[m.market] ?? (st ? st.risk.manual_pause : true));
    });
    const sv0 = svState();
    const navDot = { stock: anyStockOn, coin: true, hold: !!(sv0 && sv0.on) };
    $("#nav").querySelectorAll("button").forEach((b) => {
      const on = b.dataset.g === g;
      b.classList.toggle("on", on); b.setAttribute("aria-selected", String(on));
      b.querySelector(".live").classList.toggle("on", !!navDot[b.dataset.g]);
    });
    $("#nav").querySelector('[data-g="hold"]').title = `장기 투자 · ${sv0 && sv0.on ? "모으기 켜짐" : "모으기 꺼짐"}${sv0 && sv0.shares ? ` · ${sv0.shares}주` : ""}`;
    // 아랫줄: 주식이면 시장 탭, 코인이면 김프·현물·선물
    const box = $("#mkt");
    for (const m of S.markets || []) {
      const b = tabBtn(box, m.market, m.label, () => switchMarket(m.market));
      b.hidden = g !== "stock";
      const k = vk(m.market);
      const st = k.endsWith("_P") ? S.pstates[m.market] : k.endsWith("_C") ? S.cstates[m.market] : S.states[m.market];
      const p = st ? st.risk.pnl_pct : 0;
      const open = st ? ["OPENING", "TRADING", "NO_NEW_ENTRY", "LIQUIDATION"].includes(st.phase) : m.open;
      const on = m.market === S.market && g === "stock";
      b.classList.toggle("on", on);
      b.setAttribute("aria-selected", String(on));
      const sm = b.querySelector("small");
      sm.textContent = st ? pct(p) : ""; sm.className = cls(p);
      const haltedM = (S.halted || {})[k] ?? (st ? st.risk.manual_pause : true);
      // 점 하나로 자동매매 상태: 초록(켜짐, 장중이면 숨쉬듯) · 빈 점(꺼짐)
      const lv = b.querySelector(".live");
      lv.classList.toggle("on", !haltedM); lv.classList.toggle("open", !haltedM && open);
      b.classList.toggle("closed-mkt", !open);
      const kind = m.penny ? (st && st.mode === "live" ? "실거래" : "가상 매매") : k.endsWith("_C") ? "후보" : k.endsWith("_P") ? "페이퍼"
        : st && st.mode === "live" ? "실거래" : "페이퍼";
      const t = m.starting ? `${m.label} · 켜는 중` : `${m.label} · ${kind} · 자동매매 ${haltedM ? "꺼짐" : "켜짐"} · ${open ? "장 진행 중" : "장 외 시간"}`;
      b.classList.toggle("starting", !!m.starting);
      b.setAttribute("aria-label", t); b.title = t;
    }
    const coin = [["COIN", "coin", "김프"], ["CSPOT", "cspot", "현물"], ["CFUT", "cfut", "선물"]].map(([key, view, label]) => {
      const b = tabBtn(box, key, label, () => showView(view));
      b.hidden = g !== "coin";
      b.querySelector(".live").classList.add("on");
      const on = S.view === view;
      b.classList.toggle("on", on); b.setAttribute("aria-selected", String(on));
      if (view !== "coin") {
        const ls = (L.tabs || {})[view];
        if (ls) { b.querySelector("small").textContent = ls.text; b.querySelector(".live").classList.toggle("open", ls.live); b.title = ls.title; }
      } else b.title = "비트코인 김치프리미엄 · 김프 헤지 가상 매매";
      return b;
    });
    // 코인 탭은 시장 탭 뒤에 (이미 그 자리면 다시 붙이지 않는다: 다시 붙이면 마우스 올린 상태가 풀려 깜빡임)
    if (coin.some((el, i) => box.children[box.children.length - coin.length + i] !== el)) coin.forEach((el) => box.appendChild(el));
    if (document.activeElement && box.contains(document.activeElement) && !document.activeElement.classList.contains("on")) document.activeElement.blur();
    movePill(false, "#mkt"); movePill(false, "#nav");
  }
  $("#navDash").addEventListener("click", () => showView("dash"));
  $("#nav").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if (b.dataset.g === "stock") switchMarket(S.market);
    else if (b.dataset.g === "coin") showView(COIN_VIEWS.includes(S.view) ? S.view : S.lastCoin || "coin");
    else if (b.dataset.g === "hold") showView("hold");
  });

  let switchSeq = 0;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  async function switchMarket(m) {
    if (["coin", "dash", "hold", "cspot", "cfut"].includes(S.view)) {    // 코인·전체·장기 탭에서 주식 탭으로
      const from = S.view, b = document.body, calm0 = reduceMotion();
      const seq0 = ++viewSeq;
      S.view = "stock";
      b.style.setProperty("--dir", tabPos(m) > tabPos(from) ? 1 : -1);
      if (m === S.market) renderTabs();
      if (!calm0) { b.classList.add("vw-out"); await sleep(170); b.classList.remove("vw-out"); if (seq0 !== viewSeq) return; }
      b.classList.remove("coin-on", "dash-on", "hold-on", "lane-on");   // 장기 탭 표시도 꼭 끈다 (빠지면 주식 화면이 계속 숨음)
      $("#coin").hidden = true; $("#dash").hidden = true; $("#hold").hidden = true; $("#lane").hidden = true;
      if (m === S.market) {
        if (S.snap) renderTop(S.snap);
        if (!calm0) { b.classList.add("sw-in"); void b.offsetWidth; requestAnimationFrame(() => b.classList.remove("sw-in")); }
        return;
      }
      if (!calm0) b.classList.add("sw-out");             // 다른 시장이면 아래에서 새 시장을 받아 들어오게
    }
    if (m === S.market) return;
    const seq = ++switchSeq;
    const order = (S.markets || []).map((x) => x.market);
    document.body.style.setProperty("--dir", order.indexOf(m) > order.indexOf(S.market) ? 1 : -1);
    S.market = m;
    try { localStorage.setItem("dtb.market", m); } catch (e) { /* 저장소 없음 */ }
    renderTabs();                                      // 알약은 바로 움직이고
    const snapP = fetch(`/api/snapshot?t=${T}&m=${vk(m)}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
    const calm = reduceMotion();
    const held = [".runway", ".grid", ".lower"].map((q) => $(q)).filter(Boolean);
    held.forEach((x) => { x.style.minHeight = `${x.offsetHeight}px`; });         // 바꾸는 동안 높이 유지 (출렁임 방지)
    const unhold = () => held.forEach((x) => { x.style.minHeight = ""; });
    setTimeout(unhold, 700);                           // 중간에 또 바꿔도 결국 풀림
    if (!calm) { document.body.classList.add("sw-out"); await sleep(190); }   // 지금 화면이 밀려 나가는 동안 새 시장을 받아 온다
    const s = await snapP;
    if (seq !== switchSeq) return;                     // 그 사이 또 바꿨으면 이 결과는 버림
    clearView();
    if (s) applyLoaded(s); else await loadMarket();
    unhold();                                          // 12-09: 새 화면이 아직 안 보일 때 제 높이로 (예전엔 0.7초 뒤에 툭 줄어 튀어 보였음)
    if (!calm) {
      document.body.classList.remove("sw-out"); document.body.classList.add("sw-in");
      void document.body.offsetWidth;
      requestAnimationFrame(() => document.body.classList.remove("sw-in"));
    }
  }

  // 지금 시장의 화면을 비운다 (시장을 바꾸거나 실거래 ↔ 페이퍼를 바꿀 때)
  function clearView() {
    S.selected = null; S.lastBar = null; S.fitFor = null; S.userPickAt = 0;
    S.rows.forEach((r) => r.remove()); S.rows.clear(); S.watchSeeded = false;
    S.cards.forEach((c) => c.remove()); S.cards.clear(); S.lastExit = {};
    $("#positions").querySelectorAll(".card").forEach((c) => c.remove());   // 사라지던 카드까지 모두
    S.histKey = S.reasonsKey = null;
    const ixBase = (S.market || "").replace(/_N$/, "");
    if (S.idxBase !== ixBase) { $("#idx").innerHTML = ""; S.idxBase = ixBase; }   // 같은 시장(실거래·페이퍼·후보·동전주)이면 지수 카드 그대로
    if (S.candle) { S.candle.setData([]); S.vwap.setData([]); if (S.candle.setMarkers) S.candle.setMarkers([]); }
    if (S.candle) S.lines.forEach((l) => { try { S.candle.removePriceLine(l); } catch (e) { /* 이미 없음 */ } });
    S.lines = [];
    $("#chartTitle").textContent = "감시 종목을 누르면 1분봉이 보입니다";
    $("#chartTrades").textContent = "";
    $("#pnlNum").dataset.text = ""; $("#pnlNum").innerHTML = "";
    killShown = false;
    S.noBumpUntil = performance.now() + 1200;          // 시장을 바꿔서 달라진 숫자는 '바뀜' 강조를 하지 않음
  }

  // 실거래 ↔ 페이퍼 (지금 시장만). 페이퍼가 꺼져 있으면 켜고 보여준다. 실거래는 다시 시작하지 않고 그대로 돈다
  let pvBusy = false;
  async function setPaperView(v) {
    const m = S.market;
    v = v === true ? "paper" : v === false ? "live" : v;
    const cur = vk().endsWith("_P") ? "paper" : vk().endsWith("_C") ? "cand" : "live";
    if (pvBusy || cur === v) return;
    pvBusy = true;
    try {
      if (v === "paper" && !paperOn(m)) {
        $("#msegP").classList.add("busy");
        const r = await paperPost(m, true);
        $("#msegP").classList.remove("busy");
        if (!r.ok || !r.on) { toast(r.msg || "페이퍼를 켜지 못했습니다", true); return; }
      }
      S.pv[m] = v;
      try { localStorage.setItem("dtb.pv", JSON.stringify(S.pv)); } catch (e) { /* 저장소 없음 */ }
      // 12-09: 실거래 ↔ 페이퍼 ↔ 후보 를 바꾸면 화면을 비웠다 다시 채우는 사이 높이가 줄었다 늘어 '화면이 변하는 것처럼' 보였다
      // → 시장 바꾸기와 같은 밀려 나가고 들어오는 전환 + 바꾸는 동안 높이 유지
      const order = ["live", "paper", "cand"];
      document.body.style.setProperty("--dir", order.indexOf(v) > order.indexOf(cur) ? 1 : -1);
      requestAnimationFrame(() => movePill(false, "#mseg"));
      const snapP = fetch(`/api/snapshot?t=${T}&m=${vk(m)}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
      await swapStock(async () => {
        const s = await snapP;
        if (m !== S.market) return;
        clearView();
        if (s) applyLoaded(s); else await loadMarket();
        renderTabs();
      });
    } finally { pvBusy = false; }
  }
  // 주식 화면 내용 바꾸기: 나가는 전환 → 바꿈 → 들어오는 전환. 바꾸는 동안 각 칸의 높이를 붙잡아 아래가 출렁이지 않게
  async function swapStock(fill) {
    const calm = reduceMotion(), b = document.body;
    const boxes = [".runway", ".grid", ".lower"].map((q) => $(q)).filter(Boolean);
    boxes.forEach((x) => { x.style.minHeight = `${x.offsetHeight}px`; });
    if (!calm) { b.classList.add("sw-out"); await sleep(170); }
    await fill();
    boxes.forEach((x) => { x.style.minHeight = ""; });   // 채운 뒤 바로 (보이기 전에) 제 높이로
    if (!calm) {
      b.classList.remove("sw-out"); b.classList.add("sw-in");
      void b.offsetWidth;
      requestAnimationFrame(() => b.classList.remove("sw-in"));
    }
    setTimeout(() => boxes.forEach((x) => { x.style.minHeight = ""; }), 450);
  }
  // 전체 탭에서 전략 줄을 눌렀을 때: 그 시장의 실거래 또는 페이퍼 화면으로
  async function openMarket(m, v) {
    S.pv[m] = v === true ? "paper" : v || "live";
    try { localStorage.setItem("dtb.pv", JSON.stringify(S.pv)); } catch (e) { /* 저장소 없음 */ }
    await switchMarket(m);
    if (sk(S.snap) !== vk(m)) { clearView(); await loadMarket(); renderTabs(); }
  }
  async function paperPost(m, on) {
    const r = await fetch(`/api/paper?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ market: m, on }) }).then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
    if (r.ok && m !== "COIN") {
      const x = (S.markets || []).find((y) => y.market === m);
      if (x) x.paper_on = !!r.on;
      if (!r.on) { S.pv[m] = "live"; delete S.pstates[m]; }
    }
    return r;
  }
  $("#mseg").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (b) setPaperView(b.dataset.v);
  });

  async function loadMarket() {
    let s = await fetch(`/api/snapshot?t=${T}&m=${vk()}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
    if (!s && S.market.endsWith("_N")) {                 // 동전주 탭이 아직 켜지는 중: 비워 두고 곧 다시
      const m = S.market;
      $("#chartTitle").textContent = "동전주 탭을 켜는 중입니다 (잠시 뒤 자동으로 보입니다)";
      setTimeout(() => { if (S.market === m && (!S.snap || sk(S.snap) !== m)) { clearView(); loadMarket(); } }, 2000);
      return;
    }
    if (!s) {                                            // 페이퍼가 꺼져 있으면 실거래 화면으로
      S.pv[S.market] = "live";
      s = await fetch(`/api/snapshot?t=${T}&m=${S.market}`).then((r) => r.json());
    }
    applyLoaded(s);
  }
  function applyLoaded(s) {
    if (s.market && sk(s) !== vk()) return;           // 다른 탭(시장·페이퍼·동전주)의 늦게 온 응답은 버린다
    S.cur = s.currency || "KRW";
    if (S.chart) S.chart.applyOptions({ localization: { priceFormatter: (p) => won(p) } });
    $("#log").innerHTML = "";
    (s.logs || []).slice().reverse().forEach((l) => addLog(l, false));
    renderReport(s.report);
    renderHistory(s.history);
    S.lastSnap = s;
    renderMoney(s);
    applyState(s);
  }

  function applyState(s) {
    S.snap = s;
    S.cur = s.currency || S.cur;
    renderTop(s);
    renderRunway(s.risk, s.phase);
    renderWatch(s.watch, s.watch_at);
    renderNear(s.near);
    renderPositions(s.positions, s);
    renderMy(s.my);
    renderKill(s.risk);
    if (!s.cumulative && S.lastSnap && S.lastSnap.market === s.market) s.cumulative = S.lastSnap.cumulative;
    renderMoney(s);
    $("#footStatus").textContent = `재연결 ${s.conn.reconnects}회 · 오늘 체결 ${s.trades_today}건`;
  }
  // 기록·누적은 1분마다 새로 (체결이 생기면 바로 반영되도록 짧게)
  setInterval(async () => {
    if (!S.market || document.body.classList.contains("sw-out")) return;
    const s = await fetch(`/api/snapshot?t=${T}&m=${vk()}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
    if (!s || sk(s) !== vk()) return;
    renderReport(s.report); renderHistory(s.history); S.lastSnap = s; renderMoney(s);
  }, 15000);

  function escapeHtml(t) { return String(t).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }

  // ------------------------------------------------------------ 코인 탭 (김프 감시 · 김프 헤지 페이퍼)
  const pc2 = (v, d = 2) => (v == null || isNaN(v) ? "-" : (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v * 100).toFixed(d) + "%");
  const wonK = (v) => Math.round(v).toLocaleString("ko-KR") + "원";
  const sWon = (v) => (v > 0 ? "+" : v < 0 ? "−" : "") + Math.round(Math.abs(v)).toLocaleString("ko-KR") + "원";
  const C = { chart: null, line: null, lines: [], data: null, n: 0 };
  // 탭 순서 (전체 · 국내 · 미국 · 코인 · 장기 투자): 오른쪽 탭으로 가면 화면이 왼쪽으로 밀려 나간다
  // 화면이 밀려 들어오는 방향: 대시보드 → 주식(시장 순서) → 코인(김프·현물·선물) → 장기 투자
  const tabPos = (x) => x === "dash" ? 0 : x === "coin" ? 200 : x === "cspot" ? 201 : x === "cfut" ? 202 : x === "hold" ? 300
    : 100 + Math.max(0, (S.markets || []).map((y) => y.market).indexOf(x));
  let viewSeq = 0;
  async function showView(v) {
    if (S.view === v) return;
    if (COIN_VIEWS.includes(v)) S.lastCoin = v;
    const from = S.view === "stock" || !S.view ? S.market : S.view;
    const seq = ++viewSeq;
    S.view = v;
    const b = document.body;
    b.style.setProperty("--dir", tabPos(v) > tabPos(from) ? 1 : -1);
    renderTabs();                                      // 알약은 바로 움직이고
    if (!reduceMotion()) {                             // 지금 화면이 부드럽게 밀려 나간 뒤 새 화면이 들어온다
      b.classList.add("vw-out");
      await sleep(170);
      b.classList.remove("vw-out");
      if (seq !== viewSeq) return;                     // 그 사이 다른 탭을 눌렀으면 그쪽이 그린다
    }
    const lane = v === "cspot" || v === "cfut";
    b.classList.toggle("coin-on", v === "coin"); b.classList.toggle("dash-on", v === "dash"); b.classList.toggle("hold-on", v === "hold");
    b.classList.toggle("lane-on", lane);
    b.classList.add("view-in");
    $("#coin").hidden = v !== "coin"; $("#dash").hidden = v !== "dash"; $("#hold").hidden = v !== "hold"; $("#lane").hidden = !lane;
    renderTabs();
    if (S.snap) renderTop(S.snap);
    if (v === "coin") { initCoinChart(); if (C.data) renderCoin(C.data, true); pollCoin(); }
    if (v === "dash") { initDashChart(); if (D.data) renderDash(D.data, true); pollDash(); }
    if (v === "hold") { initHoldChart(); H.key = ""; svDisarm(); svDirty = false; svRefresh(true); pollPlan(); TRD.key = {}; trendRefresh(true); }
    if (lane) { L.data = null; pollLane(); }
    void b.offsetWidth;
    requestAnimationFrame(() => b.classList.remove("view-in"));
  }

  // ------------------------------------------------------------ 코인 현물·선물 탭
  const L = { data: null, tabs: {} };
  const laneKind = () => (S.view === "cspot" ? "spot" : "fut");
  const lkrw = (v) => (v == null ? "-" : Math.round(v).toLocaleString("ko-KR") + "원");
  const pcs = (v, d = 2) => (v == null ? "-" : (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v * 100).toFixed(d) + "%");
  async function pollLane() {
    for (const k of ["spot", "fut"]) {                      // 탭 글자(실거래 여부·누적)는 늘 갱신
      const d = await fetch(`/api/lane?t=${T}&k=${k}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
      if (!d || !d.coins) continue;
      const cs = Object.values(d.coins);
      const live = cs.some((c) => c.mode === "live");
      const net = cs.reduce((a, c) => a + (c.total.net_krw || 0), 0);
      L.tabs[k === "spot" ? "cspot" : "cfut"] = { live, text: (live ? "실거래 " : "가상 ") + (net ? (net > 0 ? "+" : "−") + Math.abs(Math.round(net / 1000)).toLocaleString() + "천" : ""),
        title: `${d.label} · ${live ? "일부 실거래" : "가상 매매"}` };
      if (laneKind() === k && (S.view === "cspot" || S.view === "cfut")) { L.data = d; renderLane(d); }
    }
    renderTabsSoon();
  }
  setInterval(pollLane, 6000);
  function renderLane(d) {
    $("#lnTitle").textContent = d.label;
    $("#lnStatus").textContent = d.error ? `${d.status} · ${d.error}` : d.status;
    const cs = d.coins;
    const eq = Object.values(cs).reduce((a, c) => a + (c.equity || 0), 0);
    const net = Object.values(cs).reduce((a, c) => a + (c.total.net_krw || 0), 0);
    $("#lnEq").textContent = lkrw(eq);
    $("#lnSub").innerHTML = `누적 <b class="${net > 0 ? "up" : net < 0 ? "down" : ""}">${lkrw(net).replace(/^(\d)/, net > 0 ? "+$1" : "$1")}</b> · `
      + Object.entries(cs).map(([c, v]) => `${c} ${v.mode === "live" ? "실거래" : "가상"}`).join(" · ");
    for (const [c, v] of Object.entries(cs)) {
      const el = $("#ln" + c);
      const p = v.pos;
      const side = p ? (p.side > 0 ? "매수" : "매도") : "";
      const left = p ? (p.left_s > 3600 ? `${Math.round(p.left_s / 3600)}시간` : `${Math.round(p.left_s / 60)}분`) : "";
      el.innerHTML = `<div class="cc-h"><b>${c}</b><span class="ln-badge ${v.mode === "live" ? "live" : ""}">${v.mode === "live" ? "실거래" : "가상"}</span></div>`
        + `<div class="cc-v">${v.price ? Number(v.price).toLocaleString("ko-KR", { maximumFractionDigits: d.kind === "spot" ? 0 : 2 }) : "-"}</div>`
        + `<div class="cc-s">${escapeHtml(v.label)}${v.eligible ? "" : " · <i>실거래 후보 아님</i>"}</div>`
        + `<div class="ln-pos">${p ? `${side} ${Number(p.px).toLocaleString()} → <b class="${p.net_pct >= 0 ? "up" : "down"}">${pcs(p.net_pct)}</b> · 남은 ${left}<br><small>${escapeHtml(p.why || "")}</small>`
          : `보유 없음 · 조건이 맞으면 들어갑니다${v.trend && v.trend.ok != null ? `<br><small>${escapeHtml(v.trend.text)}</small>` : ""}`}</div>`
        + `<div class="ln-pro">${escapeHtml(v.promote.why)} · 누적 ${v.total.n}회 ${lkrw(v.total.net_krw)}</div>`;
    }
    $("#lnCap").textContent = lkrw(d.capital);
    $("#lnCapSub").textContent = `자동 · 내 자산의 ${Math.round(d.share * 100)}% · 코인마다 절반` + (d.kind === "spot" ? (d.upbit ? " · 업비트 연결됨" : " · 업비트 키 없음 (가상만)") : " · 선물은 가상 매매");
    $("#lnTune").textContent = d.tune_status + (d.tune_at ? ` · ${new Date(d.tune_at * 1000).toLocaleString("ko-KR", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })}` : "");
    $("#lnTuneBody").innerHTML = Object.entries(cs).map(([c, v]) => {
      const t = v.tune;
      if (!t) return `<div class="tr"><b>${c}</b><span class="fam no">아직 계산 전: 연구 결과 기본값으로 가상 매매</span></div>`;
      const fams = Object.values(t.families).map((f) => `<div><span class="${f.eligible ? "ok" : "no"}">${f.eligible ? "후보" : "탈락"}</span> ${escapeHtml(f.label)} · `
        + f.oos.map((x, i) => `${i ? "올해" : "작년"} ${pcs(x.net, 1)} (낙폭 ${(x.mdd * 100).toFixed(0)}%, ${x.n}회)`).join(" · ")
        + `<br><small>${escapeHtml(f.pick)} · 4년 ${pcs(f.full.net, 0)} · 낙폭 ${(f.full.mdd * 100).toFixed(0)}%</small></div>`).join("");
      return `<div class="tr"><b>${c}</b><div class="fam">${fams || "평가할 기록 부족"}</div></div>`;
    }).join("");
    $("#lnDoctor").innerHTML = Object.entries(cs).map(([c, v]) => {
      const x = v.doctor;
      return `<div><b>${c} · ${x ? escapeHtml(x.verdict) : "아직 진단 전"}</b><br>${x ? escapeHtml(x.action) : "하루 한 번 최근 30일 실제 결과와 같은 기간 백테스트를 비교합니다"}</div>`;
    }).join("");
    const trs = Object.entries(cs).flatMap(([c, v]) => v.trades.map((t) => ({ ...t, c }))).sort((a, b) => b.t_out - a.t_out).slice(0, 30);
    $("#lnCount").textContent = `${trs.length}건`;
    $("#lnTrades").innerHTML = trs.length ? trs.map((t) => `<li><span>${new Date(t.t_out * 1000).toLocaleString("ko-KR", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })}</span>`
      + `<span>${t.c} ${t.side > 0 ? "매수" : "매도"} ${t.live ? "<b>실거래</b>" : "가상"} · ${escapeHtml(t.why)}</span>`
      + `<span class="${t.net_pct >= 0 ? "up" : "down"}">${pcs(t.net_pct)} · ${lkrw(t.net_krw)}</span></li>`).join("")
      : '<li class="empty">아직 거래가 없습니다. 조건이 맞으면 들어갑니다.</li>';
    $("#lnLog").innerHTML = (d.log || []).map((x) => `<li><span>${new Date(x.t * 1000).toLocaleString("ko-KR", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })}</span><span>${escapeHtml(x.m)}</span></li>`).join("")
      || '<li class="empty">아직 기록이 없습니다.</li>';
  }
  $("#lnRetune").addEventListener("click", async () => {
    const r = await fetch(`/api/lane?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ k: laneKind(), action: "retune" }) }).then((x) => x.json()).catch(() => null);
    if (r) toast(r.msg || (r.ok ? "시작했습니다" : "실패"), !r.ok);
  });
  $("#lnShare").addEventListener("click", async () => {
    const cur = L.data ? Math.round(L.data.share * 100) : 5;
    const v = prompt("내 자산 중 이 탭에 쓸 몫 (%)", String(cur));
    if (v == null) return;
    const r = await fetch(`/api/lane?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ k: laneKind(), action: "share", value: Number(v) / 100 }) }).then((x) => x.json()).catch(() => null);
    if (r) toast(r.ok ? "바꿨습니다" : r.msg, !r.ok);
    pollLane();
  });

  // ------------------------------------------------------------ 전체 현황 (주식 + 코인)
  const D = { chart: null, lines: {}, data: null, key: "" };
  const DCOL = ["#ececec", "#f2b33d", "#2fbf71", "#4f8cff", "#c77dff", "#ff8fab", "#5eead4"];
  const KIND = { live: "실거래", paper: "페이퍼", demo: "데모" };
  function initDashChart() {
    const LW = window.LightweightCharts;
    if (LW && !D.achart) {                  // 전체 자산 · 넣은 돈 (두 선의 차이 = 투자로 불어난 돈)
      D.achart = LW.createChart($("#assetChart"), {
        autoSize: true,
        layout: { background: { color: "#000" }, textColor: "#6b6b70", fontSize: 11, fontFamily: '"Pretendard Variable", Pretendard, sans-serif', attributionLogo: false },
        grid: { vertLines: { visible: false }, horzLines: { color: "rgba(255,255,255,.035)" } },
        rightPriceScale: { borderColor: "rgba(255,255,255,.08)" }, timeScale: { borderColor: "rgba(255,255,255,.08)" },
        crosshair: { mode: 0 }, handleScroll: false, handleScale: false,
        localization: { priceFormatter: (p) => Math.round(p / 10000).toLocaleString("ko-KR") + "만" },
      });
      D.aTotal = D.achart.addAreaSeries({ lineColor: "#ececec", lineWidth: 2, topColor: "rgba(236,236,236,.12)", bottomColor: "rgba(236,236,236,0)",
        priceLineVisible: false, lastValueVisible: false });
      D.aPrin = D.achart.addLineSeries({ color: "#6b6b70", lineWidth: 1, lineStyle: 2, priceLineVisible: false, lastValueVisible: false });
    }
    if (D.chart || !LW) return;
    D.chart = LW.createChart($("#dashChart"), {
      autoSize: true,
      layout: { background: { color: "#000" }, textColor: "#6b6b70", fontSize: 11, fontFamily: '"Pretendard Variable", Pretendard, sans-serif', attributionLogo: false },
      grid: { vertLines: { color: "rgba(255,255,255,.035)" }, horzLines: { color: "rgba(255,255,255,.035)" } },
      rightPriceScale: { borderColor: "rgba(255,255,255,.08)" }, timeScale: { borderColor: "rgba(255,255,255,.08)" },
      crosshair: { mode: 0 }, localization: { priceFormatter: (p) => Math.round(p).toLocaleString("ko-KR") + "원" },
    });
  }
  async function pollDash() {
    const d = await fetch(`/api/overview?t=${T}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
    if (!d) return;
    D.data = d;
    if (S.view === "dash") renderDash(d);
    pollAdvice();
  }
  // ------------------------------------------------------------ 자산 배분 판단 (Claude)
  let advAt = 0;
  async function pollAdvice(force) {
    if (!force && performance.now() - advAt < 30000) return;
    advAt = performance.now();
    const a = await fetch(`/api/advice?t=${T}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
    if (!a || a.ok === false && !a.last) { $("#adv").hidden = true; return; }
    (a.alerts || []).forEach((x) => toast("자산 배분: " + x.split("\n")[0]));
    renderAdvice(a);
  }
  function renderAdvice(a) {
    $("#adv").hidden = false;
    $("#advCash").textContent = a.cash ? `${Math.round(a.cash).toLocaleString("ko-KR")}원` : "입력";
    const L = a.last;
    $("#advRun").disabled = !!a.running;
    $("#advRun").textContent = a.running ? "판단하는 중…" : "다시 판단";
    if (!L) {
      $("#advSum").textContent = a.error || "아직 판단이 없습니다. '다시 판단'을 누르면 바로 판단합니다 (Claude API 키 필요).";
      return;
    }
    const t = new Date(L.at * 1000);
    $("#advMeta").textContent = `${t.getMonth() + 1}/${t.getDate()} ${String(t.getHours()).padStart(2, "0")}:${String(t.getMinutes()).padStart(2, "0")} 판단`
      + (L.total ? ` · 총자산 ${wonK(L.total)}` : "") + ` · 다음 판단까지 ${Math.ceil((a.next_in || 0) / 60)}분 · 투자 자문이 아닙니다`;
    $("#advSum").textContent = L.summary || "";
    $("#advTg").innerHTML = (L.targets || []).map((x) => `<div class="adv-row" title="${escapeHtml(x.why || "")}"><span>${escapeHtml(x.bucket)}</span>`
      + `<i class="adv-bar"><b style="width:${Math.min(100, x.pct)}%"></b></i><em>${x.pct.toFixed(0)}%</em><small>${escapeHtml(x.why || "")}</small></div>`).join("");
    $("#advMv").innerHTML = (L.moves || []).length ? L.moves.map((m) => `<li><span class="adv-u ${m.urgency.startsWith("지금") ? "now" : ""}">${escapeHtml(m.urgency)}</span>`
      + `<b>${escapeHtml(m.from)} → ${escapeHtml(m.to)}</b> ${Math.round(m.krw).toLocaleString("ko-KR")}원<small>${escapeHtml(m.why || "")}</small></li>`).join("")
      : '<li class="empty">지금은 옮길 돈이 없습니다</li>';
    $("#advWatch").innerHTML = (L.watch || []).map((w) => `<p>· ${escapeHtml(w)}</p>`).join("");
  }
  $("#advRun").addEventListener("click", async () => {
    $("#advRun").disabled = true; $("#advRun").textContent = "판단하는 중…";
    const r = await fetch(`/api/advice?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action: "run" }) })
      .then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
    if (!r.ok) toast(r.msg || "판단하지 못했습니다", true);
    pollAdvice(true);
  });
  $("#advCash").addEventListener("click", async () => {
    const cur = (($("#advCash").textContent || "").replace(/[^0-9]/g, "")) || "";
    const v = prompt("토스·업비트 밖에 있는 투자 가능한 현금 (원)", cur);
    if (v == null) return;
    const r = await fetch(`/api/advice?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ cash: v }) })
      .then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
    toast(r.msg || (r.ok ? "저장했습니다" : "실패"), !r.ok);
    pollAdvice(true);
  });
  // 자금 배분 제안: 옮길 곳·이유·바로 할 수 있는 동작
  const ALV = { move: "옮기기", warn: "주의", info: "참고" };
  // 새 자금 배분 제안(환전·운용 금액·장기 계획)이 생기면 오른쪽 아래에 한 번 알린다 (본 제안은 다시 띄우지 않음)
  function allocToast(items) {
    let seen = {};
    try { seen = JSON.parse(localStorage.getItem("dtb.alSeen") || "{}"); } catch (e) { /* 저장소 없음 */ }
    const fresh = items.filter((i) => i.level !== "info" && !seen[i.key + "|" + i.title]);
    const t = $("#alToast");
    if (!fresh.length || S.view === "dash") return;
    const it = fresh[0];
    $("#atTitle").textContent = it.title;
    $("#atNotes").textContent = (it.why && it.why[0]) || it.detail || "";
    t.dataset.keys = JSON.stringify(fresh.map((i) => i.key + "|" + i.title));
    if (t.hidden) { t.hidden = false; requestAnimationFrame(() => t.classList.add("in")); }
  }
  function allocToastSeen() {
    const t = $("#alToast");
    try {
      const seen = JSON.parse(localStorage.getItem("dtb.alSeen") || "{}");
      for (const k of JSON.parse(t.dataset.keys || "[]")) seen[k] = Date.now();
      for (const k of Object.keys(seen)) if (Date.now() - seen[k] > 30 * 86400e3) delete seen[k];   // 30일 지난 기록은 정리
      localStorage.setItem("dtb.alSeen", JSON.stringify(seen));
    } catch (e) { /* 저장 못 해도 동작 */ }
    t.classList.remove("in"); setTimeout(() => { t.hidden = true; }, 300);
  }
  $("#atGo").addEventListener("click", () => { allocToastSeen(); showView("dash"); });
  $("#atLater").addEventListener("click", allocToastSeen);
  function renderAlloc(a) {
    const items = (a && a.items) || [];
    S.allocN = items.filter((i) => i.level !== "info").length;
    const tab = $("#navDash");
    if (tab) { let dot = tab.querySelector(".adot"); if (!dot) { dot = document.createElement("i"); dot.className = "adot"; tab.appendChild(dot); } dot.hidden = !S.allocN; dot.title = `자금 배분 제안 ${S.allocN}건`; }
    allocToast(items);
    S.allocAuto = !!(a && a.auto_sweep);
    $("#alAuto").hidden = true;                 // 12-09: 장기 모으기는 완전 자동 (제안 수락 방식 없음)
    $("#alAuto").classList.toggle("on", S.allocAuto);
    $("#alloc").hidden = !items.length && !S.allocAuto;
    const box = $("#allocList"), key = JSON.stringify(items.map((i) => [i.key, i.title, i.detail, i.why]));
    if (box.dataset.k === key) return;
    box.dataset.k = key;
    box.innerHTML = "";
    items.forEach((it, n) => {
      const el = document.createElement("div");
      el.className = `al-item ${it.level}`; el.style.animationDelay = n * 60 + "ms";
      const route = it.from && it.to ? `<span class="al-route">${escapeHtml(it.from)}<i></i>${escapeHtml(it.to)}</span>` : "";
      el.innerHTML = `<div class="al-top"><span class="al-lv">${ALV[it.level] || ""}</span><b>${escapeHtml(it.title)}</b>${route}</div>
        <p>${escapeHtml(it.detail)}</p>${(it.why || []).length ? `<details class="al-why"><summary>판단 근거 ${it.why.length}가지</summary><ul>${it.why.map((w) => `<li>${escapeHtml(w)}</li>`).join("")}</ul></details>` : ""}<div class="al-btns"></div>`;
      const bx = el.querySelector(".al-btns");
      const ac = it.action;
      if (ac) {
        const b = document.createElement("button"); b.type = "button"; b.className = "btn" + (ac.kind === "cmd" ? " arm" : " ghost"); b.textContent = ac.label;
        let armed = null;
        b.addEventListener("click", async () => {
          if (ac.kind === "open") { if (ac.view) showView(ac.view); else switchMarket(ac.market); return; }
          if (!armed) { b.textContent = "한 번 더 누르면 적용"; armed = setTimeout(() => { armed = null; b.textContent = ac.label; }, 5000); return; }
          clearTimeout(armed); armed = null; b.disabled = true;
          const r = await fetch(`/api/cmd?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ cmd: ac.cmd, arg: ac.arg, market: ac.market }) })
            .then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
          if (r.ok) {
            await fetch(`/api/alloc?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ key: it.key, applied: true }) });
            if (r.save && S.states.KR) S.states.KR.save = r.save;
            b.textContent = "적용했습니다"; setTimeout(pollDash, 600);
          } else { b.disabled = false; b.textContent = r.msg || "실패"; }
        });
        bx.appendChild(b);
      }
      const later = document.createElement("button"); later.type = "button"; later.className = "btn ghost";
      later.textContent = ac && ac.decline ? "거절 (30일)" : "3일 동안 숨기기";
      later.addEventListener("click", async () => {
        el.classList.add("gone");
        await fetch(`/api/alloc?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(ac && ac.decline ? { key: it.key, decline: true } : { key: it.key, dismiss: true }) });
        setTimeout(pollDash, 300);
      });
      bx.appendChild(later);
      box.appendChild(el);
    });
  }
  let alArm = null;
  $("#alAuto").addEventListener("click", async () => {
    const b = $("#alAuto"), to = !S.allocAuto;
    if (to && !alArm) {                     // 켤 때만 한 번 더 확인 (실거래에서 장기 모으기 금액을 자동으로 바꿈)
      b.textContent = "한 번 더 누르면 장기 계획 제안을 자동으로 수락합니다"; b.classList.add("armed");
      alArm = setTimeout(() => { alArm = null; b.classList.remove("armed"); renderAlloc({ ...(D.data || {}).alloc, auto_sweep: S.allocAuto }); }, 5000);
      return;
    }
    clearTimeout(alArm); alArm = null; b.classList.remove("armed");
    const r = await fetch(`/api/alloc?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ auto: to }) })
      .then((x) => x.json()).catch(() => null);
    if (r) { if (D.data) D.data.alloc = r; renderAlloc(r); }
  });
  const manW = (v) => {                     // 1,234만원 · 1.2억
    const a = Math.abs(v), sg = v < 0 ? "−" : "";
    if (a >= 1e8) return sg + (a / 1e8).toFixed(a >= 1e9 ? 1 : 2).replace(/\.?0+$/, "") + "억원";
    if (a >= 1e4) return sg + Math.round(a / 1e4).toLocaleString("ko-KR") + "만원";
    return sg + Math.round(a).toLocaleString("ko-KR") + "원";
  };
  // 환율 따로 보기: 달러로 들고 있는 돈, 환율이 지금 어디쯤인지, 환율 때문에 생긴 손익
  function renderFx(f) {
    const box = $("#asFx");
    box.hidden = !f;
    if (!f) return;
    const usd = (v) => "$" + Math.round(v).toLocaleString("en-US");
    const ex = f.exp, mk = f.market;
    const dd = f.prev ? f.now - f.prev : null;
    const sg = (v, d = 1) => (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(d);
    const rows = [];
    rows.push(`<div class="fx-h"><b>환율</b><span class="fx-now">${f.now.toLocaleString("ko-KR", { minimumFractionDigits: 1, maximumFractionDigits: 1 })}원</span>`
      + (dd != null ? `<span class="${dd > 0 ? "up" : dd < 0 ? "down" : ""}">어제보다 ${sg(dd)}원</span>` : "") + "</div>");
    if (ex && ex.usd >= 1) {
      rows.push(`<div>달러 자산 <b>${usd(ex.usd)}</b> (현금 ${usd(ex.cash_usd)} · 미국 주식 ${usd(ex.stock_usd)}) · 내 자산의 ${(ex.share * 100).toFixed(0)}%`
        + ` · 환율 10원 움직이면 <b>${wonK(ex.per10)}</b></div>`);
    }
    if (mk) {
      rows.push(`<div>20일 평균 ${mk.ma20.toLocaleString("ko-KR", { maximumFractionDigits: 1 })}원보다 ${sg(mk.gap)}원 · `
        + `1년 범위 ${Math.round(mk.lo1y).toLocaleString("ko-KR")}~${Math.round(mk.hi1y).toLocaleString("ko-KR")}원 중 아래에서 ${(mk.pct1y * 100).toFixed(0)}%</div>`);
    }
    if (f.gain != null && Math.abs(f.gain) >= 1) rows.push(`<div>기록 시작 이후 환율로 생긴 손익 <b class="${f.gain >= 0 ? "up" : "down"}">${sWon(f.gain)}</b></div>`);
    box.innerHTML = rows.join("");
    box.title = "환율은 맞히기 어려워 봇은 방향을 예측하지 않습니다. 달러로 바꿀 때는 전체 탭 환전 판단처럼 나눠 바꾸는 쪽을 권합니다.";
  }

  function renderAssets(a, tax) {
    const tx = $("#asTax");
    tx.hidden = !(tax && tax.trades);
    if (tax && tax.trades) {
      tx.textContent = `미국 양도차익(올해, 봇 실거래) ${sWon(tax.gain)} · 기본공제 남음 ${wonK(tax.left)}`
        + (tax.tax > 0 ? ` · 예상 세금 ${wonK(tax.tax)}` : "") + " · 참고용";
      tx.title = `해외주식 양도차익은 한 해 합계에서 250만원을 빼고 22%(지방소득세 포함). 다음 해 5월 신고.\n봇 실거래만 셉니다 (직접 사고판 종목은 빠짐). 환율은 거래일에 기록한 값${tax.fx_estimated ? `, ${tax.fx_estimated}건은 지금 환율로 추정` : ""}.\n세무 판단은 세무사나 증권사 안내로 확인하세요.`;
    }
    const box = $("#assetBand");
    box.hidden = !a;
    if (!a) return;
    const now = a.now && a.now.total != null ? a.now.total : a.total;
    $("#asTotal").textContent = now != null ? wonK(now) : "-";
    const g = $("#asGain"), sub = $("#asSub");
    if (!a.ready) {
      g.textContent = "";
      sub.textContent = now != null
        ? "기록을 시작하는 중: 봇이 아무것도 들고 있지 않을 때(장 마감 뒤) 첫 기준점을 찍습니다"
        : "실거래 계좌를 읽으면 표시됩니다";
    } else {
      const sd = a.start_day.slice(5).replace("-", "/");
      const ddTxt = a.dd != null && a.dd <= -0.01 ? ` · 고점 대비 ${pct(a.dd, 1)}` : "";
      g.innerHTML = `<span class="${cls(Math.round(a.gain))}">투자로 ${sWon(a.gain)} (${pct(a.twr)})</span><small>${sd} 시작 이후${ddTxt}</small>`;
      const t = new Date(a.at * 1000);
      const hm = `${t.getMonth() + 1}/${t.getDate()} ${String(t.getHours()).padStart(2, "0")}:${String(t.getMinutes()).padStart(2, "0")}`;
      const pt = a.parts || {};
      const named = [["봇 실현", pt.bot], ["보유 주식", pt.stock], ["환율", pt.fx], ["수수료 등", pt.other], ["이전 기록", pt.earlier]]
        .filter(([, v]) => v && Math.abs(v) >= 1).map(([k, v]) => `${k} ${sWon(v)}`);
      g.title = "투자로 불어난 돈 나누기: " + (named.join(" · ") || "아직 없음")
        + "\n실제 토스 계좌만 셉니다. 페이퍼·후보·코인 가상 매매 손익은 들어가지 않습니다.";
      if (named.length) g.insertAdjacentHTML("beforeend", `<small class="as-parts">${escapeHtml(named.join(" · "))}</small>`);
      const parts = [`시작 ${manW(a.start_total)}`];
      if (Math.abs(a.flow) >= 1) parts.push(`입출금 ${a.flow > 0 ? "+" : ""}${manW(a.flow)} (추정, 수익에서 뺌)`);
      parts.push(`${hm} 기준`);
      sub.textContent = parts.join(" · ");
      sub.title = "토스는 입출금 내역을 주지 않아서, 주가·환율·봇 손익으로 설명되지 않는 변화를 입출금으로 봅니다. 배당도 여기에 들어갈 수 있습니다."
        + ((a.flows || []).length ? "\n최근 입출금 추정: " + a.flows.map((f) => `${new Date(f.t * 1000).toLocaleDateString("ko-KR")} ${sWon(f.amount)}`).join(", ") : "");
    }
    const days = a.days || [];
    if (D.achart) {
      const key = JSON.stringify(days);
      if (key !== D.akey) {
        D.akey = key;
        D.aTotal.setData(days.map(([d, tot]) => ({ time: d, value: tot })));
        D.aPrin.setData(days.map(([d, , pr]) => ({ time: d, value: pr })));
        if (days.length) D.achart.timeScale().fitContent();
      }
    }
    $("#assetEmpty").hidden = days.length >= 2;
    $("#assetChart").style.visibility = days.length >= 2 ? "visible" : "hidden";
    document.querySelector(".as-lg").hidden = days.length < 2;
  }
  // 페이퍼 vs 실거래: 같은 신호(같은 종목 5분 안 매수)끼리 가격·수익률 차이, 한쪽만 한 거래
  const bp = (v) => (v == null ? "-" : `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v).toFixed(0)}bp`);
  const pp = (v) => (v == null ? "-" : `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v * 100).toFixed(2)}%p`);
  function renderCompare(c) {
    c = c || {};
    const rows = [];
    Object.entries(c).forEach(([m, v]) => (v.days || []).forEach((d) => rows.push({ m, ...d })));
    rows.sort((a, b) => (a.day < b.day ? 1 : a.day > b.day ? -1 : a.m.localeCompare(b.m)));
    const key = JSON.stringify(rows);
    $("#cmpEmpty").hidden = rows.length > 0;
    if ($("#cmpRows").dataset.k === key) return;
    $("#cmpRows").dataset.k = key;
    const sum = $("#cmpSum"); sum.innerHTML = "";
    Object.entries(c).forEach(([m, v]) => {
      const x = v.sum;
      if (!x) return;
      sum.insertAdjacentHTML("beforeend", `<span>${m === "US" ? "미국" : "국내"} ${x.days}일<b>같은 거래 ${x.matched}/${x.live_n}</b></span>`
        + `<span>매수가<b>${bp(x.entry_bps)}</b></span><span>매도가<b>${bp(x.exit_bps)}</b></span><span>거래당 수익률<b class="${cls(x.ret_gap == null ? 0 : x.ret_gap)}">${pp(x.ret_gap)}</b></span>`
        + `<span>실거래만<b>${x.live_only}</b> · 페이퍼만<b>${x.paper_only}</b></span>`);
    });
    sum.title = "매수가 +는 실거래가 더 비싸게 샀다는 뜻, 매도가 +는 실거래가 더 싸게 팔았다는 뜻입니다 (1bp = 0.01%). 수익률 차이는 같은 거래의 실거래 − 페이퍼.";
    const box = $("#cmpRows"); box.innerHTML = "";
    rows.forEach((d) => {
      const el = document.createElement("div"); el.className = "crow";
      const one = [...d.live_only.map((n) => "실 " + n), ...d.paper_only.map((n) => "페 " + n)];
      const warn = (v) => (v != null && Math.abs(v) >= 20 ? " bad" : "");
      el.innerHTML = `<span>${d.day.slice(5).replace("-", "/")}</span><span>${d.m === "US" ? "미국" : "국내"}</span>`
        + `<span>${d.live_n} · ${d.paper_n}</span><span>${d.matched}</span>`
        + `<span class="${warn(d.entry_bps)}">${bp(d.entry_bps)}</span><span class="${warn(d.exit_bps)}">${bp(d.exit_bps)}</span>`
        + `<span class="${d.ret_gap == null ? "" : cls(d.ret_gap)}">${pp(d.ret_gap)}</span><span class="one" title="${escapeHtml(one.join(", "))}">${escapeHtml(one.join(", ") || "-")}</span>`;
      box.appendChild(el);
    });
  }
  // 후보 전략 vs 지금 전략: 같은 시세·같은 가상 금액으로 나란히 돈 페이퍼 성적
  function renderCand(c) {
    const box = $("#candSum");
    const items = Object.entries(c || {}).filter(([, v]) => v);
    box.hidden = !items.length;
    box.innerHTML = items.map(([m, v]) => {
      const better = v.b_ret - v.a_ret;
      return `<div class="cand-row"><b>${m === "US" ? "미국" : "국내"}</b>`
        + `<span>후보 <i>${escapeHtml(v.label || "")}</i> <b class="${cls(v.b_ret)}">${pct(v.b_ret)}</b> <small>${v.b_n}회</small></span>`
        + `<span>지금 <i>${escapeHtml(v.active_label || "")}</i> <b class="${cls(v.a_ret)}">${pct(v.a_ret)}</b> <small>${v.a_n}회</small></span>`
        + `<span class="muted">${v.since.slice(5).replace("-", "/")}부터 ${v.days}일 · 차이 <b class="${cls(better)}">${pp(better)}</b> · 리플레이 ${v.replay_days}일 후보 ${pct(v.replay_score)} vs 지금 ${pct(v.active_score)}`
        + (v.fresh && v.fresh.n ? ` · 처음 보는 ${v.fresh.n}일 <b class="${cls(v.fresh.sum - v.fresh.base)}">${pct(v.fresh.sum)}</b> vs ${pct(v.fresh.base)}` : "") + `</span></div>`;
    }).join("");
  }
  // 주간 AI 진단 · 손절 뒤 60분 · 시간대별 · 자동 제외 · 경제 일정
  const mkLabel = (m) => (m === "US" ? "미국" : "국내");
  function renderReview(v) {
    v = v || {};
    $("#rvMeta").textContent = v.at ? `${v.at.slice(5, 10).replace("-", "/")} ${v.at.slice(11, 16)} 진단 · 지난 7일 · 제안은 리플레이 검증을 통과해야만 쓰입니다`
      : v.key === false ? "Claude API 키가 있어야 합니다 (설정 > AI·재료)" : "토요일 09:00 에 지난 한 주를 Claude 가 읽고 정리합니다";
    $("#rvRun").disabled = !!v.running || v.key === false;
    $("#rvRun").textContent = v.running ? "진단하는 중…" : rvArm ? "한 번 더 누르면 진단 (약 100원 이내)" : "지금 진단";
    const key = JSON.stringify(v.markets || {});
    if ($("#rvBody").dataset.k === key) return;
    $("#rvBody").dataset.k = key;
    const ms = Object.entries(v.markets || {});
    if (!ms.length) { $("#rvBody").innerHTML = '<p class="empty">아직 진단이 없습니다.</p>'; return; }
    $("#rvBody").innerHTML = ms.map(([m, r]) => !r.ok
      ? `<div class="rv-m"><h3>${mkLabel(m)}</h3><p class="muted">${escapeHtml(r.error || "진단하지 못했습니다")}</p></div>`
      : `<div class="rv-m"><h3>${mkLabel(m)}</h3><p>${escapeHtml(r.summary || "")}</p>`
        + ((r.findings || []).length ? `<ul>${r.findings.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>` : "")
        + (r.candidates || []).map((c) => `<div class="rv-c">시험할 후보 <b>${escapeHtml(c.name)}</b> · ${escapeHtml(c.why || "")}<br><code>${escapeHtml(JSON.stringify(c.overrides))}</code></div>`).join("")
        + ((r.watch || []).length ? `<ul>${r.watch.map((x) => `<li>다음 주: ${escapeHtml(x)}</li>`).join("")}</ul>` : "") + "</div>").join("");
  }
  // 대시보드 '다음 할 일' (자동 판단·조합 탐색·장기 모으기·동전주 분봉)
  function renderNext(v) {
    const card = $("#nextCard");
    const rows = (v && v.rows) || [];
    card.hidden = !rows.length;
    if (!rows.length) return;
    const q = v.queue || {};
    $("#nextQ").textContent = q.now ? `지금 PC 계산: ${q.now}${(q.wait || []).length ? ` · 다음 ${q.wait.join(" → ")}` : ""}` : "PC 가 장 밖에서 하는 계산 · 30초마다";
    const key = JSON.stringify(rows);
    if ($("#nxRows").dataset.k === key) return;
    $("#nxRows").dataset.k = key;
    $("#nxRows").innerHTML = rows.map((r) => `<div class="nx-row${r.busy ? " busy" : ""}"><b>${escapeHtml(r.k)}</b><span>${escapeHtml(r.t)}</span></div>`).join("");
  }
  // 조합 탐색: 시험한 수 · 통과 · 앞으로 검증 · 감도(값 하나만 바꿨을 때)
  const XP_ST = { nb: "이웃 확인 중", wait: "새 날짜 줄", dup: "같은 매매", promoted: "앞으로 검증 중", spike: "한 점만 좋음", fwdfail: "새 날짜에서 실패",
    done: "교체 조건 미달", nbdone: "이웃 조합" };
  const ppx = (v) => (v == null ? "-" : `${v >= 0 ? "+" : ""}${(v * 100).toFixed(2)}%p`);
  const XPW = {};                                  // 조합 탐색 진행 막대: 항목별 마지막 길이 (다시 그릴 때 거기서부터 채움)
  function renderExplore(v) {
    v = v || {};
    const on = v.on !== false;
    $("#xpToggle").textContent = on ? "끄기" : "켜기";
    $("#xpToggle").dataset.on = on ? "1" : "0";
    $("#xpMeta").textContent = on ? "장이 끝난 뒤 PC 가 쉬는 동안 조합을 하나씩 리플레이 · 찾은 조합도 새 날짜 5일을 더 이겨야 씁니다"
      : "꺼져 있습니다 (자동 판단은 그대로)";
    const key = JSON.stringify(v);
    if ($("#xpBody").dataset.k === key) return;
    $("#xpBody").dataset.k = key;
    const ms = Object.entries(v.markets || {});
    if (!ms.length) { $("#xpBody").innerHTML = '<p class="empty">장이 끝나면 시작합니다.</p>'; return; }
    $("#xpBody").innerHTML = ms.map(([m, x]) => {
      const head = `<div class="xp-sum">시험 <b>${x.n || 0}</b>개 (오늘 ${x.today || 0}) · 최근 10일에서 걸러짐 ${x.rejected10 || 0} · 전체 기간 ${x.full || 0} · 교체 조건 통과 <b>${x.passed || 0}</b></div>`;
      const pg = x.progress || {};
      const share = pg.values_total ? pg.values / pg.values_total : 0;
      const bar = (d, t, k) => {
        const w = t ? Math.round(d / t * 100) : 0, from = XPW[`${m}:${k}`] ?? 0;
        return `<span class="xp-bar"><i style="width:${from}%" data-w="${w}" data-k="${escapeHtml(`${m}:${k}`)}"></i></span>`;
      };
      const prog = pg.values_total ? `<p class="xp-h">진행률</p><ul class="xp-prog">`
        + `<li><span>시험해 본 값</span>${bar(pg.values, pg.values_total, "all")}<b>${pg.values}/${pg.values_total}</b> <small>${Math.round(share * 100)}%</small></li>`
        + (pg.fams || []).map((f) => `<li><span>${escapeHtml(f.label)}</span>${bar(f.done, f.total, f.label)}<b>${f.done}/${f.total}</b></li>`).join("")
        + `</ul>` + ((pg.untried || []).length ? `<p class="muted">아직 안 해 본 값이 있는 항목: ${pg.untried.map(escapeHtml).join(", ")}</p>` : "") : "";
      const lk = x.lookback;
      const lkHtml = lk ? `<p class="xp-h">비교 기간</p><ul><li><b>${lk.lb}거래일</b>`
        + (lk.lb !== 60 ? ` · 바꾼 뒤 ${lk.fwd_n}일 <span class="${cls(lk.mine - lk.base)}">${pct(lk.mine)}</span> vs 60일 ${pct(lk.base)}`
          + ` <small>${lk.fwd_n < 10 ? "사후 검증 중 (10일부터 판정)" : lk.mine >= lk.base ? "유지" : "주의"}</small>` : " (기본)")
        + ((lk.blocked || []).length ? ` · 쉬는 기간 ${lk.blocked.map((b) => b + "일").join(", ")}` : "") + `</li></ul>` : "";
      const prom = (x.promoted || []).map((p) => `<li class="${p.ok ? "ok" : ""}">${p.ok ? "✓ " : ""}<b>${escapeHtml(p.label)}</b> · 올린 뒤 ${p.fwd_n}/${p.need}거래일 `
        + `<span class="${cls(p.fwd_sum - p.fwd_base)}">${pct(p.fwd_sum)}</span> vs 기본 ${pct(p.fwd_base)}</li>`).join("");
      const pl = x.pool || {};
      const pool = pl.n || pl.retest ? `<p class="muted">새 날짜 줄: 과거 성적을 통과한 조합 ${pl.n || 0}개를 매일 새 거래일로 확인 중`
        + (pl.judged ? ` · ${pl.need}일 넘게 본 ${pl.judged}개 중 <b>${pl.ok}</b>개가 기본보다 나음` : "")
        + (pl.retest ? ` · 새 체결 방식으로 다시 확인할 것 ${pl.retest}개` : "") + `</p>` : "";
      const top = (x.top || []).map((t) => `<li><b>${escapeHtml(t.label)}</b> · 기본 대비 <span class="${cls(t.gap)}">${ppx(t.gap)}</span>`
        + ` <small>${XP_ST[t.st] || ""}</small></li>`).join("");
      const sens = (x.sens || []).slice(0, 5).map((t) => `<li>${escapeHtml(t.label)} <span class="${cls(t.d10)}">${ppx(t.d10)}</span></li>`).join("");
      const ev = (x.events || []).slice(0, 3).map((e) => `<li>${escapeHtml(e.text)}</li>`).join("");
      return `<div class="rv-m"><h3>${mkLabel(m)}</h3>${head}${prog}${lkHtml}`
        + (prom ? `<p class="xp-h">앞으로 검증 (새 날짜에서 기본 이상이어야 고름)</p><ul>${prom}</ul>` : "")
        + pool
        + (top ? `<p class="xp-h">기본보다 나은 조합 (전체 기간)</p><ul>${top}</ul>` : "")
        + (sens ? `<p class="xp-h">값 하나만 바꿨을 때 (지금 전략 대비 · 최근 10거래일)</p><ul>${sens}</ul>` : "")
        + (ev ? `<p class="xp-h">최근 일</p><ul>${ev}</ul>` : "")
        + `<p class="muted">${escapeHtml(x.status || "")}</p></div>`;
    }).join("");
    requestAnimationFrame(() => requestAnimationFrame(() => {
      $("#xpBody").querySelectorAll(".xp-bar i[data-w]").forEach((i) => { i.style.width = i.dataset.w + "%"; XPW[i.dataset.k] = Number(i.dataset.w); });
    }));
  }
  $("#xpToggle").addEventListener("click", async () => {
    const on = $("#xpToggle").dataset.on !== "1";
    $("#xpToggle").disabled = true;
    await fetch(`/api/explore?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ on }) })
      .then((x) => x.json()).catch(() => null);
    $("#xpToggle").disabled = false;
    renderExplore({ ...((D.data || {}).explore || {}), on });
  });
  let rvArm = null;
  $("#rvRun").addEventListener("click", async () => {
    if (!rvArm) { rvArm = setTimeout(() => { rvArm = null; renderReview((D.data || {}).review); }, 5000); renderReview((D.data || {}).review); return; }
    clearTimeout(rvArm); rvArm = null;
    $("#rvRun").disabled = true; $("#rvRun").textContent = "진단하는 중…";
    const r = await fetch(`/api/review?t=${T}`, { method: "POST" }).then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
    toast(r.msg || (r.ok ? "진단했습니다" : "진단하지 못했습니다"), !r.ok);
    renderReview(r);
    pollDash();
  });
  function renderStops(st) {
    st = st || {};
    const parts = [], recent = [];
    Object.entries(st).forEach(([m, v]) => {
      [["live", "실거래"], ["paper", "페이퍼"]].forEach(([k, lb]) => {
        const x = v && v[k];
        if (!x) return;
        parts.push(`<span>${mkLabel(m)} ${lb} 손절 ${x.n}회<b>회복 ${x.recovered}회 (${Math.round(x.recovered_pct * 100)}%)</b></span>`
          + `<span>손절 뒤 최고<b class="up">${pct(x.up_after)}</b> 최저<b class="down">${pct(x.down_after)}</b></span>`);
        if (x.hint) parts.push(`<span class="hint">${mkLabel(m)} ${lb}: ${escapeHtml(x.hint)}</span>`);
      });
      (v && v.recent || []).forEach((r) => recent.push({ m, ...r }));
    });
    $("#stSum").innerHTML = parts.join("") || '<span class="muted">손절 기록이 쌓이면 장 마감 뒤 분석합니다</span>';
    recent.sort((a, b) => ((a.exit_time || "") < (b.exit_time || "") ? 1 : -1));
    $("#stList").innerHTML = recent.slice(0, 10).map((r) => `<li><span>${(r.exit_time || "").slice(5, 16).replace("T", " ").replace("-", "/")}</span>`
      + `<span>${escapeHtml(r.name || r.symbol)} <small>${r.mode === "live" ? "실거래" : "페이퍼"}</small></span>`
      + `<span>${r.recovered ? `<b class="up">${r.mins_to_back}분 뒤 매수가 회복</b>` : "회복 안 함"} · 최고 ${pct(r.up_after)} · 60분 뒤 ${pct(r.close_after)}</span></li>`).join("");
  }
  // 오늘 하루: 흩어져 있던 오늘 숫자를 시장마다 한 줄로
  function renderToday(t) {
    const box = $("#todayCard");
    const ents = Object.entries(t || {});
    box.hidden = !ents.length;
    if (!ents.length) return;
    const money = (m, v) => m === "US" ? (v >= 0 ? "+" : "−") + "$" + Math.abs(v).toFixed(2) : sWon(v);
    const side = (m, lb, x) => !x ? "" : `<span class="td-s"><i>${lb}</i><b class="${x.net > 0 ? "up" : x.net < 0 ? "down" : ""}">${money(m, x.net)}</b> ${x.n}회${x.held ? ` · 보유 ${x.held}` : ""}</span>`;
    $("#tdRows").innerHTML = ents.map(([m, v]) => {
      const top = (v.block_top || []).map(([k, n]) => `${escapeHtml(k)} ${n}`).join(", ");
      return `<div class="td-row"><span class="td-m">${mkLabel(m)} <small>${escapeHtml(v.phase || "")}</small></span>`
        + `<span class="td-s"><i>신호</i><b>${v.signals}</b>${v.blocked ? ` · 막힘 ${v.blocked}${top ? ` (${top})` : ""}` : ""}</span>`
        + `<span class="td-s"><i>시장 잠금</i><b>${v.lock_min}분</b></span>`
        + side(m, "실거래", v.live) + side(m, "페이퍼", v.paper) + side(m, "후보", v.cand) + "</div>";
    }).join("");
  }
  // 막힌 신호: 거래량 부족·시장 잠금 등으로 안 산 신호가 60분 뒤 어땠는지 (기준이 너무 빡빡한지 보는 자료)
  function renderMissed(ms) {
    ms = ms || {};
    const parts = [], recent = [];
    Object.entries(ms).forEach(([m, v]) => {
      const sm = v && v.sum;
      if (sm) {
        sm.rows.slice(0, 3).forEach((x) => {
          parts.push(`<span>${mkLabel(m)} ${escapeHtml(x.block)} ${x.n}번<b>60분 뒤 평균 <i class="${x.close_after >= 0 ? "up" : "down"}">${pct(x.close_after)}</i></b></span>`
            + `<span>목표 먼저<b class="up">${x.target_first}</b> 손절 먼저<b class="down">${x.stop_first}</b></span>`);
          if (x.hint) parts.push(`<span class="hint">${mkLabel(m)} ${escapeHtml(x.block)}: ${escapeHtml(x.hint)}</span>`);
        });
      }
      (v && v.recent || []).forEach((r) => recent.push({ m, ...r }));
    });
    $("#msSum").innerHTML = parts.join("") || '<span class="muted">막힌 신호가 쌓이면 장 마감 뒤 확인합니다</span>';
    recent.sort((a, b) => ((a.t || "") < (b.t || "") ? 1 : -1));
    $("#msList").innerHTML = recent.slice(0, 10).map((r) => `<li><span>${(r.t || "").slice(5, 16).replace("T", " ").replace("-", "/")}</span>`
      + `<span>${escapeHtml(r.name || r.symbol)} <small>${escapeHtml(r.block)}</small></span>`
      + `<span>${r.first === "target" ? '<b class="up">목표 먼저</b>' : r.first === "stop" ? '<b class="down">손절 먼저</b>' : "둘 다 안 닿음"}`
      + ` · 최고 ${pct(r.up_after)} · 60분 뒤 ${pct(r.close_after)}</span></li>`).join("");
  }
  // ------------------------------------------------------------ 봇에게 묻기 (Claude)
  const ask = { busy: false, qk: "" };
  // 빠른 질문: 지금 보고 있는 화면과 상태에 맞게 바뀐다
  function askPresets() {
    const g = groupOf();
    if (g === "dash") return ["자산 배분을 어떻게 하면 좋을까?", "오늘 전체 손익 요약해줘", "어느 전략이 제일 잘 되고 있어?", "옮겨야 할 돈이 있어?"];
    if (g === "hold") return ["장기 모으기는 지금 어떻게 되고 있어?", "지금 모으기 계획이 괜찮아?", "모은 주식 손익은 어때?", "하루 금액을 바꾸면 어떻게 돼?"];
    if (S.view === "coin") return ["김프가 지금 어때?", "김프 헤지는 언제 들어가?", "지금까지 김프 매매 결과는?", "김프가 왜 마이너스야?"];
    if (S.view === "cspot" || S.view === "cfut") {
      const sp = S.view === "cspot";
      return [sp ? "코인 현물은 왜 지금 안 사?" : "코인 선물은 왜 지금 안 들어가?", "어떤 전략으로 매매해?", sp ? "실거래는 언제 시작돼?" : "선물 백테스트 결과는?", "최근 진단 결과는?"];
    }
    const st = (vk().endsWith("_P") ? S.pstates[S.market] : vk().endsWith("_C") ? S.cstates[S.market] : S.states[S.market]) || {};
    const open = ["OPENING", "TRADING", "NO_NEW_ENTRY", "LIQUIDATION"].includes(st.phase);
    const pos = (st.positions || []).length, halted = st.risk && st.risk.manual_pause, locked = st.regime && st.regime.locked;
    const nm = mkName(S.market);
    const q = [];
    if (S.market.endsWith("_N")) q.push("동전주는 언제 실거래로 바뀌어?");
    if (vk().endsWith("_C")) q.push("후보 전략이 지금 전략보다 나아?");
    if (halted && !st.shadow) q.push("자동매매가 왜 꺼져 있어?");
    if (open) {
      if (pos) q.push("지금 보유 종목은 언제 팔아?");
      else q.push(`${nm} 지금 왜 안 사?`);
      if (locked) q.push("시장 필터는 언제 풀려?");
      q.push("감시 종목 중 제일 가까운 건 뭐야?");
    } else {
      q.push(`${nm} 오늘 어땠어?`, "다음 장엔 어떤 전략이야?");
    }
    q.push("거래가 적은 이유가 뭐야?", "최근 막힌 신호는 어땠어?");
    return [...new Set(q)].slice(0, 4);
  }
  function askQuick() {
    const qs = askPresets(), k = qs.join("|");
    if (k === ask.qk) return;
    ask.qk = k;
    $("#askQuick").innerHTML = qs.map((x) => `<button type="button">${escapeHtml(x)}</button>`).join("");
  }
  const askView = () => ({ view: groupOf() === "stock" ? vk() : S.view, label: groupOf() === "stock" ? mkName(vk()) : S.view });
  function askOpen(open) {
    const p = $("#askPanel"), b = $("#btnAsk");
    if (open === !p.hidden) return;
    b.setAttribute("aria-expanded", String(open));
    if (open) {
      askQuick();
      p.hidden = false; p.classList.add("opening"); void p.offsetWidth;
      requestAnimationFrame(() => p.classList.remove("opening"));
      setTimeout(() => $("#askIn").focus(), 60);
    } else {
      p.classList.add("closing");
      setTimeout(() => { p.hidden = true; p.classList.remove("closing"); }, reduceMotion() ? 0 : 200);
    }
  }
  function askAdd(kind, text) {
    const d = document.createElement("div");
    d.className = "ask-m " + kind; d.textContent = text;
    $("#askLog").appendChild(d); $("#askLog").scrollTop = $("#askLog").scrollHeight;
    return d;
  }
  async function askSend(q) {
    q = (q || "").trim();
    if (!q || ask.busy) return;
    ask.busy = true; $("#askGo").disabled = true; $("#askIn").value = "";
    askAdd("q", q);
    const w = askAdd("a wait", "상태를 읽고 생각하는 중");
    try {
      const r = await fetch(`/api/ask?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ q, ...askView() }) })
        .then((x) => x.json()).catch(() => ({ ok: false, msg: "프로그램에 연결하지 못했습니다" }));
      w.classList.remove("wait");
      if (r.ok) {
        w.textContent = r.answer;
        const u = r.usage || {};
        if (u.spent_usd != null) $("#askUse").textContent = `오늘 Claude 사용 $${Number(u.spent_usd).toFixed(3)}` + (Number(u.limit_usd) > 0 ? ` / $${Number(u.limit_usd).toFixed(2)}` : "");
      } else { w.classList.add("err"); w.textContent = r.msg || "답을 받지 못했습니다"; }
    } finally {
      ask.busy = false; $("#askGo").disabled = false; $("#askLog").scrollTop = $("#askLog").scrollHeight;
    }
  }
  $("#btnAsk").addEventListener("click", () => askOpen($("#askPanel").hidden));
  // 12-11 간단히 보기: 기본은 핵심만 (자산·오늘 손익·자동매매 켜고 끄기·보유·최근 활동). 분석 패널은 '자세히'에서
  const SIMPLE_KEY = "ui.simple";
  function setSimple(on) {
    document.body.classList.toggle("simple", on);
    const b = $("#btnSimple");
    b.textContent = on ? "자세히" : "간단히";
    b.setAttribute("aria-pressed", String(!on));
    b.title = on ? "분석 패널까지 모두 보기 (단축키 V)" : "핵심만 보기 (단축키 V)";
    try { localStorage.setItem(SIMPLE_KEY, on ? "1" : "0"); } catch (e) { /* 저장 못 해도 화면은 바뀜 */ }
    requestAnimationFrame(() => window.dispatchEvent(new Event("resize")));   // 숨겼다 보인 차트 크기 다시 맞춤
  }
  {
    let on = true;
    try { const v = localStorage.getItem(SIMPLE_KEY); if (v !== null) on = v === "1"; } catch (e) { /* 기본: 간단히 */ }
    setSimple(on);
  }
  $("#btnSimple").addEventListener("click", () => setSimple(!document.body.classList.contains("simple")));
  document.addEventListener("keydown", (e) => {
    if ((e.key === "v" || e.key === "V") && !e.ctrlKey && !e.metaKey && !e.altKey
        && !/^(INPUT|TEXTAREA|SELECT)$/.test((e.target && e.target.tagName) || "") && !document.querySelector("dialog[open]")) {
      setSimple(!document.body.classList.contains("simple"));
    }
  });
  $("#askClose").addEventListener("click", () => askOpen(false));
  $("#askClear").addEventListener("click", async () => {
    $("#askLog").innerHTML = "";
    await fetch(`/api/ask?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ clear: true }) }).catch(() => null);
  });
  $("#askForm").addEventListener("submit", (e) => { e.preventDefault(); askSend($("#askIn").value); });
  $("#askIn").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); askSend($("#askIn").value); }
    if (e.key === "Escape") askOpen(false);
  });
  $("#askQuick").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) askSend(b.textContent); });
  setInterval(() => { if (!$("#askPanel").hidden && !ask.busy) askQuick(); }, 4000);
  // 묻기 창 밖을 누르면 닫는다 (묻기 버튼·대화창 안은 그대로)
  document.addEventListener("mousedown", (e) => {
    const p = $("#askPanel");
    if (p.hidden || p.contains(e.target) || $("#btnAsk").contains(e.target) || document.querySelector("dialog[open]")) return;
    askOpen(false);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && !e.ctrlKey && !e.metaKey && $("#lock").hidden
        && !/^(INPUT|TEXTAREA|SELECT)$/.test((document.activeElement || {}).tagName || "") && !document.querySelector("dialog[open]")) {
      e.preventDefault(); askOpen(true);
    }
  });

  let ttMarket = "KR";
  $("#ttSeg").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    ttMarket = b.dataset.m; $("#ttSeg").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
    renderTimes((D.data || {}).times);
  });
  function renderTimes(t) {
    const v = (t || {})[ttMarket];
    const sl = ((D.data || {}).slip || {})[ttMarket];
    const st = sl && sl.stats ? Object.entries(sl.stats).sort() : [];
    $("#ttSlip").innerHTML = st.length ? "실거래 매수 체결 불리함 (최근 20거래일): " + st.map(([b, x]) =>
      `<span class="${(sl.strict || []).includes(b) ? "bad" : ""}">${b} ${x.avg.toFixed(1)}틱·${x.n}회${(sl.strict || []).includes(b) ? " → 조건 좁힘" : ""}</span>`).join(" · ")
      : "실거래 매수가 쌓이면 시간대별 체결 불리함을 보고, 평균 2틱 이상 나쁜 시간대(8회 이상)는 진입 조건을 좁힙니다";
    const cell = (c) => (!c ? "<span>-</span>" : `<span>${c.n}회 · ${Math.round(c.win * 100)}% · <b class="${cls(c.avg)}">${pct(c.avg)}</b>`
      + `<i style="width:${Math.min(60, Math.abs(c.sum) * 1500)}px;background:${c.sum >= 0 ? "#ff5c5c" : "#4f8cff"}"></i></span>`);
    const rows = v && ((v.hours || []).length || (v.weekdays || []).length) ? [...(v.hours || []), { k: "—" }, ...(v.weekdays || [])] : [];
    $("#ttRows").innerHTML = rows.length ? rows.map((r) => r.k === "—" ? '<div class="tt-row muted"><span>요일</span></div>'
      : `<div class="tt-row"><span>${r.k}</span>${cell(r.live)}${cell(r.paper)}</div>`).join("") : '<p class="empty">거래가 쌓이면 시각별로 나눠 봅니다</p>';
  }
  function renderAutoblock(ab) {
    const items = [];
    Object.entries(ab || {}).forEach(([m, list]) => (list || []).forEach((b) => items.push({ m, ...b })));
    $("#abList").innerHTML = items.length ? items.map((b) => `<li><span>${mkLabel(b.m)}</span><span><b>${escapeHtml(b.name)}</b> <small>${escapeHtml(b.reason)} · ${b.until.slice(5).replace("-", "/")}까지</small></span>`
      + `<button type="button" class="btn ghost" data-m="${b.m}" data-s="${escapeHtml(b.symbol)}">풀기</button></li>`).join("") : '<li class="muted">지금 제외된 종목이 없습니다</li>';
  }
  $("#abList").addEventListener("click", async (e) => {
    const b = e.target.closest("button[data-s]"); if (!b) return;
    if (!b.dataset.armed) { b.dataset.armed = "1"; b.textContent = "한 번 더"; setTimeout(() => { b.dataset.armed = ""; b.textContent = "풀기"; }, 4000); return; }
    const r = await fetch(`/api/cmd?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cmd: "unblock", arg: b.dataset.s, market: b.dataset.m }) }).then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
    toast(r.ok ? "자동 제외를 풀었습니다 (이번 기간 동안)" : r.msg, !r.ok);
    setTimeout(pollDash, 500);
  });
  function renderEvents(evs) {
    const list = [], checks = [];
    let stale = false;
    Object.entries(evs || {}).forEach(([m, ev]) => {
      if (!ev) return;
      const t = ev.today;
      if (t && (t.names || []).length) list.push({ m, day: t.day, names: t.names, big: t.size_factor < 1, today: true, off: t.rules_on === false });
      (ev.upcoming || []).forEach((u) => list.push({ m, ...u }));
      if (t && t.stale) stale = true;
      const c = ev.check;
      if (c) {
        const ms = Object.values(c.modes || {}).map((x) => `${escapeHtml(x.label)} <b class="${cls(x.sum)}">${pct(x.sum)}</b>`).join(" · ");
        checks.push(`${mkLabel(m)} 리플레이 · 일정 있는 ${c.days}일: ${ms || `켬 ${pct(c.on)} vs 끔 ${pct(c.off)}`} → 가장 나은 방식: <b>${escapeHtml(c.best_label || c.verdict)}</b>`);
      }
      if (t && t.mode_label && (t.names || []).length) checks.push(`${mkLabel(m)} 오늘 적용: ${escapeHtml(t.mode_label)}`);
    });
    list.sort((a, b) => (a.day < b.day ? -1 : a.day > b.day ? 1 : a.m.localeCompare(b.m)));
    $("#evCheck").innerHTML = checks.map((x) => `<span>${x}</span>`).join("") || '<span class="muted">자동 판단 표가 다시 계산되면 규칙 켬·끔을 같은 날들로 비교합니다</span>';
    $("#evList").innerHTML = (stale ? '<li class="down">경제 일정표가 끝났습니다. 자동 갱신이 안 되면 업데이트가 필요합니다</li>' : "")
      + (list.length ? list.map((u) => `<li class="${u.big ? "big" : ""}"><span>${u.day.slice(5).replace("-", "/")}${u.today ? " 오늘" : ""}</span><span>${mkLabel(u.m)}</span><span>${u.names.map(escapeHtml).join(" · ")}${u.off ? " (규칙 꺼짐)" : ""}</span></li>`).join("")
        : '<li class="muted">앞으로 7일 동안 큰 일정이 없습니다</li>');
  }
  function renderDq(days) {
    const rows = (days || []).slice().reverse();
    const warn = (bad, txt) => `<span class="${bad ? "bad" : ""}">${txt}</span>`;
    $("#dqRows").innerHTML = rows.length ? rows.map((r) => {
      const err = Object.values(r.api_errors || {}).reduce((a, b) => a + b, 0);
      const gl = r.gaps_live || {}, gp = r.gaps_paper || {};
      return `<div class="dq-row ${(r.flags || []).length ? "flag" : ""}" title="${escapeHtml((r.flags || []).join(" · ") || "이상 없음")}">`
        + `<span>${r.day.slice(5).replace("-", "/")}</span><span>${mkLabel(r.market)}</span>`
        + warn(r.ws_down_s >= 60, r.ws_down_s ? `${Math.round(r.ws_down_s / 60)}분 (${r.ws_outages}번)` : "없음")
        + warn(r.reconnects >= 5, `${r.reconnects}회`)
        + warn((gl.missing || 0) + (gp.missing || 0) >= 3, `${gl.missing || 0}/${gl.checked || 0} · ${gp.missing || 0}/${gp.checked || 0}`)
        + warn(err >= 20 || r.api_429 >= 20, `${err}회${r.api_429 ? ` · 한도 ${r.api_429}` : ""}`)
        + warn(r.clock_skew != null && Math.abs(r.clock_skew) > 3, r.clock_skew == null ? "-" : `${r.clock_skew > 0 ? "+" : ""}${Number(r.clock_skew).toFixed(1)}초`)
        + "</div>";
    }).join("") : '<p class="empty">장이 끝나면 그날 기록이 생깁니다</p>';
  }
  function renderProof(p) {
    ["KR", "US"].forEach((m) => {
      const x = p && p[m];
      if (!x) return;
      $(`#ex${m}`).textContent = `${x.days}거래일 ${pc2(x.ret)}`;
      $(`#ex${m}`).className = cls(x.ret);
      $(`#ex${m}s`).textContent = `낙폭 ${pc2(x.mdd).replace("+", "")} · 후보 ${x.n}개 중 이익 ${x.plus}개${x.computing ? " · 계산 중" : ""}`;
    });
  }
  function renderDash(d, redraw) {
    renderProof(d.proof);
    renderAlloc(d.alloc);
    renderAssets(d.assets, d.tax);
    renderFx(d.fxv);
    renderCompare(d.compare);
    renderCand(d.cand);
    renderReview(d.review);
    renderNext(d.next);
    renderExplore(d.explore);
    renderStops(d.stops);
    renderMissed(d.missed);
    renderToday(d.today);
    renderTimes(d.times);
    renderAutoblock(d.autoblock);
    renderEvents(d.events);
    renderDq(d.dq);
    const rows = d.rows || [];
    const sum = (list, k) => list.reduce((a, r) => a + (r[k] || 0), 0);
    const live = rows.filter((r) => r.kind === "live" && !r.hold), paper = rows.filter((r) => r.kind !== "live" && !r.hold);
    const hr = rows.find((r) => r.hold);
    $("#dHoldCard").hidden = !hr;
    if (hr) {
      $("#dHoldN").textContent = hr.label.replace("모으기 · ", "") + (hr.kind === "live" ? "" : " · 가상");
      $("#dHoldV").textContent = hr.positions ? Math.round(hr.value).toLocaleString("ko-KR") + "원" : hr.running ? "모으는 중" : "꺼져 있음";
      const hs = $("#dHoldS");
      hs.innerHTML = hr.positions ? `넣은 돈 ${Math.round(hr.invested).toLocaleString("ko-KR")}원 · 평가 손익 <b class="${cls(Math.round(hr.cum))}">${sWon(hr.cum)}</b>` : escapeHtml(hr.detail || "");
    }
    const put = (id, v, on) => { const e = $(id); e.textContent = on ? sWon(v) : "-"; e.className = (e.classList.contains("dt-v") ? "dt-v " : "") + (on ? cls(Math.round(v)) : ""); };
    put("#dLiveToday", sum(live, "today"), live.length); put("#dLiveCum", sum(live, "cum"), live.length);
    put("#dPaperToday", sum(paper, "today"), paper.length); put("#dPaperCum", sum(paper, "cum"), paper.length);
    $("#dLiveN").textContent = live.length ? live.map((r) => r.label).join(" · ") : "실거래 중인 전략 없음";
    $("#dPaperN").textContent = paper.length ? `${paper.length}개 전략` : "";
    const held = sum(rows, "positions");
    $("#dPos").textContent = `${held}종목`;
    $("#dFx").textContent = d.fx ? `환율 ${d.fx.toFixed(1)}원 · 미국 주식은 원화로 환산` : "환율 확인 중";
    const box = $("#dashRows");
    rows.forEach((r, i) => {
      let el = box.querySelector(`[data-k="${r.key}"]`);
      if (!el) {
        el = document.createElement("div"); el.className = "drow"; el.dataset.k = r.key; el.tabIndex = 0;
        el.style.animationDelay = i * 50 + "ms";
        el.innerHTML = `<span class="dn"><b></b><small></small></span><span class="ds"><i></i><span></span></span><span><b class="v td"></b><small class="sub tdo"></small></span><span><b class="v cm"></b></span><span><b class="v tr"></b><small class="sub wr"></small></span><span><b class="v cp"></b></span>`;
        const go = () => (r.key === "KR" || r.key === "US" || /^(KR|US)_N$/.test(r.key) ? openMarket(r.key, "live")
          : /^(KR|US)_P$/.test(r.key) ? openMarket(r.key.slice(0, -2), "paper")
          : /^(KR|US)_C$/.test(r.key) ? openMarket(r.key.slice(0, -2), "cand") : r.key === "SAVE" ? showView("hold") : showView("coin"));
        el.addEventListener("click", go);
        el.addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
        box.appendChild(el);
      }
      el.querySelector(".dn b").innerHTML = `${escapeHtml(r.label)}<span class="kind ${r.kind}">${r.hold ? "장기 · " : ""}${KIND[r.kind] || r.kind}</span>`;
      el.classList.toggle("is-hold", !!r.hold);
      el.querySelector(".dn small").textContent = r.note || "";
      const st = el.querySelector(".ds i");
      st.textContent = r.hold ? (r.running ? "켜짐" : "꺼짐") : r.running ? "실행 중" : (r.kind === "paper" ? "시세 확인 중" : "정지됨"); st.className = r.running ? "on" : "";
      el.querySelector(".ds span").textContent = r.state || "";
      const td = el.querySelector(".td"); td.textContent = r.fx_missing || r.hold ? "-" : sWon(r.today); td.className = "v td " + cls(Math.round(r.today));
      el.querySelector(".tdo").textContent = r.hold ? (r.positions ? (r.pos_text || "").split(" · ")[0] : "") : r.positions ? `보유 ${r.positions} · 평가 ${sWon(r.open)}` : "";
      const cm = el.querySelector(".cm"); cm.textContent = r.trades ? sWon(r.cum) : "-"; cm.title = r.hold ? "평가 손익 (팔지 않은 상태)" : ""; cm.className = "v cm " + (r.trades ? cls(Math.round(r.cum)) : "");
      el.querySelector(".tr").textContent = r.trades ? `${r.trades}회` : "-";
      el.querySelector(".wr").textContent = r.hold ? (r.trades ? "매수" : "") : r.trades ? `승률 ${Math.round((r.wins / r.trades) * 100)}%` : "";
      el.querySelector(".cp").textContent = r.capital ? wonK(r.capital) : "-";
    });
    // 누적 손익 선
    const key = JSON.stringify(rows.map((r) => [r.key, r.days]));
    if (D.chart && (redraw || key !== D.key)) {
      D.key = key;
      let any = false;
      const lg = $("#dashLegend"); lg.innerHTML = "";
      rows.forEach((r, i) => {
        let acc = 0;
        const pts = (r.days || []).map(([day, v]) => ({ time: day, value: (acc += v) }));
        if (pts.length) {                       // 첫 거래일 전날을 0 으로 두어 선이 0 에서 출발하게
          const d0 = new Date(pts[0].time + "T00:00:00Z"); d0.setUTCDate(d0.getUTCDate() - 1);
          pts.unshift({ time: d0.toISOString().slice(0, 10), value: 0 });
        }
        if (!D.lines[r.key]) D.lines[r.key] = D.chart.addLineSeries({ color: DCOL[i % DCOL.length], lineWidth: 2, lineStyle: r.kind === "live" ? 0 : 2,
          priceLineVisible: false, lastValueVisible: true });
        else D.lines[r.key].applyOptions({ color: DCOL[i % DCOL.length] });
        D.lines[r.key].setData(pts);
        if (pts.length) { any = true; lg.insertAdjacentHTML("beforeend", `<span class="lg c${i % DCOL.length}">${escapeHtml(r.label)}</span>`); }
      });
      $("#dashEmpty").hidden = any; $("#dashChart").style.visibility = any ? "visible" : "hidden";
      if (any) D.chart.timeScale().fitContent();
    }
  }
  setInterval(() => { if (S.view === "dash") pollDash(); }, 3000);
  setInterval(() => { if (S.view !== "dash" && $("#lock").hidden) fetch(`/api/overview?t=${T}`).then((r) => (r.ok ? r.json() : null)).then((d) => d && renderAlloc(d.alloc)).catch(() => {}); }, 60000);
  // 자산 배분 판단(Claude) 알림도 어느 화면에서든 (12-09: 대시보드를 열어야만 떴다)
  setInterval(() => { if (S.view !== "dash" && $("#lock").hidden) pollAdvice(true); }, 60000);
  $("#dHoldCard").addEventListener("click", () => showView("hold"));
  $("#dHoldCard").addEventListener("keydown", (e) => { if (e.key === "Enter") showView("hold"); });
  function initCoinChart() {
    const LW = window.LightweightCharts;
    if (C.chart || !LW) return;
    C.chart = LW.createChart($("#coinChart"), {
      autoSize: true,
      layout: { background: { color: "#000" }, textColor: "#6b6b70", fontSize: 11, fontFamily: '"Pretendard Variable", Pretendard, sans-serif', attributionLogo: false },
      grid: { vertLines: { color: "rgba(255,255,255,.035)" }, horzLines: { color: "rgba(255,255,255,.035)" } },
      rightPriceScale: { borderColor: "rgba(255,255,255,.08)" },
      timeScale: { borderColor: "rgba(255,255,255,.08)", timeVisible: true, secondsVisible: false },
      crosshair: { mode: 0 },
      localization: { priceFormatter: (p) => p.toFixed(2) + "%" },
    });
    C.line = C.chart.addLineSeries({ color: "#ececec", lineWidth: 2, priceLineColor: "rgba(255,255,255,.35)" });
  }
  async function pollCoin() {
    const d = await fetch(`/api/coin?t=${T}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
    if (!d) return;
    C.data = d;
    const sm = document.querySelector('#mkt button[data-m="COIN"] small');
    if (sm && d.quote) sm.textContent = "김프 " + pc2(d.quote.k, 1);
    if (S.view === "coin") renderCoin(d);
  }
  function renderCoin(d, redraw) {
    const q = d.quote, st = d.stats;
    $("#ckStatus").textContent = d.error ? `${d.status} · ${d.error}` : d.status;
    if (!q) return;
    const kn = $("#ckNow");
    tweenNumber(kn, q.k * 100, (v) => (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(2) + "%");
    kn.className = "cc-v " + cls(q.k);
    $("#cuNow").textContent = pc2(q.ku); $("#cuNow").className = "cc-v sm " + cls(q.ku);
    $("#cuSub").textContent = `업비트 테더 ${wonK(q.usdt)}`;
    const f = d.funding || {};
    $("#cfNow").textContent = f.rate == null ? "-" : pc2(f.rate, 4);
    $("#cfNow").className = "cc-v sm " + (f.rate > 0 ? "up" : f.rate < 0 ? "down" : "");
    $("#cfSub").textContent = f.rate == null ? "" : `${f.rate >= 0 ? "매도 쪽이 받음" : "매도 쪽이 냄"} · 연 ${pc2(f.rate * 3 * 365, 1)}`;
    $("#cpKr").textContent = wonK(q.kr);
    $("#cpUs").textContent = "$" + q.us.toLocaleString("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
    $("#cpFx").textContent = q.fx.toFixed(1) + "원";
    if (st) {
      $("#ckSub").textContent = `7일 평균 ${pc2(st.mean)} · 평균에서 ${st.z == null ? "-" : (st.z >= 0 ? "+" : "−") + Math.abs(st.z).toFixed(1)}σ`;
      const lo = Math.min(st.lo, q.k, st.in_at), hi = Math.max(st.hi, q.k, st.out_at), span = hi - lo || 1;
      const x = (v) => Math.min(100, Math.max(0, ((v - lo) / span) * 100));
      $("#kbIn").style.width = x(st.in_at) + "%";
      $("#kbOut").style.width = (100 - x(st.out_at)) + "%";
      $("#kbMean").style.left = x(st.mean) + "%";
      const now = $("#kbNow"); now.style.left = x(q.k) + "%";
      now.className = "kb-now" + (q.k <= st.in_at ? " buy" : q.k >= st.out_at ? " sell" : "");
      $("#kbLo").textContent = pc2(lo); $("#kbHi").textContent = pc2(hi);
      $("#kbRule").textContent = `매수 ${pc2(st.in_at)} 이하 · 정리 ${pc2(st.out_at)} 이상`;
    } else {
      $("#ckSub").textContent = "7일 기록을 모으는 중";
    }
    // 페이퍼 포지션
    const p = d.pos, ps = $("#cpState");
    $("#cpBreak").hidden = !p;
    if (p) {
      ps.textContent = `보유 중 · ${p.days < 1 ? Math.max(1, Math.round(p.days * 24)) + "시간" : p.days.toFixed(1) + "일"}째`;
      ps.className = "cp-state on";
      $("#cpWhy").textContent = `김프 ${pc2(p.k)} 에 진입 → 지금 ${pc2(p.k_now)} · ${wonK(p.notional)} · ${p.qty.toFixed(5)} BTC`;
      const set = (id, v) => { const e = $(id); e.textContent = pc2(v); e.className = cls(v); };
      set("#cbK", p.kimp_pct); set("#cbFx", p.fx_pct); set("#cbFund", p.fund_pct); set("#cbCost", -p.cost_pct);
      $("#cbNet").textContent = `${pc2(p.net_pct)} · ${sWon(p.net_krw)}`; $("#cbNet").className = cls(p.net_pct);
    } else {
      ps.textContent = "대기 중"; ps.className = "cp-state";
      $("#cpWhy").textContent = st ? `김프가 ${pc2(st.in_at)} 이하로 내려오면 진입합니다 (지금 ${pc2(q.k)})` : "기록을 모은 뒤 판단합니다";
    }
    renderTether(d.tether);
    const tt = d.total || { n: 0, net_krw: 0, wins: 0 };
    bumpText($("#ctNet"), tt.n ? sWon(tt.net_krw) : "-");
    $("#ctNet").className = cls(tt.net_krw);
    $("#ctSub").textContent = tt.n ? `${tt.n}회 · 이익 ${tt.wins}회` : "아직 거래 없음";
    $("#cnBtn").textContent = wonK(d.notional);
    const futs = (d.futs || [d.fut]).filter(Boolean);
    const ut = d.tether || {};
    const all = (d.trades || []).map((t) => ({ ...t, kind: "k" }))
      .concat((ut.trades || []).map((t) => ({ ...t, kind: "u" })))
      .concat(...futs.map((f) => (f.trades || []).map((t) => ({ ...t, kind: "f", coin: f.coin }))))
      .sort((a, b) => b.t_out - a.t_out).slice(0, 40);
    $("#ctCount").textContent = all.length ? `${(tt.n || 0) + ((ut.total && ut.total.n) || 0) + futs.reduce((a, f) => a + ((f.total && f.total.n) || 0), 0)}회` : "";
    const key = JSON.stringify(all);
    if (C.trKey !== key) {
      C.trKey = key;
      const ul = $("#coinTrades");
      if (all.length) {
        ul.innerHTML = "";
        const fmtT = (t) => { const x = new Date(t * 1000); return `${x.getMonth() + 1}/${x.getDate()} ${String(x.getHours()).padStart(2, "0")}:${String(x.getMinutes()).padStart(2, "0")}`; };
        all.forEach((t) => {
          const li = document.createElement("li");
          const mid = t.kind === "k" ? `김프 헤지 <small>김프 ${pc2(t.k_in)} → ${pc2(t.k_out)} · 환율 ${pc2(t.fx_pct)} · 펀딩 ${pc2(t.fund_pct)}${t.why ? " · " + escapeHtml(t.why) : ""}</small>`
            : t.kind === "u" ? `테더 <small>${wonK(t.px_in)} → ${wonK(t.px_out)} · 김프 ${pc2(t.k_in)} → ${pc2(t.k_out)} · 환율 ${pc2(t.fx_pct)} · ${escapeHtml(t.why)}</small>`
            : `${COIN_KO[t.coin] || ""} 선물 ${t.side > 0 ? "매수" : "매도"} <small>$${Math.round(t.px_in).toLocaleString("en-US")} → $${Math.round(t.px_out).toLocaleString("en-US")} · ${escapeHtml(t.why)} · ${pc2(t.net_pct)}</small>`;
          li.innerHTML = `<span>${fmtT(t.t_in)} → ${fmtT(t.t_out)}</span><span>${mid}</span><b class="${cls(t.net_krw)}">${sWon(t.net_krw)}</b>`;
          ul.appendChild(li);
        });
      }
    }
    renderFut(d.futs || [d.fut]);
    // 차트
    if (C.line && d.series && (redraw || d.series.length !== C.n || !C.drawn)) {
      C.n = d.series.length; C.drawn = true;
      C.line.setData(d.series.map(([t, k]) => ({ time: t + 9 * 3600, value: k * 100 })));
      C.lines.forEach((l) => C.line.removePriceLine(l)); C.lines = [];
      if (st) {
        C.lines.push(C.line.createPriceLine({ price: st.in_at * 100, color: "#2fbf71", lineWidth: 1, lineStyle: 2, title: "매수" }));
        C.lines.push(C.line.createPriceLine({ price: st.mean * 100, color: "#6b6b70", lineWidth: 1, lineStyle: 1, title: "평균" }));
        C.lines.push(C.line.createPriceLine({ price: st.out_at * 100, color: "#f2b33d", lineWidth: 1, lineStyle: 2, title: "정리" }));
      }
      if (!C.fit) { C.fit = true; C.chart.timeScale().fitContent(); }
    } else if (C.line && d.series && d.series.length) {
      const [t, k] = d.series[d.series.length - 1];
      C.line.update({ time: t + 9 * 3600, value: q.k * 100 });
    }
  }
  // 테더만 사고팔기 (김프 헤지와 같은 신호, 업비트만)
  function renderTether(u) {
    if (!u) return;
    const p = u.pos, st = u.stats, ps = $("#utState");
    $("#utBreak").hidden = !p;
    ps.className = "cp-state" + (u.holding ? " on" : "");
    if (p) {
      ps.textContent = `보유 중 · ${p.days < 1 ? Math.max(1, Math.round(p.days * 24)) + "시간" : p.days.toFixed(1) + "일"}째`;
      $("#utWhy").textContent = `${wonK(p.px)} 에 사서 지금 ${wonK(p.px_now)} · ${wonK(p.notional)} · 김프 ${pc2(p.k)} → ${pc2(p.k_now)}`;
      [["#utK", p.kimp_pct], ["#utFx", p.fx_pct], ["#utCost", -p.cost_pct]].forEach(([id, v]) => { const e = $(id); e.textContent = pc2(v); e.className = cls(v); });
      $("#utNet").textContent = `${pc2(p.net_pct)} · ${sWon(p.net_krw)}`; $("#utNet").className = cls(p.net_pct);
    } else {
      ps.textContent = u.holding ? "보유 중 · 호가 기다리는 중" : "대기 중";
      $("#utWhy").textContent = st ? `테더 김프가 ${pc2(st.in_at)} 이하로 내려오면 삽니다 (평균 ${pc2(st.mean)})` : "기록을 모은 뒤 판단합니다";
    }
    const t = u.total || { n: 0, net_krw: 0, wins: 0 };
    bumpText($("#utSum"), t.n ? sWon(t.net_krw) : "-"); $("#utSum").className = cls(t.net_krw);
    $("#utSub").textContent = t.n ? `${t.n}회 · 이익 ${t.wins}회` : "아직 거래 없음";
    $("#utRoi").textContent = t.n && u.notional ? pc2(t.net_krw / u.notional) : "-"; $("#utRoi").className = cls(t.net_krw);
    const k = (C.data && C.data.total) || {};
    $("#utRoiSub").textContent = k.n && C.data.notional ? `헤지는 ${pc2(k.net_krw / (C.data.notional * 1.75))} (총자금 1.75배로 계산)` : "";
  }
  const COIN_KO = { BTC: "비트코인", ETH: "이더리움" };
  function renderFut(list) {
    list = (list || []).filter(Boolean);
    if (!list.length) return;
    const box = $("#futList");
    const hrs = (s) => (s >= 3600 ? `${Math.floor(s / 3600)}시간 ${Math.floor((s % 3600) / 60)}분` : `${Math.max(1, Math.round(s / 60))}분`);
    const usd0 = (v) => "$" + v.toLocaleString("en-US", { maximumFractionDigits: v > 10000 ? 0 : 1 });
    list.forEach((f) => {
      let el = box.querySelector(`[data-c="${f.coin}"]`);
      if (!el) {
        el = document.createElement("div"); el.className = "fut-item"; el.dataset.c = f.coin;
        el.innerHTML = `<div class="fi-h"><b></b><span class="fi-st"></span></div><p class="muted fi-why"></p>
          <div class="kbar" title="개인 계좌 롱/숏 비율: 최근 180일 기준에서 지금 위치"><i class="kb-zone in"></i><i class="kb-zone out sell"></i><i class="kb-now"></i></div>
          <div class="kbar-l"><span>숏 쏠림 → 매수</span><span class="fi-m"></span><span>롱 쏠림 → 매도</span></div>`;
        box.appendChild(el);
      }
      el.querySelector(".fi-h b").textContent = COIN_KO[f.coin] || f.coin;
      const st = el.querySelector(".fi-st"), p = f.pos;
      if (p) {
        st.textContent = `${p.side > 0 ? "매수(롱)" : "매도(숏)"} 보유 · ${pc2(p.net_pct)} · ${sWon(p.net_krw)}`;
        st.className = "fi-st " + (p.side > 0 ? "on" : "short");
        el.querySelector(".fi-why").textContent = `진입 ${usd0(p.px)} → 지금 ${usd0(p.now)} · ${hrs(p.left_s)} 뒤 정리 · 손절 ${usd0(p.stop_px)}`;
      } else {
        st.textContent = "대기 중"; st.className = "fi-st";
        el.querySelector(".fi-why").textContent = f.error ? f.error : f.status !== "실시간" ? f.status
          : f.hi != null ? `롱/숏 비율 ${f.ratio.toFixed(2)} · ${f.lo.toFixed(2)} 이하면 매수, ${f.hi.toFixed(2)} 이상이면 매도` : "180일 기록을 모으는 중";
      }
      if (f.hi != null && f.ratio != null) {
        const vals = (f.series || []).map((x) => x[1]);
        const lo = Math.min(f.lo, f.ratio, ...vals), hi = Math.max(f.hi, f.ratio, ...vals), span = hi - lo || 1;
        const x = (v) => Math.min(100, Math.max(0, ((v - lo) / span) * 100));
        el.querySelector(".kb-zone.in").style.width = x(f.lo) + "%"; el.querySelector(".kb-zone.out").style.width = (100 - x(f.hi)) + "%";
        const now = el.querySelector(".kb-now"); now.style.left = x(f.ratio) + "%";
        now.className = "kb-now" + (f.ratio <= f.lo ? " buy" : f.ratio >= f.hi ? " sell" : "");
        el.querySelector(".fi-m").textContent = `지금 ${f.ratio.toFixed(2)}`;
      }
    });
    const n = list.reduce((a, f) => a + ((f.total && f.total.n) || 0), 0), net = list.reduce((a, f) => a + ((f.total && f.total.net_krw) || 0), 0);
    const wins = list.reduce((a, f) => a + ((f.total && f.total.wins) || 0), 0);
    bumpText($("#ftNet"), n ? sWon(net) : "-"); $("#ftNet").className = cls(net);
    $("#ftSub").textContent = n ? `${n}회 · 이익 ${wins}회` : "아직 거래 없음";
    $("#fnBtn").textContent = wonK(list[0].notional);
  }
  let cnWhich = "kimp";
  const openCn = (which) => {
    cnWhich = which;
    $("#cnTitle").textContent = which === "fut" ? "코인 선물 페이퍼 1회 금액 (코인마다)" : "김프 헤지 페이퍼 1회 금액";
    const cur = which === "fut" ? C.data && C.data.fut && C.data.fut.notional : C.data && C.data.notional;
    $("#cnInput").value = cur || ""; $("#cnMsg").textContent = ""; $("#cnDialog").showModal();
  };
  $("#fnBtn").addEventListener("click", () => openCn("fut"));
  $("#btnProof").addEventListener("click", () => $("#proofDialog").showModal());
  $("#cnBtn").addEventListener("click", () => openCn("kimp"));
  $("#cnCancel").addEventListener("click", () => $("#cnDialog").close());
  $("#cnForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const r = await fetch(`/api/coin?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ notional: Number($("#cnInput").value), which: cnWhich }) }).then((x) => x.json()).catch(() => ({ ok: false, msg: "연결 오류" }));
    if (r.ok) { $("#cnDialog").close(); pollCoin(); } else $("#cnMsg").textContent = r.msg || "저장 실패";
  });
  setInterval(() => { if (document.body.classList.contains("ready")) pollCoin(); }, 5000);

  // ------------------------------------------------------------ 연결
  let ws, retry = 0;
  function connect() {
    ws = new WebSocket(`ws://${location.host}/ws?t=${T}`);
    ws.onopen = () => { retry = 0; clearTimeout(S.wsLostT); $("#wsLost").classList.remove("in"); };
    ws.onmessage = (ev) => {
      const m = JSON.parse(ev.data);
      const shadow = isShadowKey(m.m), base = shadow ? m.m.slice(0, -2) : m.m;
      if (m.kind === "state") {
        if (m.data) lkSet(m.data.live_lock);
        (!shadow ? S.states : m.m.endsWith("_C") ? S.cstates : S.pstates)[base] = m.data;
        S.halted = S.halted || {};
        if (m.data && m.data.risk && !(S.pendingRunUntil > Date.now())) S.halted[m.m] = m.data.risk.manual_pause;
      }
      if (m.kind === "fill" && (!shadow || m.m === vk())) fillSound(base, m.data);   // 페이퍼 체결음은 페이퍼를 볼 때만
      if (m.m && m.m !== vk()) {
        if (m.kind === "state") renderTabsSoon();
        return;
      }
      if (m.kind === "state") renderTabsSoon();
      switch (m.kind) {
        case "state": applyState(m.data); break;
        case "ticks": onTicks(m.data); break;
        case "log": addLog(m.data); break;
        case "chart": if (S.tf === "1m") setChart(m.data); else if (m.data?.symbol === S.selected) mergeMinute(m.data); break;
        case "fill":
          if (m.data.purpose === "EXIT") {
            const pos = (S.snap?.positions || []).find((p) => p.symbol === m.data.symbol);
            const ret = pos ? m.data.price / pos.avg_price - 1 : 0;
            S.lastExit[m.data.symbol] = { reason: m.data.reason, ret };
          }
          break;
        case "report": renderReport(m.data); break;
      }
    };
    ws.onclose = () => {
      // 12-10: 프로그램과 연결이 끊겨도 화면이 멈춘 것처럼만 보였다 → 1.5초 넘게 끊기면 위에 안내를 띄움 (다시 붙으면 사라짐)
      clearTimeout(S.wsLostT);
      S.wsLostT = setTimeout(() => $("#wsLost").classList.add("in"), 1500);
      setTimeout(connect, Math.min(5000, 500 * 2 ** retry++));
    };
  }

  // ------------------------------------------------------------ 체결 소리 (작게)
  let audio = null;
  let soundOn = true;
  try { soundOn = localStorage.getItem("dtb.sound") !== "off"; } catch (e) { /* */ }
  const sb = $("#btnSound");
  sb.setAttribute("aria-pressed", String(soundOn));
  sb.addEventListener("click", () => {
    soundOn = !soundOn; sb.setAttribute("aria-pressed", String(soundOn));
    try { localStorage.setItem("dtb.sound", soundOn ? "on" : "off"); } catch (e) { /* */ }
    if (soundOn) tone([660, 880], 0.05);
  });
  function tone(freqs, vol = 0.06, dur = 0.12) {
    try {
      audio = audio || new (window.AudioContext || window.webkitAudioContext)();
      freqs.forEach((f, i) => {
        const t0 = audio.currentTime + i * (dur + 0.03);
        const o = audio.createOscillator(), g = audio.createGain();
        o.type = "sine"; o.frequency.value = f;
        g.gain.setValueAtTime(0.0001, t0); g.gain.exponentialRampToValueAtTime(vol, t0 + 0.015);
        g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
        o.connect(g).connect(audio.destination); o.start(t0); o.stop(t0 + dur + 0.02);
      });
    } catch (e) { /* 소리 장치 없음 */ }
  }
  function fillSound(market, f) {
    if (!soundOn) return;
    if (f.purpose === "ENTRY") return tone([523, 784]);                 // 매수: 올라가는 두 음
    const st = S.states[market] || S.snap || {};
    const pos = (st.positions || []).find((p) => p.symbol === f.symbol);
    const win = pos ? f.price >= pos.avg_price : true;
    tone(win ? [784, 1047] : [392, 294], 0.05);                         // 매도: 이익이면 밝게, 손실이면 낮게
  }

  // ------------------------------------------------------------ 시작 잠금
  async function postJSON(url, body) {
    const r = await fetch(`${url}?t=${T}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    return r.json();
  }
  async function unlockFlow() {
    const st = await fetch(`/api/auth/status?t=${T}`).then((r) => r.json());
    if (st.state === "unlocked") {
      for (let i = 0; i < 120; i++) {            // 모드 전환 직후: 엔진이 다시 뜰 때까지
        const m = await fetch(`/api/markets?t=${T}`).then((r) => (r.ok ? r.json() : [])).catch(() => []);
        if (Array.isArray(m) && m.length) return;
        await new Promise((r) => setTimeout(r, 500));
      }
      return;
    }
    const lock = $("#lock");
    lock.hidden = false;
    await new Promise((resolve) => {
      if (st.state === "setup") {
        const f = $("#setupForm"); f.hidden = false;
        if (!st.pw) {                                      // 시작 암호 없음: 키는 Windows 암호화로 이 PC·이 사용자만 열 수 있게
          f.querySelectorAll("[name=password], [name=password2]").forEach((x) => { x.required = false; x.closest("label").hidden = true; });
          $("#setupNote").textContent = "API 키는 Windows 암호화로 이 PC 의 이 사용자 계정에서만 열 수 있게 저장합니다. 시작 암호는 없습니다.";
          $("#setupBtn").textContent = "저장하고 시작";
        }
        if (st.env_keys && st.env_keys.length) {
          const n = $("#envNote"); n.hidden = false;
          n.textContent = `.env 에 있는 키(${st.env_keys.join(", ")})를 암호화해 옮기고 .env 에서는 지웁니다. 아래 칸은 비워 둬도 됩니다.`;
        }
        if (st.mode === "demo") f.querySelector("[name=client_id]").placeholder = "데모 모드는 비워 둬도 됩니다";
        f.addEventListener("submit", async (e) => {
          e.preventDefault();
          const fd = Object.fromEntries(new FormData(f).entries());
          const { password, password2, ...fields } = fd;
          $("#setupBtn").disabled = true; $("#setupMsg").textContent = "저장하는 중…";
          const r = await postJSON("/api/auth/setup", { password, password2, fields });
          $("#setupBtn").disabled = false;
          if (r.ok) { f.hidden = true; resolve(); }
          else { $("#setupMsg").textContent = r.msg; f.classList.remove("shake"); void f.offsetWidth; f.classList.add("shake"); }
        });
      } else {
        const f = $("#unlockForm"); f.hidden = false;
        if (st.migrate) $("#unlockNote").textContent = "마지막으로 한 번만 시작 암호를 넣으세요. 이후로는 암호 없이 바로 켜집니다";
        if (st.lock_s > 0) $("#unlockMsg").textContent = `암호를 여러 번 틀려 잠겼습니다. ${st.lock_s}초 후 다시 시도하세요`;
        setTimeout(() => $("#unlockPw").focus(), 50);
        // 암호 길이만큼 입력하면 엔터 없이 바로 확인
        $("#unlockPw").addEventListener("input", () => {
          if (st.pw_len && $("#unlockPw").value.length === st.pw_len && !$("#unlockBtn").disabled) f.requestSubmit();
        });
        f.addEventListener("submit", async (e) => {
          e.preventDefault();
          $("#unlockBtn").disabled = true; $("#unlockMsg").textContent = "";
          const r = await postJSON("/api/auth/unlock", { password: $("#unlockPw").value });
          $("#unlockBtn").disabled = false;
          if (r.ok) { f.hidden = true; resolve(); return; }
          $("#unlockPw").value = "";
          $("#unlockMsg").textContent = r.msg + (r.fails && !r.lock_s ? ` (${r.fails}회 실패, 5회면 잠깁니다)` : "");
          f.classList.remove("shake"); void f.offsetWidth; f.classList.add("shake");
        });
      }
    });
    $("#startingCard").hidden = false;
    for (let i = 0; i < 120; i++) {
      const m = await fetch(`/api/markets?t=${T}`).then((r) => (r.ok ? r.json() : []));
      if (m.length) break;
      await new Promise((r) => setTimeout(r, 500));
    }
    if (document.activeElement) document.activeElement.blur();   // 잠금 화면 입력칸에 포커스가 남아 단축키가 막히지 않게
    lock.classList.add("leaving");
    setTimeout(() => { lock.hidden = true; }, 500);
  }

  async function boot() {
    await unlockFlow();
    (async () => {                                   // 버전 표시: 엔진이 뜨기 전이면 몇 번 다시 시도
      for (let i = 0; i < 12 && !UPD; i++) { await checkUpdate(); if (!UPD) await new Promise((r) => setTimeout(r, 5000)); }
    })();
    setInterval(checkUpdate, 5 * 60 * 1000);
    initChart();
    S.markets = await fetch(`/api/markets?t=${T}`).then((r) => r.json());
    // 시장 목록 다시 받기: 처음 2분과 켜지는 탭이 있을 때는 3초마다, 그 뒤로는 30초마다
    const bootAt = Date.now();
    const refreshMarkets = async () => {
      const m = await fetch(`/api/markets?t=${T}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
      if (Array.isArray(m) && m.length) {
        const changed = m.length !== S.markets.length || m.some((x, i) => x.market !== S.markets[i].market || !!x.starting !== !!S.markets[i].starting);
        S.markets = m;
        if (changed) renderTabs();
      }
      const fast = Date.now() - bootAt < 120000 || (S.markets || []).some((x) => x.starting);
      setTimeout(refreshMarkets, fast ? 3000 : 30000);
    };
    setTimeout(refreshMarkets, 3000);
    // 12-09: 켤 때 장중(또는 장 시작 준비 중)인 시장을 먼저 보여준다 (국내장 시간엔 국내, 미국장 시간엔 미국).
    // 둘 다 장 밖이면 마지막에 보던 시장
    let saved = null;
    try { saved = localStorage.getItem("dtb.market"); } catch (e) { /* 저장소 없음 */ }
    const mains = S.markets.filter((m) => !m.market.endsWith("_N"));
    const SESSION = ["PREOPEN", "OPENING", "TRADING", "NO_NEW_ENTRY", "LIQUIDATION", "CLOSING_AUCTION"];
    const now = mains.find((m) => m.open) || mains.find((m) => SESSION.includes(m.phase));
    S.market = (now || S.markets.find((m) => m.market === saved) || mains[0] || S.markets[0]).market;
    S.noBumpUntil = performance.now() + 2000;
    await loadMarket();
    renderTabs();
    document.body.classList.remove("booting");
    document.body.classList.add("ready");
    movePill(true);
    pollCoin();
    setTimeout(() => document.body.classList.add("booted"), 1100);   // 첫 등장 애니메이션은 한 번만
    connect();
    window.addEventListener("resize", () => movePill(true));
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => movePill(true));
  }
  boot();
})();
