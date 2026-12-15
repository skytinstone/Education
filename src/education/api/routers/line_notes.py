"""줄노트 — QR 로 다른 기기에서 열어 손으로 쓰는 서술형 풀이 (services/line_notes.py).

컴퓨터 쪽(/line-notes, /problems/…)은 로그인한 본인만, 노트를 쓰는 기기(/line-note)는 QR 에 든 티켓으로 그 노트 하나만 쓴다.
"""

from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status

from education.api.deps import DB, CurrentUser, owned
from education.api.dto import LineNoteOpened, LineNoteOut, LineNoteReviewIn
from education.db import models as m
from education.services import line_notes, quota
from education.services.llm import get_llm

router = APIRouter(tags=["줄노트"])


def _out(db, note: m.SolutionNote) -> LineNoteOut:
    p = db.get(m.Problem, note.problem_id)
    stale = line_notes.is_stale(note)
    return LineNoteOut(
        id=note.id, problem_id=note.problem_id, stem=p.stem, choices=p.choices, status="failed" if stale else note.status,
        rows=note.rows, text=note.text, review=note.review, error="확인이 중간에 멈췄어요. 다시 보내 주세요" if stale else note.error,
        opened_at=note.opened_at, submitted_at=note.submitted_at)


@router.post("/problems/{problem_id}/line-note")
def open_line_note(problem_id: str, user: CurrentUser, db: DB) -> LineNoteOpened:
    """이 문제의 줄노트를 열고 QR 을 받는다. 이미 쓰던 노트가 있으면 마지막 첨삭도 함께 온다."""
    p = db.get(m.Problem, problem_id)
    if p is None or p.owner_user_id not in (None, user.id):
        raise HTTPException(404, "문제를 찾을 수 없어요")
    note, url, qr, expires = line_notes.open_note(db, user, p)
    return LineNoteOpened(note=_out(db, note), url=url, qr_svg=qr, expires_at=expires)


@router.get("/line-notes/{note_id}")
def get_line_note(note_id: UUID, user: CurrentUser, db: DB) -> LineNoteOut:
    """컴퓨터 화면이 노트 상태를 물어본다 (다른 기기가 열었는지, 첨삭이 끝났는지)."""
    return _out(db, owned(db, m.SolutionNote, note_id, user))


@router.get("/line-notes/{note_id}/image")
def get_line_note_image(note_id: UUID, user: CurrentUser, db: DB) -> Response:
    data = line_notes.image_bytes(owned(db, m.SolutionNote, note_id, user))
    if data is None:
        raise HTTPException(404, "노트 그림이 없어요")
    return Response(data, media_type="image/png", headers={"Cache-Control": "private, no-store"})


def ticket_note(db: DB, x_note_ticket: Annotated[str | None, Header()] = None) -> m.SolutionNote:
    note = line_notes.from_ticket(db, x_note_ticket)
    if note is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "노트 주소가 만료됐어요. 컴퓨터 화면에서 QR 을 다시 열어 주세요")
    return note


TicketNote = Annotated[m.SolutionNote, Depends(ticket_note)]


@router.get("/line-note")
def read_by_ticket(note: TicketNote, db: DB) -> LineNoteOut:
    note.opened_at = datetime.now(timezone.utc)
    db.commit()
    return _out(db, note)


@router.post("/line-note/review")
def review_by_ticket(body: LineNoteReviewIn, note: TicketNote, db: DB) -> LineNoteOut:
    """쓴 풀이를 보내 줄별로 첨삭받는다 (20초~1분). 결과는 노트에 저장돼 컴퓨터 화면에도 나온다."""
    llm = get_llm()
    if llm is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "AI 가 아직 설정되지 않았어요")
    quota.check(db, db.get(m.User, note.user_id))
    try:
        image = line_notes.decode(body.image) if body.image else None
        line_notes.begin(db, note, image, body.rows, body.text)
    except line_notes.NoteBusy as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    except line_notes.NoteLimit as e:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(e)) from None
    except line_notes.NoteError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None
    try:
        line_notes.run(db, llm, note, db.get(m.Problem, note.problem_id), image)
    except line_notes.NoteError as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from None
    return _out(db, note)
