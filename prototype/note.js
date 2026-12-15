// 줄노트 — 컴퓨터 화면의 QR 로 여는 필기 페이지. 로그인 대신 주소 # 뒤의 티켓으로 이 노트 하나만 쓴다.
// 손글씨(획을 이 기기에 저장하고, 보낼 때만 그림으로)와 직접 입력(글) 두 탭이 있고, 보고 있는 탭의 풀이를 낸다.
(() => {
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => [...document.querySelectorAll(s)];
  const esc = (s = "") => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const ticket = location.hash.slice(1);
  const ROW = 60, MARGIN = 64, MAX_ROWS = 60, START_ROWS = 24, MAX_W = 2000; // 종이 좌표: 줄 높이 60, 왼쪽 여백 64
  const MAX_PX = 12e6; // 화면 캔버스 크기 상한 (아이패드·아이폰 사파리가 큰 캔버스를 그리지 못한다)
  const KEY = "eureka.ln.", PEN = "eureka.lnPen", KEEP = 14 * 864e5;
  const cv = $("canvas"), ctx = cv.getContext("2d"), scroll = $("#scroll"), paper = $("#paper"), text = $("#text");
  let note = null, busy = false, tool = "pen", shape = "line", tab = "draw";
  let penSeen = false; // 펜을 쓰는 기기인가 — 그러면 손가락은 늘 화면을 민다
  try { penSeen = localStorage.getItem(PEN) === "1"; } catch { /* 저장 불가 */ }
  let stale = false; // 첨삭을 받은 뒤 고쳐 썼는가
  let doc = { w: 0, rows: START_ROWS, strokes: [] }; // strokes: [[x, y, 굵기], …] 의 목록 (바꿀 때 새 배열을 만든다)
  let past = [], future = [], scale = 1, zoom = 1;

  function decorate() {
    lucide.createIcons();
    if (window.renderMathInElement) $$("[data-math]").forEach((el) => renderMathInElement(el, {
      delimiters: [{ left: "$$", right: "$$", display: true }, { left: "$", right: "$", display: false }], throwOnError: false }));
  }
  let msgTimer;
  function say(t) {
    $("#msg").textContent = t;
    $("#msg").hidden = false;
    clearTimeout(msgTimer);
    msgTimer = setTimeout(() => { $("#msg").hidden = true; }, 4500);
  }
  async function api(path, body) {
    const res = await fetch(`/api/line-note${path}`, {
      method: body ? "POST" : "GET", headers: { "X-Note-Ticket": ticket, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body && JSON.stringify(body) });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw Object.assign(new Error(typeof data.detail === "string" ? data.detail : (data.detail?.[0]?.msg ?? "").replace(/^Value error, /, "") || "잠시 후 다시 시도해 주세요"), { status: res.status });
    return data;
  }

  // ---------- 저장 ----------
  function save() {
    try { localStorage.setItem(KEY + note.id, JSON.stringify({ ...doc, text: text.value, tab, stale, at: Date.now() })); } catch { /* 저장 공간이 없으면 이 화면에서만 */ }
  }
  function load() {
    text.value = note.text ?? "";
    if (note.text) tab = "type";
    try {
      Object.keys(localStorage).filter((k) => k.startsWith(KEY)).forEach((k) => {
        if (Date.now() - (JSON.parse(localStorage.getItem(k)).at ?? 0) > KEEP) localStorage.removeItem(k);
      });
      const got = JSON.parse(localStorage.getItem(KEY + note.id));
      if (!got) return;
      if (got.strokes?.length) doc = { w: got.w, rows: Math.max(START_ROWS, got.rows), strokes: got.strokes };
      if (typeof got.text === "string") text.value = got.text;
      tab = got.tab ?? tab;
      stale = Boolean(got.stale);
    } catch { /* 저장된 것이 없거나 깨졌으면 새 종이 */ }
  }

  // ---------- 그리기 ----------
  function paintPaper(c, rows, labels) {
    c.fillStyle = "#fff";
    c.fillRect(0, 0, doc.w, rows * ROW);
    c.lineWidth = 1.5;
    c.strokeStyle = "#c3cee4";
    c.beginPath();
    for (let r = 1; r <= rows; r++) { c.moveTo(0, r * ROW - 0.75); c.lineTo(doc.w, r * ROW - 0.75); }
    c.stroke();
    c.strokeStyle = "#f3b6c2";
    c.beginPath();
    c.moveTo(MARGIN, 0);
    c.lineTo(MARGIN, rows * ROW);
    c.stroke();
    c.fillStyle = "#64748b";
    c.font = "600 22px system-ui, sans-serif";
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
  function buttons() {
    $("#undo").disabled = !past.length;
    $("#redo").disabled = !future.length;
  }
  function repaint(strokes = doc.strokes) {
    paintPaper(ctx, doc.rows);
    paintInk(ctx, strokes);
    buttons();
  }
  // 종이를 화면 폭 × 확대 배율에 맞춘다 (캔버스는 늘어난 채로 두었다가 손을 떼면 layout 이 또렷하게 다시 그린다)
  function fit() {
    const css = scroll.clientWidth * zoom;
    scale = css / doc.w;
    paper.style.width = `${css}px`;
    paper.style.height = `${doc.rows * ROW * scale}px`;
  }
  function layout() {
    const css = scroll.clientWidth;
    if (!css) return;
    // 한 줄이 휴대폰 34px, 태블릿 38px 로 보이게 종이 폭을 정한다. 더 넓은 화면으로 가면 오른쪽으로 넓어지고, 쓴 글씨는 줄이지 않는다
    const want = Math.round(Math.min(MAX_W, Math.max(560, css * (ROW / (css < 600 ? 34 : 38)))));
    doc.w = doc.strokes.length ? Math.max(doc.w, want) : want;
    const seen = Math.ceil(scroll.clientHeight / (ROW * css / doc.w)); // 큰 화면에서도 처음부터 종이가 화면보다 길게
    doc.rows = Math.min(MAX_ROWS, Math.max(doc.rows, seen + 6));
    fit();
    const w = css * zoom, h = doc.rows * ROW * scale;
    const dpr = Math.min(devicePixelRatio || 1, 2, Math.sqrt(MAX_PX / (w * h)));
    cv.width = Math.round(w * dpr);
    cv.height = Math.round(h * dpr);
    ctx.setTransform(scale * dpr, 0, 0, scale * dpr, 0, 0);
    repaint();
    drawMarks();
  }
  const typedReview = () => note.review && note.text != null; // 첨삭이 글에 대한 것인가, 손글씨에 대한 것인가
  function drawMarks() {
    $("#marks").innerHTML = note.review && !typedReview() && doc.strokes.length ? LineNote.marksHTML(note.review, doc.rows) : "";
    $("#marks").classList.toggle("stale", stale);
    lucide.createIcons();
  }
  function touched() {
    if (note.review && !stale && typedReview() === (tab === "type")) { stale = true; $("#marks").classList.add("stale"); } // 고쳐 쓰면 지난 첨삭은 흐리게
    save();
  }
  function change(strokes, painted = false) {
    past.push(doc.strokes);
    if (past.length > 60) past.shift();
    future = [];
    commit(strokes, painted);
  }
  function commit(strokes, painted = false) { // painted: 이미 화면에 그려진 획을 더한 것뿐이면 다시 그리지 않는다
    doc.strokes = strokes;
    touched();
    if (painted) buttons(); else repaint();
  }
  function addRows(n) {
    if (doc.rows >= MAX_ROWS) return false;
    doc.rows = Math.min(MAX_ROWS, doc.rows + n);
    save();
    layout();
    return true;
  }

  // ---------- 도형: 끌어서 크기를 정한다. 획으로 저장해 지우기·되돌리기·보내기가 글씨와 똑같다 ----------
  const W = 3;
  const path = (pts) => pts.flatMap((p, i) => (i ? [[...p, W], [...p, W]] : [[...p, W]])); // 꼭짓점을 겹쳐 찍어 모서리를 살린다
  function arrow(a, b) {
    const t = Math.atan2(b[1] - a[1], b[0] - a[0]), L = Math.min(20, Math.hypot(b[0] - a[0], b[1] - a[1]) / 2);
    const tip = (d) => [r1(b[0] - L * Math.cos(t + d)), r1(b[1] - L * Math.sin(t + d))];
    return path([a, b, tip(0.45), b, tip(-0.45)]);
  }
  const SHAPES = {
    line: (a, b) => [path([a, b])],
    arrow: (a, b) => [arrow(a, b)],
    rect: (a, b) => [path([a, [b[0], a[1]], b, [a[0], b[1]], a])],
    triangle: (a, b) => [path([[(a[0] + b[0]) / 2, a[1]], b, [a[0], b[1]], [(a[0] + b[0]) / 2, a[1]]])],
    ellipse: (a, b) => [Array.from({ length: 49 }, (_, i) => [r1((a[0] + b[0]) / 2 + (b[0] - a[0]) / 2 * Math.cos(i * Math.PI / 24)), r1((a[1] + b[1]) / 2 + (b[1] - a[1]) / 2 * Math.sin(i * Math.PI / 24)), W])],
    axes: (a, b) => {
      const [x0, x1] = [a[0], b[0]].sort((p, q) => p - q), [y0, y1] = [a[1], b[1]].sort((p, q) => p - q), cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
      return [arrow([x0, cy], [x1, cy]), arrow([cx, y1], [cx, y0])];
    },
  };

  // ---------- 펜·손가락 ----------
  // 펜이 있는 기기: 펜은 쓰고 손가락은 민다. 펜이 없으면 한 손가락은 쓰고(손 도구면 밀고) 두 손가락은 밀기·확대
  let cur = null, erased = null, figure = null, pid = null;
  let pan = null, fling = 0; // pan: { pts: Map, x, y, d, vy, vx, t, pull, zoomed }
  function r1(v) { return Math.round(v * 10) / 10; }
  const at = (e) => { const r = cv.getBoundingClientRect(); return [r1((e.clientX - r.left) / scale), r1((e.clientY - r.top) / scale)]; };
  const width = (e) => (e.pointerType === "pen" && e.pressure ? r1(1.8 + e.pressure * 2.6) : 3.2);
  const near = (s, [x, y]) => s.some((p, i) => {
    const q = s[i - 1] ?? p, dx = p[0] - q[0], dy = p[1] - q[1], len = dx * dx + dy * dy;
    const t = len ? Math.max(0, Math.min(1, ((x - q[0]) * dx + (y - q[1]) * dy) / len)) : 0;
    return Math.hypot(x - q[0] - t * dx, y - q[1] - t * dy) < 14;
  });
  function wipe(p) {
    const left = erased.filter((s) => !near(s, p));
    if (left.length === erased.length) return;
    erased = left;
    repaint(left);
  }
  function cancel() {
    if (cur || erased || figure) { cur = erased = figure = null; repaint(); }
    pid = null;
  }

  // 밀기: 손가락들의 가운데가 움직인 만큼 밀고, 두 손가락 사이가 벌어진 만큼 확대한다
  function panBase() {
    const p = [...pan.pts.values()];
    pan.x = p.reduce((s, q) => s + q[0], 0) / p.length;
    pan.y = p.reduce((s, q) => s + q[1], 0) / p.length;
    pan.d = p.length > 1 ? Math.hypot(p[0][0] - p[1][0], p[0][1] - p[1][1]) : 0;
  }
  function panStart(e) {
    cancelAnimationFrame(fling);
    pan ??= { pts: new Map(), vx: 0, vy: 0, t: e.timeStamp, pull: 0, zoomed: false, live: false, ox: e.clientX, oy: e.clientY };
    pan.pts.set(e.pointerId, [e.clientX, e.clientY]);
    panBase();
  }
  function panMove(e) {
    const { x, y, d } = pan;
    pan.pts.set(e.pointerId, [e.clientX, e.clientY]);
    panBase();
    if (!pan.live) { // 살짝 떨린 것으로는 움직이지 않는다
      if (!d && Math.hypot(pan.x - pan.ox, pan.y - pan.oy) < 6) return;
      pan.live = true;
      pan.t = e.timeStamp;
      return;
    }
    if (d && pan.d) {
      const next = Math.min(3, Math.max(1, zoom * pan.d / d));
      if (next !== zoom) { // 손가락 가운데에 있던 글씨가 그 자리에 남게
        const r = scroll.getBoundingClientRect(), k = next / zoom, px = pan.x - r.left, py = pan.y - r.top;
        const left = (scroll.scrollLeft + px) * k - px, top = (scroll.scrollTop + py) * k - py;
        zoom = next;
        pan.zoomed = true;
        fit();
        scroll.scrollLeft = left;
        scroll.scrollTop = top;
      }
    }
    const dx = pan.x - x, dy = pan.y - y, dt = Math.max(1, e.timeStamp - pan.t);
    pan.vx = 0.6 * pan.vx + 0.4 * dx / dt;
    pan.vy = 0.6 * pan.vy + 0.4 * dy / dt;
    pan.t = e.timeStamp;
    const atEnd = scroll.scrollTop + scroll.clientHeight >= scroll.scrollHeight - 1;
    scroll.scrollLeft -= dx;
    scroll.scrollTop -= dy;
    pan.pull = atEnd ? Math.max(0, pan.pull - dy) : 0;
    if (pan.pull > 36) { pan.pull = 0; grow(); } // 맨 아래에서 더 밀어 올리면 종이가 늘어난다
  }
  let full = false;
  function grow() {
    if (addRows(6)) return;
    if (!full) say(`노트는 ${MAX_ROWS}줄까지 쓸 수 있어요`);
    full = true;
  }
  function panEnd(e) {
    pan.pts.delete(e.pointerId);
    if (pan.pts.size) return panBase();
    const { vx, vy, t, zoomed, live } = pan;
    pan = null;
    if (zoomed) return layout();
    if (!live || e.timeStamp - t > 60 || Math.hypot(vx, vy) < 0.15 || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    let sx = vx, sy = vy, last = performance.now(); // 놓은 뒤 미끄러지다 멈춘다
    const step = (now) => {
      const dt = Math.min(40, now - last);
      last = now;
      scroll.scrollLeft -= sx * dt;
      scroll.scrollTop -= sy * dt;
      const f = 0.996 ** dt;
      sx *= f;
      sy *= f;
      if (Math.hypot(sx, sy) > 0.03) fling = requestAnimationFrame(step);
    };
    fling = requestAnimationFrame(step);
  }

  cv.addEventListener("pointerdown", (e) => {
    if (e.pointerType === "mouse" && e.button) return;
    e.preventDefault();
    $("#shapes").hidden = true;
    cv.setPointerCapture(e.pointerId);
    const touch = e.pointerType === "touch";
    if (e.pointerType === "pen" && !penSeen) {
      penSeen = true;
      cancel();
      try { localStorage.setItem(PEN, "1"); } catch { /* 저장 불가 */ }
      say("펜으로 쓰고, 손가락으로 밀어 넘겨요. 두 손가락을 벌리면 커져요");
    }
    // 이미 한 손가락으로 쓰던 중에 다른 손가락이 닿으면 밀기로 바꾼다
    if (touch && !penSeen && pid !== null && first) { cancel(); panStart(first); return panStart(e); }
    if (touch && penSeen && (pid !== null || e.timeStamp - lastPen < 400)) return; // 쓰는 중에 닿은 손바닥
    if (e.pointerType === "pen" && !busy && tool !== "hand") pan = null; // 손바닥이 먼저 닿아 있어도 펜은 쓴다
    if (pid !== null) return;
    if (pan || busy || tool === "hand" || (touch && penSeen)) return panStart(e);
    cancelAnimationFrame(fling);
    pid = e.pointerId;
    first = touch ? { pointerId: e.pointerId, clientX: e.clientX, clientY: e.clientY, timeStamp: e.timeStamp } : null;
    if (tool === "eraser" || e.buttons === 32) { // 32: 펜 뒤쪽 지우개
      erased = doc.strokes;
      wipe(at(e));
    } else if (tool === "shape") {
      const snap = Object.assign(document.createElement("canvas"), { width: cv.width, height: cv.height });
      snap.getContext("2d").drawImage(cv, 0, 0);
      figure = { from: at(e), list: null, snap };
    } else {
      cur = [[...at(e), width(e)]];
      seg(ctx, cur, 0);
    }
  });
  let lastPen = -1e4; // 펜을 마지막으로 뗀 때
  let first = null; // 쓰고 있는 손가락의 마지막 자리
  cv.addEventListener("pointermove", (e) => {
    if (pan?.pts.has(e.pointerId)) return panMove(e);
    if (e.pointerId !== pid) return;
    if (first) Object.assign(first, { clientX: e.clientX, clientY: e.clientY, timeStamp: e.timeStamp });
    if (figure) {
      const p = at(e);
      figure.list = Math.hypot(p[0] - figure.from[0], p[1] - figure.from[1]) < 12 ? null : SHAPES[shape](figure.from, p);
      ctx.save();
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.drawImage(figure.snap, 0, 0);
      ctx.restore();
      if (figure.list) paintInk(ctx, figure.list);
      return;
    }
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
    if (pan?.pts.has(e.pointerId)) return panEnd(e);
    if (e.pointerId !== pid) return;
    if (e.pointerType === "pen") lastPen = e.timeStamp;
    if (e.type === "pointercancel") return cancel();
    pid = first = null;
    if (erased) {
      const next = erased;
      erased = null;
      if (next.length !== doc.strokes.length) change(next);
      return;
    }
    const added = figure ? figure.list : [cur];
    cur = figure = null;
    if (!added) return;
    change([...doc.strokes, ...added], true);
    const low = Math.max(...added.flatMap((s) => s.map((p) => p[1])));
    if (low > (doc.rows - 3) * ROW) addRows(6); // 아래까지 쓰면 줄이 저절로 늘어난다
  }
  cv.addEventListener("pointerup", end);
  cv.addEventListener("pointercancel", end);
  let wheel = 0;
  scroll.addEventListener("wheel", (e) => { // 마우스·트랙패드도 맨 아래에서 더 내리면 늘어난다
    wheel = e.deltaY > 0 && scroll.scrollTop + scroll.clientHeight >= scroll.scrollHeight - 1 ? wheel + e.deltaY : 0;
    if (wheel > 200) { wheel = 0; grow(); }
  }, { passive: true });

  function pick(t) {
    tool = t;
    $$("[data-tool]").forEach((b) => b.setAttribute("aria-pressed", b.dataset.tool === t));
    paper.classList.toggle("hand", t === "hand");
  }
  function shapeMenu(open) {
    $("#shapes").hidden = !open;
    $('[data-tool="shape"]').setAttribute("aria-expanded", open);
  }
  $("#tools").onclick = (e) => {
    const s = e.target.closest("[data-shape]"), t = e.target.closest("[data-tool]");
    if (s) {
      shape = s.dataset.shape;
      $$("[data-shape]").forEach((b) => b.setAttribute("aria-pressed", b === s));
      shapeMenu(false);
      $('[data-tool="shape"]').focus();
    } else if (t) {
      const reopen = t.dataset.tool === "shape" && $("#shapes").hidden;
      pick(t.dataset.tool);
      shapeMenu(reopen);
    }
  };
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") shapeMenu(false); });
  $("#undo").onclick = () => { if (busy || !past.length) return; future.push(doc.strokes); commit(past.pop()); };
  $("#redo").onclick = () => { if (busy || !future.length) return; past.push(doc.strokes); commit(future.pop()); };
  $("#clear").onclick = () => { if (!busy && doc.strokes.length) { change([]); say("모두 지웠어요. 되돌리기로 다시 살릴 수 있어요"); } };

  // ---------- 직접 입력 ----------
  const KEYS = ["²", "³", "√", "/", "×", "±", "=", "≠", "≤", "≥", "→", "∴", "π", "θ", "∞", "∫", "Σ", "Δ", "′", "(", ")", "^", "_"];
  $("#keys").innerHTML = KEYS.map((k) => `<button type="button" data-key="${k}">${k}</button>`).join("");
  $("#keys").onpointerdown = (e) => { if (e.pointerType === "mouse") e.preventDefault(); }; // 글 쓰던 자리를 잃지 않게
  $("#keys").onclick = (e) => {
    const k = e.target.closest("[data-key]")?.dataset.key;
    if (!k || busy) return;
    text.focus();
    text.setRangeText(k, text.selectionStart, text.selectionEnd, "end");
    typed();
  };
  // 줄 번호와 첨삭 색 — 긴 줄은 접히므로 같은 모양의 숨은 글로 줄마다 높이를 잰다
  function drawLines() {
    if (tab !== "type") return;
    const lines = text.value.split("\n"), m = $("#measure");
    m.innerHTML = lines.map((l) => `<div>${esc(l) || "&#8203;"}</div>`).join("");
    const hs = [...m.children].map((d) => d.offsetHeight);
    const used = hs.reduce((a, b) => a + b, 0), room = $("#lines").clientHeight;
    const steps = typedReview() && !stale ? note.review.steps : [];
    const tone = (n) => { const s = steps.find((x) => x.row_from <= n && n <= x.row_to); return s && lines[n - 1]?.trim() ? `m-${s.result}` : ""; };
    let top = 0, html = "";
    for (let i = 0; i < lines.length || top < room; i++) {
      const h = hs[i] ?? 36;
      html += `<div class="${tone(i + 1)}" style="top:${top}px;height:${h}px"><span>${i + 1}</span></div>`;
      top += h;
    }
    $("#nums").innerHTML = html;
    text.style.height = `${Math.max(used, room)}px`;
  }
  function typed() { touched(); drawLines(); }
  text.oninput = typed;

  function setTab(t) {
    tab = t;
    $$("[data-tab]").forEach((b) => b.setAttribute("aria-selected", b.dataset.tab === t));
    $("#scroll").hidden = $("#tools").hidden = t !== "draw";
    $("#typed").hidden = t !== "type";
    shapeMenu(false);
    if (t === "draw") layout(); else drawLines();
  }
  $$("[data-tab]").forEach((b) => { b.onclick = () => { setTab(b.dataset.tab); save(); }; });
  $("#q").onclick = () => {
    const open = $("#stem").hidden;
    $("#stem").hidden = !open;
    $("#q").setAttribute("aria-expanded", open);
    drawLines();
  };

  // ---------- 보내기 · 첨삭 ----------
  function setBusy(on) {
    busy = on;
    $("#send").disabled = on;
    text.readOnly = on;
    $("#send").innerHTML = on ? '<i data-lucide="loader-circle" class="spin"></i>확인 중' : '<i data-lucide="scan-search"></i>풀이 확인';
    lucide.createIcons();
  }
  function sheet(open) {
    $("#sheet").hidden = !open;
    $("#show").hidden = open || !note.review;
    document.body.classList.toggle("reviewed", open);
    if (tab === "draw") layout(); else drawLines();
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
  function picture() {
    const bottom = Math.max(...doc.strokes.map((s) => Math.max(...s.map((p) => p[1]))));
    const right = Math.max(...doc.strokes.map((s) => Math.max(...s.map((p) => p[0]))));
    const rows = Math.min(doc.rows, Math.max(4, Math.ceil(bottom / ROW) + 1)); // 빈 아래쪽과 오른쪽은 잘라 글씨가 크게 보이게
    const w = Math.min(doc.w, Math.max(900, Math.ceil(right) + 40));
    const out = Object.assign(document.createElement("canvas"), { width: w, height: rows * ROW });
    const c = out.getContext("2d");
    paintPaper(c, rows, true);
    paintInk(c, doc.strokes);
    return { image: out.toDataURL("image/png"), rows };
  }
  async function send() {
    if (busy) return;
    if (tab === "draw" ? !doc.strokes.length : !text.value.trim()) return say("풀이를 먼저 써 주세요");
    const body = tab === "draw" ? picture() : { text: text.value };
    text.blur();
    sheet(false);
    setBusy(true);
    say("한 단계씩 확인하고 있어요. 1분 안팎 걸려요");
    try {
      note = await api("/review", body);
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
    $("#msg").hidden = true;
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
    $("#stem").innerHTML = `<p data-math>${esc(note.stem)}</p>${note.choices?.length ? `<ol>${note.choices.map((x) => `<li data-math>${esc(x)}</li>`).join("")}</ol>` : ""}`;
    $("#top").hidden = $("#stem").hidden = false;
    load();
    pick("pen");
    setBusy(false);
    decorate();
    setTab(tab);
    let last = innerWidth; // 화면을 돌리거나 폭이 바뀌면 종이를 다시 깐다
    window.addEventListener("resize", () => {
      if (tab === "type") return drawLines();
      if (pid === null && !pan && innerWidth !== last) { last = innerWidth; layout(); }
    });
    if (note.status === "reviewing") poll();
    else if (note.review) showReview();
  }
  window.addEventListener("hashchange", () => location.reload());
  start();
})();
