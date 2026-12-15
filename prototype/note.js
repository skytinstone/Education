// 줄노트 — 컴퓨터 화면의 QR 로 여는 필기 페이지. 로그인 대신 주소 # 뒤의 티켓으로 이 노트 하나만 쓴다.
// 필기는 획(점 목록)으로 이 기기에 저장하고, '풀이 확인'을 누를 때만 그림으로 만들어 보낸다.
(() => {
  const $ = (s) => document.querySelector(s);
  const esc = (s = "") => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const ticket = location.hash.slice(1);
  const ROW = 60, MARGIN = 64, MAX_ROWS = 30, START_ROWS = 14; // 종이 좌표: 줄 높이 60, 왼쪽 여백 64
  const KEY = "eureka.ln.", KEEP = 14 * 864e5;
  const cv = $("canvas"), ctx = cv.getContext("2d"), scroll = $("#scroll");
  let note = null, busy = false, erasing = false, penSeen = false;
  let stale = false; // 첨삭을 받은 뒤 고쳐 썼는가
  let doc = { w: 0, rows: START_ROWS, strokes: [] }; // strokes: [[x, y, 굵기], …] 의 목록 (바꿀 때 새 배열을 만든다)
  let past = [], future = [], scale = 1;

  function decorate() {
    lucide.createIcons();
    if (window.renderMathInElement) document.querySelectorAll("[data-math]").forEach((el) => renderMathInElement(el, {
      delimiters: [{ left: "$$", right: "$$", display: true }, { left: "$", right: "$", display: false }], throwOnError: false }));
  }
  let msgTimer;
  function say(text) {
    $("#msg").textContent = text;
    $("#msg").hidden = false;
    clearTimeout(msgTimer);
    msgTimer = setTimeout(() => { $("#msg").hidden = true; }, 4500);
  }
  async function api(path, body) {
    const res = await fetch(`/api/line-note${path}`, {
      method: body ? "POST" : "GET", headers: { "X-Note-Ticket": ticket, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body && JSON.stringify(body) });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw Object.assign(new Error(typeof data.detail === "string" ? data.detail : "잠시 후 다시 시도해 주세요"), { status: res.status });
    return data;
  }

  // ---------- 저장 ----------
  function save() {
    try { localStorage.setItem(KEY + note.id, JSON.stringify({ ...doc, stale, at: Date.now() })); } catch { /* 저장 공간이 없으면 이 화면에서만 */ }
  }
  function load() {
    try {
      Object.keys(localStorage).filter((k) => k.startsWith(KEY)).forEach((k) => {
        if (Date.now() - (JSON.parse(localStorage.getItem(k)).at ?? 0) > KEEP) localStorage.removeItem(k);
      });
      const got = JSON.parse(localStorage.getItem(KEY + note.id));
      if (got?.strokes?.length) { doc = { w: got.w, rows: got.rows, strokes: got.strokes }; stale = Boolean(got.stale); }
    } catch { /* 저장된 것이 없거나 깨졌으면 새 종이 */ }
  }

  // ---------- 그리기 ----------
  function paintPaper(c, rows, labels) {
    c.fillStyle = "#fff";
    c.fillRect(0, 0, doc.w, rows * ROW);
    c.lineWidth = 1;
    c.strokeStyle = "#cfd8ea";
    c.beginPath();
    for (let r = 1; r <= rows; r++) { c.moveTo(0, r * ROW - 0.5); c.lineTo(doc.w, r * ROW - 0.5); }
    c.stroke();
    c.strokeStyle = "#f3b6c2";
    c.beginPath();
    c.moveTo(MARGIN, 0);
    c.lineTo(MARGIN, rows * ROW);
    c.stroke();
    c.fillStyle = "#64748b";
    c.font = "600 20px system-ui, sans-serif";
    c.textAlign = "center";
    c.textBaseline = "middle";
    for (let r = 1; r <= rows; r++) c.fillText(labels ? `L${r}` : r, MARGIN / 2, (r - 0.5) * ROW);
  }
  function seg(c, s, i) { // i 번째 점까지의 한 토막 (점 사이 가운데를 잇는 곡선)
    const p = s[i], q = s[i - 1] ?? p, o = s[i - 2] ?? q;
    c.strokeStyle = "#0f172a";
    c.lineCap = c.lineJoin = "round";
    c.lineWidth = p[2];
    c.beginPath();
    c.moveTo((o[0] + q[0]) / 2, (o[1] + q[1]) / 2);
    c.quadraticCurveTo(q[0], q[1], (q[0] + p[0]) / 2, (q[1] + p[1]) / 2);
    if (i === s.length - 1) c.lineTo(p[0], p[1]);
    c.stroke();
  }
  const paintInk = (c, strokes) => strokes.forEach((s) => s.forEach((_, i) => seg(c, s, i)));
  function repaint(strokes = doc.strokes) {
    paintPaper(ctx, doc.rows);
    paintInk(ctx, strokes);
    $("#undo").disabled = !past.length;
    $("#redo").disabled = !future.length;
  }
  function layout() {
    const css = $("#paper").clientWidth;
    if (!css) return;
    // 줄 높이가 손으로 쓰기 좋게(44~50px) 종이 폭을 정한다. 한 번 쓰기 시작하면 폭은 그대로 두고 크기만 맞춘다
    if (!doc.strokes.length) doc.w = Math.round(Math.min(1400, Math.max(480, css * (ROW / (css < 600 ? 44 : 50)))));
    scale = css / doc.w;
    const dpr = Math.min(devicePixelRatio || 1, 2);
    cv.style.height = `${doc.rows * ROW * scale}px`;
    cv.width = Math.round(css * dpr);
    cv.height = Math.round(doc.rows * ROW * scale * dpr);
    ctx.setTransform(scale * dpr, 0, 0, scale * dpr, 0, 0);
    $("#more").hidden = doc.rows >= MAX_ROWS;
    repaint();
    drawMarks();
  }
  function drawMarks() {
    $("#marks").innerHTML = note.review && doc.strokes.length ? LineNote.marksHTML(note.review, doc.rows) : "";
    $("#marks").classList.toggle("stale", stale);
    lucide.createIcons();
  }
  function change(strokes) {
    past.push(doc.strokes);
    if (past.length > 60) past.shift();
    future = [];
    commit(strokes);
  }
  function commit(strokes) {
    doc.strokes = strokes;
    if (note.review && !stale) { stale = true; $("#marks").classList.add("stale"); } // 고쳐 쓰면 지난 첨삭은 흐리게
    save();
    repaint();
  }
  function addRows(n) {
    doc.rows = Math.min(MAX_ROWS, doc.rows + n);
    save();
    layout();
  }

  // ---------- 펜·손가락 ----------
  // 펜이 한 번이라도 닿으면 손가락(손바닥)은 쓰지 않고 종이를 민다. 펜이 없으면 한 손가락은 쓰기, 두 손가락은 밀기
  let cur = null, erased = null, pid = null, pan = null;
  const touches = new Map();
  const r1 = (v) => Math.round(v * 10) / 10;
  const at = (e) => { const r = cv.getBoundingClientRect(); return [r1((e.clientX - r.left) / scale), r1((e.clientY - r.top) / scale)]; };
  const width = (e) => (e.pointerType === "pen" && e.pressure ? r1(1.8 + e.pressure * 2.6) : 3.2);
  const near = (s, [x, y]) => s.some((p, i) => {
    const q = s[i - 1] ?? p, dx = p[0] - q[0], dy = p[1] - q[1], len = dx * dx + dy * dy;
    const t = len ? Math.max(0, Math.min(1, ((x - q[0]) * dx + (y - q[1]) * dy) / len)) : 0;
    return Math.hypot(x - q[0] - t * dx, y - q[1] - t * dy) < 13;
  });
  function wipe(p) {
    const left = erased.filter((s) => !near(s, p));
    if (left.length === erased.length) return;
    erased = left;
    repaint(left);
  }
  function cancel() {
    if (cur || erased) { cur = erased = null; repaint(); }
    pid = null;
  }

  cv.addEventListener("pointerdown", (e) => {
    if (busy || (e.pointerType === "mouse" && e.button)) return;
    e.preventDefault();
    cv.setPointerCapture(e.pointerId);
    if (e.pointerType === "pen" && !penSeen) { penSeen = true; cancel(); }
    if (e.pointerType === "touch") {
      touches.set(e.pointerId, e.clientY);
      if (pan !== null) return;
      if (penSeen || touches.size > 1 || at(e)[0] < MARGIN) {
        if (!penSeen) cancel();
        pan = e.pointerId;
        return;
      }
    }
    if (pid !== null) return;
    pid = e.pointerId;
    if (erasing || e.buttons === 32) { // 32: 펜 뒤쪽 지우개
      erased = doc.strokes;
      wipe(at(e));
    } else {
      cur = [[...at(e), width(e)]];
      seg(ctx, cur, 0);
    }
  });
  cv.addEventListener("pointermove", (e) => {
    if (pan !== null && touches.has(e.pointerId)) {
      if (e.pointerId === pan) scroll.scrollTop -= e.clientY - touches.get(e.pointerId);
      touches.set(e.pointerId, e.clientY);
      return;
    }
    if (e.pointerId !== pid) return;
    const all = e.getCoalescedEvents?.() ?? [];
    for (const ev of all.length ? all : [e]) {
      const p = at(ev);
      if (erased) { wipe(p); continue; }
      const last = cur[cur.length - 1];
      if (Math.hypot(p[0] - last[0], p[1] - last[1]) < 1) continue;
      cur.push([...p, width(ev)]);
      seg(ctx, cur, cur.length - 1);
    }
  });
  function end(e) {
    touches.delete(e.pointerId);
    if (!touches.size) pan = null;
    else if (pan === e.pointerId) pan = [...touches.keys()][0];
    if (e.pointerId !== pid) return;
    if (e.type === "pointercancel") return cancel();
    pid = null;
    if (erased) {
      const next = erased;
      erased = null;
      if (next.length !== doc.strokes.length) change(next);
      return;
    }
    const s = cur;
    cur = null;
    change([...doc.strokes, s]);
    if (Math.max(...s.map((p) => p[1])) > (doc.rows - 2) * ROW && doc.rows < MAX_ROWS) addRows(4); // 아래까지 쓰면 줄이 저절로 늘어난다
  }
  cv.addEventListener("pointerup", end);
  cv.addEventListener("pointercancel", end);

  function tool(on) {
    erasing = on;
    $("#pen").setAttribute("aria-pressed", !on);
    $("#eraser").setAttribute("aria-pressed", on);
  }
  $("#pen").onclick = () => tool(false);
  $("#eraser").onclick = () => tool(true);
  $("#undo").onclick = () => { if (busy || !past.length) return; future.push(doc.strokes); commit(past.pop()); };
  $("#redo").onclick = () => { if (busy || !future.length) return; past.push(doc.strokes); commit(future.pop()); };
  $("#clear").onclick = () => { if (!busy && doc.strokes.length) { change([]); say("모두 지웠어요. 되돌리기로 다시 살릴 수 있어요"); } };
  $("#more").onclick = () => addRows(4);

  // ---------- 보내기 · 첨삭 ----------
  function setBusy(on) {
    busy = on;
    $("#send").disabled = on;
    $("#send").innerHTML = on ? '<i data-lucide="loader-circle" class="spin"></i>한 단계씩 확인하는 중 (1분 안팎)' : '<i data-lucide="scan-search"></i>풀이 확인';
    lucide.createIcons();
  }
  function sheet(open) {
    $("#sheet").hidden = !open;
    $("#show").hidden = open || !note.review;
    document.body.classList.toggle("reviewed", open);
    layout();
  }
  function showReview() {
    $("#sheet > div").innerHTML = note.review ? LineNote.reviewHTML(note.review) : "";
    decorate();
    sheet(Boolean(note.review));
  }
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  async function poll() { // 보낸 뒤 연결이 끊겼거나 다시 열었을 때 — 서버가 끝낼 때까지 물어본다
    setBusy(true);
    while (note.status === "reviewing") {
      await wait(3000);
      try { note = await api(""); } catch (e) { if (e.status) { setBusy(false); return say(e.message); } }
    }
    setBusy(false);
    if (note.status === "failed") return say(note.error ?? "풀이를 확인하지 못했어요. 다시 보내 주세요");
    showReview();
  }
  async function send() {
    if (busy) return;
    if (!doc.strokes.length) return say("풀이를 먼저 써 주세요");
    const bottom = Math.max(...doc.strokes.map((s) => Math.max(...s.map((p) => p[1]))));
    const rows = Math.min(doc.rows, Math.max(4, Math.ceil(bottom / ROW) + 1)); // 빈 아래쪽은 잘라 글씨가 크게 보이게
    const out = Object.assign(document.createElement("canvas"), { width: doc.w, height: rows * ROW });
    const c = out.getContext("2d");
    paintPaper(c, rows, true);
    paintInk(c, doc.strokes);
    sheet(false);
    setBusy(true);
    try {
      note = await api("/review", { image: out.toDataURL("image/png"), rows });
    } catch (e) {
      if (e.status && e.status !== 409) { setBusy(false); return say(e.message); }
      // 응답 전에 연결이 끊겨도 서버는 첨삭을 계속한다 → 상태를 물어 이어 간다
      note = { ...note, status: "reviewing", review: null };
      stale = false;
      save();
      return poll();
    }
    stale = false;
    save();
    setBusy(false);
    showReview();
  }
  $("#send").onclick = send;
  $("#show").onclick = () => sheet(true);
  $("#hide").onclick = () => sheet(false);
  $("#marks").onclick = (e) => {
    const b = e.target.closest("[data-ln-go]");
    if (b) { sheet(true); LineNote.go($("#sheet"), b.dataset.lnGo); }
  };

  async function start() {
    try { note = await api(""); } catch (e) {
      $("#dead").hidden = false;
      $("#dead").textContent = e.status ? e.message : "연결하지 못했어요. 인터넷을 확인하고 새로 고침해 주세요";
      return;
    }
    $("#stem > div").innerHTML = `<p data-math>${esc(note.stem)}</p>${note.choices?.length ? `<ol>${note.choices.map((x) => `<li data-math>${esc(x)}</li>`).join("")}</ol>` : ""}`;
    ["#stem", "#tools", "#scroll", "footer"].forEach((s) => { $(s).hidden = false; });
    load();
    setBusy(false);
    decorate();
    layout();
    let last = scroll.clientWidth; // 화면을 돌리거나 폭이 바뀌면 종이를 다시 깐다
    new ResizeObserver(() => { if (pid === null && scroll.clientWidth !== last) { last = scroll.clientWidth; layout(); } }).observe(scroll);
    if (note.status === "reviewing") poll();
    else if (note.review) showReview();
  }
  window.addEventListener("hashchange", () => location.reload());
  start();
})();
