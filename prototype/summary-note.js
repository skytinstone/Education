// 기출 공식 요약 노트를 A4 용지에 2단으로 담는다 — 화면에 보이는 용지가 그대로 인쇄·PDF 가 된다.
// 내용을 잘리면 안 되는 작은 덩어리(제목·공식 하나·항목 하나)로 나눠 왼쪽 단 → 오른쪽 단 → 다음 장 순서로 채운다.
window.SummaryNote = (() => {
  const A4 = 794, FLOW = 600, MAX_ZOOM = 1.25; // 용지 너비(px) · 이보다 좁으면 한 단으로 흘려 보기 · 큰 화면에서 키우는 한도
  const node = (html) => { const t = document.createElement("template"); t.innerHTML = html.trim(); return t.content.firstElementChild; };

  // 큰 수식(분수·적분)이 눌려 보이지 않게
  const style = (m) => `\\displaystyle ${/\\begin\{/.test(m) ? "\\def\\arraystretch{1.7}" : ""}${m}`; // 행렬 안의 분수가 위아래로 붙지 않게
  const display = (s) => (s.includes("$$") ? s : s.includes("$") ? s.replace(/\$([^$]+)\$/g, (_, m) => `$${style(m)}$`) : /[가-힣]/.test(s) ? s : `$${style(s)}$`);

  // [{ el, keep }] — keep 은 다음 덩어리와 같은 단에 있어야 하는 것(제목)
  function blocks(c, esc) {
    const out = [];
    const add = (html, keep = false) => out.push({ el: node(html), keep });
    const box = (kind, icon, title, items) => {
      if (!items?.length) return;
      add(`<div class="sn-b sn-box ${kind} first"><h2><i data-lucide="${icon}"></i>${title}</h2></div>`, true);
      items.forEach((x, i) => add(`<div class="sn-b sn-box ${kind} ${i === items.length - 1 ? "last" : ""}"><p class="sn-li" data-math>${esc(x)}</p></div>`));
    };
    box("memo", "brain", "시험 전에 꼭 외울 것", c.must_memorize);
    // 기출 파일이 하나뿐이면 줄마다 되풀이되는 파일 이름은 뺀다
    const file = (x) => /^\s*\[([^\]]+)\]\s*/.exec(x)?.[0] ?? "";
    const links = c.sections.flatMap((s) => s.exam_links ?? []);
    const oneFile = links.length && new Set(links.map((x) => file(x).trim())).size === 1;
    c.sections.forEach((s, i) => {
      add(`<div class="sn-b sn-h"><h2><span>${i + 1}</span><b data-math>${esc(s.title)}</b>${s.pages?.length ? `<small>${s.pages.map(esc).join(" · ")}</small>` : ""}</h2></div>`, true);
      if (s.summary) add(`<div class="sn-b"><p class="sn-sum" data-math>${esc(s.summary)}</p></div>`);
      s.formulas?.forEach((f) => add(`
        <div class="sn-b"><div class="sn-f">
          <div class="sn-f-top"><b data-math>${esc(f.name)}</b>${f.page ? `<small>${esc(f.page)}</small>` : ""}</div>
          <div class="sn-f-eq" data-math>${esc(display(f.latex))}</div>
          ${f.meaning ? `<p data-math>${esc(f.meaning)}</p>` : ""}
          ${f.conditions ? `<p class="sn-cond"><b>조건</b><span data-math>${esc(f.conditions)}</span></p>` : ""}
        </div></div>`));
      s.key_points?.forEach((x) => add(`<div class="sn-b"><p class="sn-li" data-math>${esc(x)}</p></div>`));
      s.exam_links?.forEach((x) => add(`<div class="sn-b"><p class="sn-exam"><b>기출</b><span data-math>${esc(oneFile ? x.slice(file(x).length) : x)}</span></p></div>`));
    });
    box("pit", "triangle-alert", "실수하기 쉬운 점", c.pitfalls);
    return out;
  }

  function sheet(host, head, title, esc) {
    const el = node(`<article class="a4-sheet sn-sheet">${head || `<header class="sn-run"><span>${esc(title)}</span><span>기출 공식 요약 노트</span></header>`}
      <div class="sn-cols"><div class="sn-col"></div><div class="sn-col"></div></div><footer class="sn-no"></footer></article>`);
    host.append(el);
    return { el, cols: [...el.querySelectorAll(".sn-col")] };
  }
  const height = (col) => (col.lastElementChild ? col.lastElementChild.getBoundingClientRect().bottom - col.getBoundingClientRect().top : 0);
  const over = (col) => height(col) > col.clientHeight - 16; // 화면 확대·인쇄에서 줄바꿈이 조금 달라져도 넘치지 않게 여유를 둔다

  // 단보다 긴 수식은 단 너비에 맞게 줄인다 (종이에서는 옆으로 밀어 볼 수 없다)
  function shrink(col) {
    col.querySelectorAll(".katex").forEach((k) => {
      const cell = k.closest("[data-math]").getBoundingClientRect(), r = k.getBoundingClientRect();
      const wide = Math.max(r.width, ...[...k.querySelectorAll(".base")].map((b) => b.getBoundingClientRect().width));
      if (cell.width && wide > cell.width + 1) k.style.fontSize = `${Math.max(0.5, (parseFloat(getComputedStyle(k).fontSize) / parseFloat(getComputedStyle(k.parentElement).fontSize)) * (cell.width / wide) * 0.98)}em`;
    });
  }

  function fill(host, list, head, title, esc) {
    host.querySelectorAll(".sn-sheet").forEach((x) => x.remove());
    let cur = sheet(host, head, title, esc), k = 0;
    const next = () => { if (k === 0) k = 1; else { cur = sheet(host, "", title, esc); k = 0; } };
    for (let i = 0; i < list.length;) {
      let j = i;
      while (list[j].keep && j < list.length - 1) j++; // 제목 + 첫 내용은 한 묶음
      const group = list.slice(i, j + 1).map((b) => b.el), col = cur.cols[k];
      col.append(...group);
      if (over(col) && col.children.length > group.length) { group.forEach((x) => x.remove()); next(); continue; }
      i = j + 1;
    }
    // 마지막 장은 두 단의 길이를 비슷하게
    const [a, b] = cur.cols, keep = new Map(list.map((x) => [x.el, x.keep]));
    while (a.children.length > 1) {
      const move = [a.lastElementChild];
      while (move[0].previousElementSibling && keep.get(move[0].previousElementSibling)) move.unshift(move[0].previousElementSibling);
      if (move.length === a.children.length) break;
      b.prepend(...move);
      if (height(b) > height(a) && (over(b) || height(b) > height(a) + move.reduce((s, x) => s + x.offsetHeight, 0))) { a.append(...move); break; }
      if (height(b) >= height(a)) break;
    }
    const all = [...host.querySelectorAll(".sn-sheet")];
    all.forEach((s, i) => { s.querySelector(".sn-no").textContent = `${i + 1} / ${all.length}`; });
  }

  // draw: 아이콘·수식을 그리는 함수 (app.js 의 icons)
  async function mount(host, { content: c, book, made, esc, draw }) {
    const head = `<header class="sn-top">
      <div class="sn-kicker"><span>기출 공식 요약 노트</span><span>${esc(made)}</span></div>
      <h1>${esc(c.title)}</h1>${book ? `<p class="sn-book">교재 ${esc(book)}</p>` : ""}
      ${c.overview ? `<p class="sn-overview" data-math>${esc(c.overview)}</p>` : ""}</header>`;
    const list = blocks(c, esc);
    host.classList.add("measuring"); // 좁은 화면에서도 A4 너비로 잰다
    // 먼저 한 단에 모두 넣어 수식을 그리고, 글꼴까지 받은 뒤에 길이를 잰다
    const first = sheet(host, head, c.title, esc);
    first.cols[0].append(...list.map((b) => b.el));
    draw();
    void host.offsetHeight;
    await Promise.race([document.fonts?.ready, new Promise((r) => setTimeout(r, 4000))]);
    if (!host.isConnected) return;
    shrink(first.cols[0]);
    const drawn = first.el.querySelector(".sn-top").outerHTML;
    list.forEach((b) => b.el.remove());
    fill(host, list, drawn, c.title, esc);
    host.classList.remove("measuring");
    const fit = () => {
      const w = host.clientWidth;
      if (!w) return;
      host.classList.toggle("flow", w < FLOW);
      host.style.setProperty("--sn-zoom", Math.min(MAX_ZOOM, w / A4).toFixed(3));
    };
    fit();
    new ResizeObserver(fit).observe(host);
  }
  return { mount };
})();
