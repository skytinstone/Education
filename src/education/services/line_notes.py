"""줄노트 — 컴퓨터 화면의 QR 을 휴대폰·태블릿으로 찍어 열고, 줄에 맞춰 손으로 쓴 서술형 풀이를 첨삭한다.

1. 컴퓨터에서 노트를 열면 이 노트 하나만 쓸 수 있는 티켓(3시간)이 든 주소를 QR 로 보여 준다 → 다른 기기는 로그인하지 않는다
2. 손으로 쓴 그림 또는 '직접 입력' 탭의 글을 보낸다. 그림은 줄 높이가 모두 같고 여백에 줄 번호가 있다 → AI 가 단계마다 '몇 째 줄부터 몇 째 줄'을 돌려주면 그림 위 제자리에 표시한다
3. 위에서부터 1번, 2번 … 단계로 맞음·틀림을 정하고, 틀린 단계는 생각할 질문과 바른 계산을 준다
4. 처음 틀린 단계의 바른 계산은 계산 도구(ai/math_check.py)로 검산하고, 어긋나면 이유를 알려 주고 한 번 다시 첨삭하게 한다
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Literal
from uuid import UUID

import segno
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from education import security
from education.ai import math_check
from education.config import get_settings
from education.db import models as m
from education.harness import prompts
from education.services import generator, materials, review
from education.services.llm import LLM, Attachment, LLMError

log = logging.getLogger(__name__)

TICKET = "note"
TICKET_TTL = timedelta(hours=3)
STALE = timedelta(minutes=8)  # 이보다 오래 '확인하는 중'이면 서버가 재시작된 것 — 다시 보낼 수 있게 한다
DAILY_REVIEWS = 40  # 한 문제를 하루에 확인받을 수 있는 횟수 — QR 주소가 새어 나가도 AI 비용이 커지지 않게
MAX_PIXELS = 12_000_000
PAGE_ROWS = 16  # 긴 노트는 이만큼씩 잘라 보낸다 — 한 장으로 보내면 AI 가 받는 그림이 줄어 글씨가 뭉개진다
NOTE_DIR = "notes"  # UPLOAD_DIR/{user_id}/notes/ — 탈퇴하면 materials.delete_user_files 가 폴더째 지운다

INSTRUCTIONS = prompts.text("review.line_note_instructions")  # harness/prompts/review/line_note_instructions.md
HIDE_ANSWER = ("\n- 학생은 아직 이 문제의 답을 제출하지 않았다. 틀린 단계의 fix 는 그 단계까지만 쓰고, 문제의 최종 답은 어디에도 쓰지 않는다. "
               "틀린 단계가 최종 답을 구하는 단계면 fix 에는 마지막 값을 구하기 직전 식까지만 쓴다. solution_path 는 빈 목록으로 둔다")


class NoteStep(BaseModel):
    row_from: int = Field(description="이 단계가 시작하는 줄 번호 (L1 이면 1)")
    row_to: int = Field(description="이 단계가 끝나는 줄 번호")
    step: str = Field(description="학생이 쓴 그대로 (수식은 LaTeX 로 $ 로 감싸서)")
    thinking: str = Field(description="이 단계에서 학생이 하려던 것 한 문장")
    result: Literal["correct", "wrong", "carried"] = Field(
        description="correct: 맞음, wrong: 이 단계에서 새로 틀림, carried: 방법은 맞지만 앞에서 틀린 값을 이어받음")
    comment: str = Field(description="맞으면 짧은 확인, 틀리면 무엇이 왜 틀렸는지")
    guide: str = Field(description="wrong 이면 스스로 고치게 하는 질문이나 첫걸음, 아니면 빈 문자열")
    fix: str = Field(description="wrong·carried 면 이 단계의 바른 계산, 아니면 빈 문자열")


class NoteReview(BaseModel):
    verdict: Literal["correct", "partial", "wrong", "unreadable"] = Field(
        description="correct: 풀이와 답 모두 맞음, partial: 방향은 맞지만 실수나 빠진 단계가 있음, wrong: 접근이 틀림, unreadable: 읽을 수 없음")
    steps: list[NoteStep] = Field(description="위에서부터 차례로")
    summary: str = Field(description="사고 흐름 전체에 대한 평가 두세 문장")
    solution_path: list[str] = Field(description="처음 틀린 단계부터 답까지 바르게 푸는 과정, 한 항목에 한 단계")


class NoteError(Exception):
    """화면에 그대로 보여 줄 오류."""


class NoteBusy(NoteError):
    pass


class NoteLimit(NoteError):
    pass


# ---------- 열기 ----------
def open_note(db: Session, user: m.User, problem: m.Problem) -> tuple[m.SolutionNote, str, str, datetime]:
    """(노트, 주소, QR SVG, 주소가 만료되는 때). 이미 있으면 쓰던 노트를 이어 쓴다."""
    db.execute(insert(m.SolutionNote).values(user_id=user.id, problem_id=problem.id)
               .on_conflict_do_nothing(constraint="uq_solution_note_user_problem"))
    note = db.scalar(select(m.SolutionNote).where(m.SolutionNote.user_id == user.id, m.SolutionNote.problem_id == problem.id))
    db.commit()
    expires = datetime.now(timezone.utc) + TICKET_TTL
    ticket = security.create_ticket(TICKET, {"nid": str(note.id)}, TICKET_TTL)
    # 티켓은 # 뒤에 둔다 — 브라우저가 서버로 보내지 않아 접속 기록에 남지 않는다
    url = f"{get_settings().public_base_url.rstrip('/')}/app/note.html#{ticket}"
    qr = segno.make(url, error="l", micro=False).svg_inline(scale=4, border=2, dark="#0f172a", light="#fff", omitsize=True)
    return note, url, qr, expires


def from_ticket(db: Session, token: str | None) -> m.SolutionNote | None:
    got = security.read_ticket(token, TICKET) if token else None
    try:
        note = db.get(m.SolutionNote, UUID(got["nid"])) if got else None
    except (KeyError, ValueError):
        return None
    if note is None:
        return None
    user = db.get(m.User, note.user_id)
    return None if user is None or user.suspended_at else note


def is_stale(note: m.SolutionNote) -> bool:
    return note.status == "reviewing" and (note.submitted_at is None or datetime.now(timezone.utc) - note.submitted_at > STALE)


def image_bytes(note: m.SolutionNote) -> bytes | None:
    path = materials.UPLOAD_DIR / note.storage_path if note.storage_path else None
    return path.read_bytes() if path and path.is_file() else None


# ---------- 첨삭 ----------
def _answer_open(db: Session, note: m.SolutionNote) -> bool:
    """정답을 보여 줘도 되는가 — 답을 낸 문제이거나, 정답지에서 이미 정답을 볼 수 있는 문제."""
    tried = select(m.Attempt.id).where(m.Attempt.user_id == note.user_id, m.Attempt.problem_id == note.problem_id).limit(1)
    return db.scalar(tried) is not None or db.get(m.ProblemAnswer, note.problem_id) is not None


def _check_image(data: bytes) -> None:
    try:
        with Image.open(BytesIO(data)) as im:
            if im.format != "PNG" or im.width * im.height > MAX_PIXELS:
                raise NoteError("노트 그림이 너무 커요")
            im.verify()
    except NoteError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise NoteError("노트 그림을 읽을 수 없어요") from None


def pages(image: Attachment, rows: int) -> list[Attachment]:
    """긴 노트 그림을 PAGE_ROWS 줄씩 자른다. 경계에 걸친 식을 놓치지 않게 앞 장의 마지막 줄을 다음 장에 한 번 더 넣는다."""
    if rows <= PAGE_ROWS:
        return [image]
    out = []
    with Image.open(BytesIO(image.data)) as im:
        for top in range(0, rows - 1, PAGE_ROWS - 1):
            buf = BytesIO()
            im.crop((0, im.height * top // rows, im.width, im.height * min(rows, top + PAGE_ROWS) // rows)).save(buf, "PNG")
            out.append(Attachment(data=buf.getvalue(), mime="image/png", filename=f"note-{len(out) + 1}.png"))
    return out


def begin(db: Session, note: m.SolutionNote, attachment: Attachment | None, rows: int | None, text: str | None) -> None:
    """그림이나 글을 저장하고 '확인하는 중'으로 바꾼다. 두 번 눌러도 한 번만 시작한다."""
    if attachment:
        _check_image(attachment.data)
    note = db.scalar(select(m.SolutionNote).where(m.SolutionNote.id == note.id)
                     .with_for_update().execution_options(populate_existing=True))
    if note.status == "reviewing" and not is_stale(note):
        db.rollback()
        raise NoteBusy("지금 풀이를 확인하고 있어요. 잠시만 기다려 주세요")
    since = datetime.now(timezone.utc) - timedelta(days=1)
    used = db.scalar(select(func.count()).select_from(m.LLMCall).where(
        m.LLMCall.user_id == note.user_id, m.LLMCall.problem_id == note.problem_id, m.LLMCall.purpose == "line_note",
        m.LLMCall.created_at > since)) or 0
    if used >= DAILY_REVIEWS:
        db.rollback()
        raise NoteLimit("이 문제는 오늘 확인받을 수 있는 횟수를 모두 썼어요. 내일 다시 해 주세요")
    if attachment:
        folder = materials.UPLOAD_DIR / str(note.user_id) / NOTE_DIR
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{note.id}.png"
        path.write_bytes(attachment.data)
        note.storage_path, note.text = path.relative_to(materials.UPLOAD_DIR).as_posix(), None
    else:
        note.text = text.rstrip()
        rows = note.text.count("\n") + 1
    note.status, note.rows, note.review, note.error = "reviewing", rows, None, None
    note.submitted_at = datetime.now(timezone.utc)
    db.commit()


def tidy(r: NoteReview, rows: int, revealed: bool) -> dict:
    """줄 번호를 노트 안으로 맞추고 위에서부터 차례로 늘어놓는다 (단계 번호 = 순서). 화면이 쓰는 dict 로."""
    steps = []
    for s in r.steps:
        a, b = sorted((min(rows, max(1, s.row_from)), min(rows, max(1, s.row_to))))
        steps.append({**s.model_dump(), "row_from": a, "row_to": b})
    steps.sort(key=lambda s: (s["row_from"], s["row_to"]))
    for prev, cur in zip(steps, steps[1:]):
        if cur["row_from"] <= prev["row_to"]:  # 겹치면 앞 단계를 줄인다 (같은 줄에서 시작하면 그대로 둔다)
            prev["row_to"] = max(prev["row_from"], cur["row_from"] - 1)
    first = next((i for i, s in enumerate(steps, 1) if s["result"] == "wrong"), None)
    verdict = "partial" if first and r.verdict == "correct" else r.verdict
    return {"verdict": verdict, "steps": steps, "summary": r.summary, "first_error": first,
            "solution_path": r.solution_path if revealed else [], "revealed": revealed, "checked": None}


def _ask(db: Session, llm: LLM, note: m.SolutionNote, prompt: str, instructions: str, files: list[Attachment] | None) -> NoteReview:
    s = get_settings()
    usage = error = None
    try:
        res = llm.structured(model=s.openai_model_verify, effort=s.openai_effort_verify, instructions=instructions,
                             prompt=prompt, schema=NoteReview, files=files)
        usage = res.usage
        return res.data
    except LLMError as e:
        error = str(e)
        raise
    finally:
        db.add(m.LLMCall(
            purpose="line_note", model=s.openai_model_verify, ok=error is None, error=error, user_id=note.user_id,
            problem_id=note.problem_id, cost_usd=usage.cost_usd if usage else None,
            **({"input_tokens": usage.input_tokens, "cached_tokens": usage.cached_tokens, "output_tokens": usage.output_tokens,
                "reasoning_tokens": usage.reasoning_tokens, "latency_ms": usage.latency_ms} if usage else {})))
        db.commit()


def _verify_fix(db: Session, note: m.SolutionNote, problem: m.Problem, out: dict) -> tuple[bool | None, str]:
    """처음 틀린 단계의 바른 계산을 도구로 검산한다 → (맞음·틀림·확인 못 함, 이유). 검산이 실패해도 첨삭은 막지 않는다."""
    if not out["first_error"] or not math_check.enabled(problem.domain):
        return None, ""
    n = out["first_error"]
    before = "\n".join(f"{i}) {s['step']}" for i, s in enumerate(out["steps"][:n], 1))
    question = (f"{problem.stem}\n\n[학생 풀이 — {n}번째 단계가 틀렸다]\n{before}\n\n"
                f"{n}번째 단계를 바르게 고친 계산이 [출제 정답]에 있다. 문제의 최종 답이 아니라 그 계산의 등식이 모두 맞는지 확인하라.")
    s = get_settings()
    try:
        res, usage, _ = math_check.check(question, out["steps"][n - 1]["fix"])
    except LLMError as e:
        db.add(m.LLMCall(purpose="line_note_check", model=s.openai_model_verify, ok=False, error=str(e),
                         user_id=note.user_id, problem_id=problem.id))
        db.commit()
        return None, ""
    db.add(m.LLMCall(purpose="line_note_check", model=s.openai_model_verify, ok=True, user_id=note.user_id, problem_id=problem.id,
                     cost_usd=usage.cost_usd, input_tokens=usage.input_tokens, cached_tokens=usage.cached_tokens,
                     output_tokens=usage.output_tokens, reasoning_tokens=usage.reasoning_tokens, latency_ms=usage.latency_ms))
    db.commit()
    return (res.agrees if res.checkable else None), res.reason


def run(db: Session, llm: LLM, note: m.SolutionNote, problem: m.Problem, image: Attachment | None) -> None:
    """첨삭하고 결과를 노트에 저장한다. 실패하면 status=failed 로 남기고 NoteError."""
    try:
        revealed = _answer_open(db, note)
        row = db.get(m.ProblemAnswer, problem.id)
        solution = problem.solution or (row.ai_solution if row else "") or "(없음 — 직접 풀어서 확인)"
        choices = "\n".join(f"{i}) {c}" for i, c in enumerate(problem.choices or [], 1))
        course = generator.course_brief(db, problem.concepts[0].course_id) if problem.concepts else ""
        files = pages(image, note.rows) if image else None
        if files is None:
            written = "직접 입력한 글\n" + "\n".join(f"L{i}: {line}" for i, line in enumerate(note.text.split("\n"), 1))
        else:
            written = f"첨부한 줄노트 그림 (L1 ~ L{note.rows})" + (
                f". 길어서 {len(files)}장으로 나눴고, 앞 장의 마지막 줄이 다음 장 첫 줄에 한 번 더 나온다" if len(files) > 1 else "")
        prompt = (f"{course}\n\n[문제]\n{problem.stem}\n{choices}\n\n[기준 답] {problem.answer or '(없음 — 직접 풀어서 확인)'}\n"
                  f"[해설]\n{solution}\n\n[학생 풀이]\n{written}")
        instructions = INSTRUCTIONS + ("" if revealed else HIDE_ANSWER)
        out = tidy(_ask(db, llm, note, prompt, instructions, files), note.rows, revealed)
        out["checked"], why = _verify_fix(db, note, problem, out)
        if out["checked"] is False:
            retry = (f"{prompt}\n\n[검산에서 나온 지적]\n먼저 한 첨삭에서 {out['first_error']}번째 단계를 "
                     f"'{out['steps'][out['first_error'] - 1]['fix']}' 로 고쳤는데 계산 도구 결과와 달랐다: {why}\n다시 계산해서 첨삭하라.")
            out = tidy(_ask(db, llm, note, retry, instructions, files), note.rows, revealed)
            out["checked"], _ = _verify_fix(db, note, problem, out)
        note.status, note.review = "done", out
        db.commit()
    except Exception as e:
        db.rollback()
        log.warning("줄노트 첨삭 실패: %s: %s", type(e).__name__, e)
        note.status, note.error = "failed", "풀이를 확인하지 못했어요. 잠시 후 다시 시도해 주세요"
        db.commit()
        raise NoteError(note.error) from e


def decode(data_url: str) -> Attachment:
    try:
        return review.decode_image(data_url)
    except review.ImageError as e:
        raise NoteError(str(e)) from None
