// 줄노트 첨삭 표시 — 컴퓨터 화면(app.js)과 노트를 쓰는 기기(note.html)가 같이 쓴다.
// review: services/line_notes.py 의 결과 { verdict, steps[{row_from,row_to,step,thinking,result,comment,guide,fix}], first_error, … }
window.LineNote = (() => {
  const esc = (s = "") => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const RESULT = { correct: ["check", "맞아요"], wrong: ["x", "틀렸어요"], carried: ["corner-down-right", "앞의 실수가 이어졌어요"] };
  const VERDICT = {
    correct: ["circle-check", "풀이가 모두 맞아요", "correct"], partial: ["circle-alert", "방향은 맞아요. 고칠 곳이 있어요", "carried"],
    wrong: ["circle-x", "접근 방법을 다시 생각해 봐요", "wrong"], unreadable: ["scan-eye", "글씨를 읽지 못했어요. 조금 더 크고 또렷하게 써 주세요", "carried"],
  };
  // 그림 위에 겹칠 띠 — rows 는 그 그림(종이)의 전체 줄 수
  const marksHTML = (r, rows) => r.steps.map((s, i) => `
    <div class="ln-mark ${s.result}" style="top:${((s.row_from - 1) / rows) * 100}%;height:${((s.row_to - s.row_from + 1) / rows) * 100}%;--n:${s.row_to - s.row_from + 1}">
      <button type="button" data-ln-go="${i}" aria-label="${i + 1}번 단계: ${RESULT[s.result][1]}">${i + 1}<i data-lucide="${RESULT[s.result][0]}"></i></button></div>`).join("");

  // 직접 입력한 글 — 줄마다 그 단계의 색과, 단계가 시작하는 줄에 번호표
  const linesHTML = (r, text) => `<div class="ln-lines">${text.split("\n").map((line, k) => {
    const i = r.steps.findIndex((s) => s.row_from <= k + 1 && k + 1 <= s.row_to), s = r.steps[i];
    return `<div class="ln-line ${s && line.trim() ? s.result : ""}"><div>${s && s.row_from === k + 1
      ? `<button type="button" data-ln-go="${i}" aria-label="${i + 1}번 단계: ${RESULT[s.result][1]}">${i + 1}<i data-lucide="${RESULT[s.result][0]}"></i></button>` : ""}</div><p data-math>${esc(line)}</p></div>`;
  }).join("")}</div>`;

  function stepHTML(s, i, r) {
    const first = r.first_error === i + 1;
    return `
    <li class="${s.result} ${first ? "first" : ""}" data-ln-step="${i}" tabindex="-1">
      <div class="ln-no">${i + 1}</div>
      <div class="ln-body">
        <p class="ln-tag"><i data-lucide="${RESULT[s.result][0]}"></i>${first ? "여기서부터 틀렸어요" : RESULT[s.result][1]}</p>
        <div class="ln-step" data-math>${esc(s.step)}</div>
        <p class="ln-think" data-math><b>하려던 것</b> ${esc(s.thinking)}</p>
        ${s.comment ? `<p data-math>${esc(s.comment)}</p>` : ""}
        ${s.guide ? `<p class="ln-guide" data-math><b>먼저 생각해 보기</b> ${esc(s.guide)}</p>` : ""}
        ${s.fix ? `<details class="ln-fix"><summary>${s.result === "carried" ? "바른 값으로 다시 계산" : "바른 계산 보기"}</summary><div data-math>${esc(s.fix)}</div>
          ${first && r.checked === true ? '<small><i data-lucide="badge-check"></i>계산 도구로 검산했어요</small>' : ""}
          ${first && r.checked === false ? '<small class="warn"><i data-lucide="triangle-alert"></i>검산 결과와 달라요. 직접 한 번 더 계산해 보세요</small>' : ""}</details>` : ""}
      </div></li>`;
  }
  function reviewHTML(r) {
    const [icon, title, tone] = VERDICT[r.verdict] ?? VERDICT.partial;
    return `
      <div class="ln-review">
        <div class="ln-verdict ${tone}"><i data-lucide="${icon}"></i><b>${title}</b></div>
        <p class="ln-summary" data-math>${esc(r.summary)}</p>
        ${r.steps.length ? `<ol class="ln-steps">${r.steps.map((s, i) => stepHTML(s, i, r)).join("")}</ol>` : ""}
        ${r.solution_path.length ? `<details class="ln-path"><summary>${r.first_error ? `${r.first_error}번부터 답까지 바른 풀이` : "이어서 답까지 풀기"}</summary>
          <ol>${r.solution_path.map((p) => `<li data-math>${esc(p)}</li>`).join("")}</ol></details>` : ""}
        ${!r.revealed && r.verdict !== "correct" && r.verdict !== "unreadable" ? '<p class="ln-note">아직 답을 내지 않은 문제라 최종 답은 숨겼어요. 답을 낸 뒤 다시 확인하면 끝까지 풀어 드려요.</p>' : ""}
      </div>`;
  }
  // 띠의 번호를 누르면 그 단계 설명으로
  function go(root, i) {
    const li = root.querySelector(`[data-ln-step="${i}"]`);
    if (!li) return;
    li.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "center" });
    li.focus({ preventScroll: true });
  }
  return { marksHTML, linesHTML, reviewHTML, go };
})();
