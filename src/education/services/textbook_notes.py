"""기출 공식 요약 노트 — 프로젝트에 올린 기출이 묻는 공식·개념을, 올린 교재 내용으로 정리한다 (쪽 번호 근거).

1. 기출 문항을 개념별로 모아 자주 나온 순서로 고른다 (기출이 없으면 학습 범위의 개념)
2. 개념마다 교재에서 가까운 쪽을 찾아 발췌한다 (services/textbooks.search — 내 교재 안에서만)
3. 생성 에이전트가 노트를 만들고, 검증 에이전트가 공식·조건·쪽 번호를 발췌와 대조한다. 지적이 있으면 한 번 고쳐 만든다
"""

from __future__ import annotations

import uuid
from collections import Counter

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from education.config import get_settings
from education.db import models as m
from education.harness import prompts
from education.services import materials, textbooks, tutor
from education.services.llm import LLM, LLMError

INSTRUCTIONS = prompts.text("textbook.summary_instructions")
VERIFIER_INSTRUCTIONS = prompts.text("textbook.summary_verifier_instructions")
MAX_TOPICS = 8
PAGES_PER_TOPIC = 3


class Formula(BaseModel):
    name: str = Field(description="공식 이름 (예: 운동량 보존)")
    latex: str = Field(description="공식 그 자체 — $ 로 감싼 LaTeX")
    meaning: str = Field(description="기호의 뜻 한 줄")
    conditions: str = Field(description="쓸 수 있는 조건 (예: 외력의 합이 0일 때)")
    page: str | None = Field(description="근거가 된 교재 쪽 (예: 'p.123'), 발췌에 없으면 null")


class Section(BaseModel):
    title: str = Field(description="개념·단원 이름")
    summary: str = Field(description="핵심 2~4문장")
    formulas: list[Formula] = Field(description="이 개념의 공식 1~5개 (공식이 없는 개념이면 빈 목록)")
    key_points: list[str] = Field(description="기억할 점 2~5개")
    exam_links: list[str] = Field(description="이 개념을 쓰는 기출 문항 — '[파일 이름] 3번 — 어떻게 쓰이는지'")
    pages: list[str] = Field(description="더 읽을 교재 쪽 (예: ['p.120', 'p.121'])")


class SummaryNote(BaseModel):
    title: str = Field(description="노트 제목")
    overview: str = Field(description="이 시험 범위·기출 경향을 두세 문장으로")
    sections: list[Section]
    must_memorize: list[str] = Field(description="시험 전 반드시 외울 공식·값 (한 줄씩)")
    pitfalls: list[str] = Field(description="기출에서 실수하기 쉬운 점")


class SummaryVerdict(BaseModel):
    accurate: bool = Field(description="공식·정의·조건·쪽 번호에 틀린 것이 없으면 true")
    issues: list[str] = Field(description="발견한 오류 (틀린 공식, 빠진 조건, 발췌에 없는 쪽 번호 등)")


class SummaryError(Exception):
    """만들 수 없음 — 화면에 그대로 보여 줄 이유."""


def topics(db: Session, user: m.User, project: m.Project) -> tuple[list[tuple[str, str, str]], str]:
    """요약할 주제 [(개념 id, 이름, 검색어)]와 프롬프트에 넣을 기출 목록 글."""
    past = tutor.project_past_problems(db, user, project)
    names = {c.id: c.name for c in db.scalars(select(m.Concept))}
    files = {x.id: x.filename for x in db.scalars(select(m.Material).where(m.Material.project_id == project.id))}
    links = dict(db.execute(select(m.ProblemConcept.problem_id, m.ProblemConcept.concept_id)
                            .where(m.ProblemConcept.problem_id.in_([p.id for p in past]))).all()) if past else {}
    count = Counter(links.get(p.id) for p in past if links.get(p.id))
    sample: dict[str, str] = {}
    for p in past:
        cid = links.get(p.id)
        if cid and cid not in sample:
            sample[cid] = p.stem[:200]
    chosen = [(cid, names.get(cid, cid), f"{names.get(cid, '')} {sample.get(cid, '')}".strip())
              for cid, _ in count.most_common(MAX_TOPICS)]
    if not chosen:  # 기출이 없으면 학습 범위의 개념
        chosen = [(c.id, c.name, c.name) for c in materials.scope_concepts(db, project)[:MAX_TOPICS]]
    lines = []
    for p in past[:60]:
        number = (p.generation_meta or {}).get("number")
        lines.append(f"- [{files.get(p.material_id, '기출')}] {number or '?'}번 ({names.get(links.get(p.id), '분류 안 됨')}): {p.stem[:180]}")
    return chosen, "\n".join(lines) or "올린 기출 없음"


def spread(db: Session, books: list[m.Textbook], n: int = 24) -> list[textbooks.Hit]:
    out = []
    for b in books:
        rows = list(db.scalars(select(m.TextbookPage).where(m.TextbookPage.textbook_id == b.id, m.TextbookPage.method != "blank")
                               .order_by(m.TextbookPage.page_no)))
        starts = {e["page"] for e in (b.toc or []) if e.get("page") and e.get("level") == 1}
        picked = [r for r in rows if r.page_no in starts] or rows[::max(1, len(rows) // max(1, n // len(books)))]
        out += [textbooks.Hit(r.textbook_id, r.page_no, r.label, r.text) for r in picked[: n // len(books)]]
    return out


def create(db: Session, llm: LLM, user: m.User, project: m.Project) -> m.TextbookNote:
    books = textbooks.ready_books(db, user, project)
    if not books:
        raise SummaryError("먼저 교재를 올리고, 다 읽을 때까지 기다려 주세요")
    chosen, past_text = topics(db, user, project)
    if not chosen:
        raise SummaryError("요약할 개념을 찾지 못했어요. 기출을 올리거나 학습 범위를 정해 주세요")

    seen, hits = set(), []
    for _, _, query in chosen:
        for h in textbooks.search(db, user, books, query, k=PAGES_PER_TOPIC):
            if (h.textbook_id, h.page_no) not in seen:
                seen.add((h.textbook_id, h.page_no))
                hits.append(h)
    if not hits:  # 주제와 겹치는 쪽이 없으면 목차의 장 시작 쪽 → 없으면 책 전체에서 고르게
        hits = spread(db, books)
    if not hits:
        raise SummaryError("교재에서 읽은 글자가 없어요. 교재를 다시 올려 주세요")
    book_titles = ", ".join((b.info or {}).get("title") or b.filename for b in books)
    source = textbooks.excerpts(hits, max_chars=1800, total=40000)
    prompt = (f"시험: {project.name}\n교재: {book_titles}\n\n[올린 기출 문항]\n{past_text}\n\n"
              f"[요약할 주제 (자주 나온 순)]\n" + "\n".join(f"- {name}" for _, name, _ in chosen)
              + f"\n\n[교재 발췌]\n{source}")

    s = get_settings()
    note = feedback = None
    for _ in range(2):
        try:
            gen = llm.structured(model=s.openai_model_generate, effort=s.openai_effort_generate, instructions=INSTRUCTIONS,
                                 prompt=prompt + (f"\n\n[지난번 검토에서 지적된 오류 — 반드시 고칠 것]\n{feedback}" if feedback else ""),
                                 schema=SummaryNote, max_output_tokens=16000)
            textbooks._log_call(db, "textbook_summary", user.id, gen.usage)
        except LLMError as e:
            textbooks._log_call(db, "textbook_summary", user.id, model=s.openai_model_generate, error=str(e))
            continue
        draft = gen.data
        if not draft.sections:
            feedback = "sections 가 비어 있음"
            continue
        try:
            ver = llm.structured(model=s.openai_model_verify, effort=s.openai_effort_verify, instructions=VERIFIER_INSTRUCTIONS,
                                 prompt=f"[교재 발췌]\n{source}\n\n[요약 노트]\n{draft.model_dump_json(indent=1)}", schema=SummaryVerdict)
            textbooks._log_call(db, "summary_verify", user.id, ver.usage)
        except LLMError as e:
            textbooks._log_call(db, "summary_verify", user.id, model=s.openai_model_verify, error=str(e))
            continue
        if ver.data.accurate and not ver.data.issues:
            note = draft
            break
        feedback = "\n".join(f"- {x}" for x in ver.data.issues) or "- 검증자가 오류를 지적함"
    if note is None:
        db.commit()  # 실패해도 호출 기록(비용)은 남긴다
        raise SummaryError("요약 노트를 검증까지 마치지 못했어요. 잠시 후 다시 시도해 주세요")

    meta = {"generate_model": s.openai_model_generate, "verify_model": s.openai_model_verify,
            "topics": [cid for cid, _, _ in chosen], "pages": [h.cite for h in hits][:60], "fixed": feedback is not None}
    content = note.model_dump()
    note_id = db.scalar(insert(m.TextbookNote).values(id=uuid.uuid4(), user_id=user.id, project_id=project.id, textbook_id=books[0].id,
                                                      content=content, generation_meta=meta)
                        .on_conflict_do_update(index_elements=["project_id"],
                                               set_={"content": content, "generation_meta": meta, "textbook_id": books[0].id,
                                                     "created_at": func.now()})
                        .returning(m.TextbookNote.id))
    db.commit()
    return db.get(m.TextbookNote, note_id)
