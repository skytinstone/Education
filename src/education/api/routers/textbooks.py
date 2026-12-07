"""교재 한 권 업로드 · 처리 상태 · 표지 · 기출 공식 요약 노트 (services/textbooks.py · textbook_notes.py)."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import select

from education.api.deps import DB, CurrentUser, owned
from education.db import models as m
from education.db.session import session_factory
from education.services import materials, quota, textbook_notes, textbooks
from education.services.llm import get_llm

router = APIRouter(tags=["교재"])
MAX_PER_PROJECT = 3


class TextbookOut(BaseModel):
    model_config = {"from_attributes": True}
    id: UUID
    project_id: UUID
    filename: str
    size_bytes: int
    page_count: int
    pages_done: int
    ocr_pages: int
    status: str  # uploaded | reading | indexing | ready | failed
    error: str | None
    info: dict | None
    toc: list | None
    has_cover: bool
    created_at: datetime
    ready_at: datetime | None

    @classmethod
    def of(cls, b: m.Textbook) -> "TextbookOut":
        return cls.model_validate({**{k: getattr(b, k) for k in cls.model_fields if k != "has_cover"}, "has_cover": bool(b.cover_path)})


class NoteOut(BaseModel):
    model_config = {"from_attributes": True}
    id: UUID
    project_id: UUID
    textbook_id: UUID | None
    content: dict
    created_at: datetime


@router.post("/projects/{project_id}/textbooks", status_code=status.HTTP_201_CREATED)
def upload_textbook(project_id: UUID, user: CurrentUser, db: DB, background: BackgroundTasks,
                    file: Annotated[UploadFile, File()], rights_confirmed: Annotated[bool, Form()] = False,
                    open_session=Depends(session_factory)) -> TextbookOut:
    """교재 PDF 한 권 (500MB·2,000쪽까지). 받은 뒤 백그라운드에서 쪽마다 읽는다 — 진행률은 GET 으로."""
    project = owned(db, m.Project, project_id, user)
    if not rights_confirmed:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "본인이 학습용으로 쓸 수 있는 교재인지 확인해 주세요")
    count = len(list(db.scalars(select(m.Textbook.id).where(m.Textbook.project_id == project.id))))
    if count >= MAX_PER_PROJECT:
        raise HTTPException(status.HTTP_409_CONFLICT, f"교재는 프로젝트마다 {MAX_PER_PROJECT}권까지 올릴 수 있어요")
    if get_llm() is not None:
        quota.check(db, user)
    try:
        book = textbooks.save_upload(db, user, project, file.filename or "textbook.pdf", file.file, rights_confirmed)
    except textbooks.TextbookError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None
    if not project.textbook:
        project.textbook = book.filename.rsplit(".", 1)[0][:120]
    db.commit()
    background.add_task(textbooks.process, book.id, open_session)
    return TextbookOut.of(book)


@router.get("/projects/{project_id}/textbooks")
def list_textbooks(project_id: UUID, user: CurrentUser, db: DB) -> list[TextbookOut]:
    project = owned(db, m.Project, project_id, user)
    rows = db.scalars(select(m.Textbook).where(m.Textbook.project_id == project.id).order_by(m.Textbook.created_at))
    return [TextbookOut.of(b) for b in rows]


@router.get("/textbooks/{textbook_id}/cover")
def textbook_cover(textbook_id: UUID, user: CurrentUser, db: DB) -> FileResponse:
    book = owned(db, m.Textbook, textbook_id, user)
    path = materials.UPLOAD_DIR / (book.cover_path or "")
    if not book.cover_path or not path.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "표지가 없어요")
    return FileResponse(path, media_type="image/webp", headers={"Cache-Control": "private, max-age=86400"})


@router.post("/textbooks/{textbook_id}/retry", status_code=status.HTTP_202_ACCEPTED)
def retry_textbook(textbook_id: UUID, user: CurrentUser, db: DB, background: BackgroundTasks,
                   open_session=Depends(session_factory)) -> TextbookOut:
    """멈춘 교재를 남은 쪽부터 이어서 읽는다."""
    book = owned(db, m.Textbook, textbook_id, user)
    if book.status != "failed":
        raise HTTPException(status.HTTP_409_CONFLICT, "실패한 교재만 이어서 읽을 수 있어요")
    if get_llm() is not None:
        quota.check(db, user)
    book.status = "reading" if book.storage_path and book.pages_done < book.page_count else "indexing"
    book.error, book.heartbeat_at = None, None
    db.commit()
    background.add_task(textbooks.process, book.id, open_session)
    return TextbookOut.of(book)


@router.delete("/textbooks/{textbook_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_textbook(textbook_id: UUID, user: CurrentUser, db: DB) -> None:
    textbooks.remove(db, owned(db, m.Textbook, textbook_id, user))
    db.commit()


# ---------- 기출 공식 요약 노트 ----------
@router.get("/projects/{project_id}/summary-note")
def get_summary_note(project_id: UUID, user: CurrentUser, db: DB) -> NoteOut | None:
    project = owned(db, m.Project, project_id, user)
    note = db.scalar(select(m.TextbookNote).where(m.TextbookNote.project_id == project.id, m.TextbookNote.user_id == user.id))
    return NoteOut.model_validate(note) if note else None


@router.post("/projects/{project_id}/summary-note")
def make_summary_note(project_id: UUID, user: CurrentUser, db: DB) -> NoteOut:
    """올린 기출과 교재로 요약 노트를 만든다 (검증까지 30초~2분). 다시 부르면 새로 만든다."""
    project = owned(db, m.Project, project_id, user)
    llm = get_llm()
    if llm is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "AI 를 쓸 수 없어요")
    quota.check(db, user)
    try:
        return NoteOut.model_validate(textbook_notes.create(db, llm, user, project))
    except textbook_notes.SummaryError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None
