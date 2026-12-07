"""교재 한 권 — 전공서적 PDF 를 통째로 올려 쪽마다 글자를 뽑고, 요약 노트·문제 생성·튜터의 근거로 쓴다.

기출 업로드(materials.py, 20MB·30쪽)는 시험지 한 부를 AI 에 통째로 보내는 구조라 책 한 권에는 맞지 않는다. 여기서는
1. 업로드를 조각으로 디스크에 바로 쓴다 (서버 메모리에 파일 전체를 올리지 않음). 500MB·2,000쪽까지
2. 쪽마다 글자 층이 있으면 그대로 뽑고, 스캔본(글자 층 없음)이면 이미지로 그려 AI 가 판독한다 (싼 모델, 몇 쪽씩 묶어 동시에)
3. 쪽마다 결과를 저장하므로 서버가 재시작돼도 남은 쪽부터 이어서 한다 (heartbeat 가 끊기면 다른 서버가 이어받음)
4. 앞쪽에서 서지 정보(제목·저자·출판사)와 목차를 읽고, 쪽마다 임베딩을 만들어 검색할 수 있게 한다
5. 끝나면 원본 PDF 는 지운다 — 서버 디스크(20GB)와 매일 백업을 지키기 위해. 표지 이미지와 쪽 글자만 남는다

저작권: 올린 사람에게만 보이고, 검색은 항상 그 사람의 교재 안에서만 한다 (search 의 user 조건).
"""

from __future__ import annotations

import io
import logging
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pypdfium2 as pdfium
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from education.ai import rag
from education.config import get_settings
from education.db import models as m
from education.harness import prompts
from education.services import materials, notifications, quota
from education.services.llm import LLM, Attachment, LLMError, get_llm

log = logging.getLogger(__name__)

MAX_BYTES = 500 * 1024 * 1024
MAX_PAGES = 2000
CHUNK = 1024 * 1024            # 업로드를 디스크에 쓰는 단위
TEXT_MIN_CHARS = 60            # 이보다 글자가 적으면 스캔 쪽으로 보고 AI 판독
OCR_BATCH = 3                  # AI 판독 한 번에 보내는 쪽 수
OCR_WORKERS = 3                # 동시에 보내는 판독 요청 수
STEP_PAGES = 24                # 이만큼 처리할 때마다 저장 (재시작하면 여기서부터)
RENDER_SCALE = 150 / 72        # 판독용 이미지 해상도 150dpi
STALE = timedelta(minutes=4)   # heartbeat 가 이만큼 끊기면 멈춘 것으로 보고 이어받는다
EMBED_CHARS = 4000             # 임베딩에 넣는 쪽 글자 수 상한
FRONT_PAGES = 16               # 서지 정보·목차를 읽을 앞쪽 수
ACTIVE = ("uploaded", "reading", "indexing")

OCR_INSTRUCTIONS = prompts.text("textbook.ocr_instructions")    # harness/prompts/textbook/ocr_instructions.md
INFO_INSTRUCTIONS = prompts.text("textbook.info_instructions")  # harness/prompts/textbook/info_instructions.md


class TextbookError(Exception):
    """올릴 수 없는 파일 — 화면에 그대로 보여 줄 이유."""


# ---------- AI 입출력 ----------
class OcrPage(BaseModel):
    index: int = Field(description="첨부한 이미지 순서 (1부터)")
    printed_page: str | None = Field(description="쪽 아래·위에 인쇄된 쪽 번호 (예: '123', 'xii'). 없으면 null")
    text: str = Field(description="쪽의 글자 전부 (읽는 순서대로, 수식은 $…$ LaTeX, 그림은 [그림: 짧은 설명], 표는 | 로 구분)")


class OcrResult(BaseModel):
    pages: list[OcrPage]


class BookInfo(BaseModel):
    title: str = Field(description="책 제목 (부제 포함 가능). 모르면 빈 문자열")
    authors: list[str] = Field(description="저자·역자 (역자는 '(역)' 표시)")
    publisher: str = Field(description="출판사, 모르면 빈 문자열")
    edition: str = Field(description="판 (예: '10판'), 모르면 빈 문자열")
    year: str = Field(description="출판 연도 4자리, 모르면 빈 문자열")
    isbn: str | None = Field(description="ISBN (숫자만), 없으면 null")
    subject: str = Field(description="과목·분야 (예: 일반물리학)")
    summary: str = Field(description="이 책이 다루는 내용 한두 문장")


class TocEntry(BaseModel):
    title: str = Field(description="장·절 제목 (번호 포함, 예: '5장 뉴턴의 운동 법칙')")
    printed_page: str | None = Field(description="목차에 적힌 시작 쪽 번호, 없으면 null")
    level: int = Field(description="1 = 장(chapter), 2 = 절(section)")


class InfoResult(BaseModel):
    info: BookInfo
    toc: list[TocEntry] = Field(description="목차 — 장과 절만 (최대 80개). 목차 쪽이 없으면 빈 목록")


# ---------- 업로드 ----------
def folder_of(user_id: uuid.UUID) -> Path:
    """UPLOAD_DIR/{user_id}/textbooks — 탈퇴하면 materials.delete_user_files 가 폴더째 지운다."""
    return materials.UPLOAD_DIR / str(user_id) / "textbooks"


def save_upload(db: Session, user: m.User, project: m.Project, filename: str, stream, rights_confirmed: bool) -> m.Textbook:
    """stream(파일처럼 read 가능)을 조각으로 디스크에 쓰고 쪽수·표지를 확인한다. 실패하면 파일을 지우고 TextbookError."""
    if not filename.lower().endswith(".pdf"):
        raise TextbookError("교재는 PDF 파일로 올려 주세요")
    book_id = uuid.uuid4()
    folder = folder_of(user.id)
    folder.mkdir(parents=True, exist_ok=True)
    path, size = folder / f"{book_id}.pdf", 0
    try:
        with path.open("wb") as out:
            while chunk := stream.read(CHUNK):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise TextbookError(f"교재 파일은 {MAX_BYTES // 2**20}MB 까지 올릴 수 있어요")
                out.write(chunk)
        if size < 100 or not path.read_bytes()[:1024].lstrip().startswith(b"%PDF"):
            raise TextbookError("PDF 파일이 아니에요")
        try:
            doc = pdfium.PdfDocument(str(path))
        except pdfium.PdfiumError:
            raise TextbookError("PDF 를 열 수 없어요. 암호가 걸렸거나 손상된 파일인지 확인해 주세요") from None
        try:
            pages = len(doc)
            if not pages:
                raise TextbookError("쪽이 없는 PDF 예요")
            if pages > MAX_PAGES:
                raise TextbookError(f"교재는 {MAX_PAGES:,}쪽까지 올릴 수 있어요 (지금 {pages:,}쪽)")
            cover = folder / f"{book_id}-cover.webp"
            _render(doc, 0, 480 / max(1.0, doc[0].get_width())).save(cover, "WEBP", quality=82)
        finally:
            doc.close()
    except BaseException:
        path.unlink(missing_ok=True)
        (folder / f"{book_id}-cover.webp").unlink(missing_ok=True)
        raise
    book = m.Textbook(id=book_id, user_id=user.id, project_id=project.id, filename=Path(filename).name[:255], size_bytes=size,
                      page_count=pages, storage_path=str(path.relative_to(materials.UPLOAD_DIR)),
                      cover_path=str(cover.relative_to(materials.UPLOAD_DIR)), rights_confirmed=rights_confirmed)
    db.add(book)
    return book


def _render(doc: pdfium.PdfDocument, index: int, scale: float):
    page = doc[index]
    try:
        return page.render(scale=scale).to_pil().convert("RGB")
    finally:
        page.close()


def remove(db: Session, book: m.Textbook) -> None:
    for rel in (book.storage_path, book.cover_path):
        if rel:
            (materials.UPLOAD_DIR / rel).unlink(missing_ok=True)
    db.delete(book)


# ---------- 처리 (쪽 읽기 → 서지·목차 → 임베딩) ----------
def claim(db: Session, book_id: uuid.UUID) -> bool:
    """처리를 맡는다 — 새로 올렸거나, 처리 중인데 heartbeat 가 끊긴 교재만. 서버 여러 개가 같은 책을 동시에 잡지 않게 한 문장으로."""
    now = datetime.now(timezone.utc)
    got = db.execute(update(m.Textbook).where(
        m.Textbook.id == book_id,
        or_(m.Textbook.status == "uploaded",
            (m.Textbook.status.in_(("reading", "indexing"))
             & or_(m.Textbook.heartbeat_at.is_(None), m.Textbook.heartbeat_at < now - STALE))))
        .values(status=func.coalesce(func.nullif(m.Textbook.status, "uploaded"), "reading"), heartbeat_at=now, error=None)
        .returning(m.Textbook.id)).first()
    db.commit()
    return got is not None


def process(book_id: uuid.UUID, open_session: Callable[[], AbstractContextManager[Session]], *, llm: LLM | None = None) -> None:
    """교재 하나를 끝까지 처리한다 (백그라운드). 이미 다른 곳에서 처리 중이면 바로 돌아간다."""
    with open_session() as db:
        if not claim(db, book_id):
            return
        book = db.get(m.Textbook, book_id)
        try:
            _run(db, book, llm if llm is not None else get_llm())
        except TextbookError as e:
            db.rollback()
            book = db.get(m.Textbook, book_id)
            book.status, book.error = "failed", str(e)
            db.commit()
        except Exception:
            log.exception("교재 처리 실패 %s", book_id)
            db.rollback()
            book = db.get(m.Textbook, book_id)
            book.status, book.error = "failed", "교재를 읽다가 멈췄어요. '이어서 읽기'를 누르면 남은 쪽부터 다시 해요"
            db.commit()


def _run(db: Session, book: m.Textbook, llm: LLM | None) -> None:
    if book.status == "reading":
        _read_pages(db, book, llm)
        book.status = "indexing"
        _beat(db, book)
    _read_info(db, book, llm)
    _embed_pages(db, book)
    if book.storage_path:  # 원본은 더 쓰지 않는다 — 디스크·백업 보호
        (materials.UPLOAD_DIR / book.storage_path).unlink(missing_ok=True)
        book.storage_path = None
    book.status, book.error, book.ready_at = "ready", None, datetime.now(timezone.utc)
    title = (book.info or {}).get("title") or book.filename
    notifications.notify(db, book.user_id, "material", f"교재를 다 읽었어요: {title[:60]}",
                         body=f"{book.page_count}쪽 · 요약 노트를 만들어 보세요", link=f"#/project/{book.project_id}")
    db.commit()


def _beat(db: Session, book: m.Textbook) -> None:
    book.heartbeat_at = datetime.now(timezone.utc)
    db.commit()


def _log_call(db: Session, purpose: str, user_id: uuid.UUID, usage=None, model: str = "", error: str | None = None) -> None:
    if usage is None:
        db.add(m.LLMCall(purpose=purpose, model=model, ok=False, error=(error or "")[:500], user_id=user_id))
        return
    db.add(m.LLMCall(purpose=purpose, model=usage.model, ok=True, user_id=user_id, cost_usd=usage.cost_usd,
                     input_tokens=usage.input_tokens, cached_tokens=usage.cached_tokens, output_tokens=usage.output_tokens,
                     reasoning_tokens=usage.reasoning_tokens, latency_ms=usage.latency_ms))


CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def clean(text: str) -> str:
    """PDF 글자 층의 제어 문자 정리 — PostgreSQL text 는 NUL(0x00)을 받지 않는다."""
    return CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


PAGE_NUM = re.compile(r"^\s*[-–]?\s*(\d{1,4})\s*[-–]?\s*$")


def guess_label(text: str) -> str | None:
    """글자 층의 첫 줄·마지막 줄이 숫자뿐이면 인쇄된 쪽 번호로 본다."""
    lines = [x for x in text.strip().splitlines() if x.strip()]
    for line in (lines[-1:] + lines[:1]) if lines else []:
        if mt := PAGE_NUM.match(line):
            return mt.group(1)
    return None


def _read_pages(db: Session, book: m.Textbook, llm: LLM | None) -> None:
    path = materials.UPLOAD_DIR / (book.storage_path or "")
    if not book.storage_path or not path.exists():
        raise TextbookError("원본 파일이 없어요. 교재를 지우고 다시 올려 주세요")
    s = get_settings()
    done = set(db.scalars(select(m.TextbookPage.page_no).where(m.TextbookPage.textbook_id == book.id)))
    doc = pdfium.PdfDocument(str(path))
    try:
        todo = [i for i in range(1, len(doc) + 1) if i not in done]
        for start in range(0, len(todo), STEP_PAGES):
            step = todo[start:start + STEP_PAGES]
            rows, scans = [], []
            for no in step:
                page = doc[no - 1]
                try:
                    tp = page.get_textpage()
                    text = clean(tp.get_text_range()).strip()
                    tp.close()
                finally:
                    page.close()
                if len(text) >= TEXT_MIN_CHARS:
                    rows.append(m.TextbookPage(textbook_id=book.id, page_no=no, text=text, method="text", label=guess_label(text)))
                else:
                    scans.append(no)
            if scans:
                if llm is None:
                    raise TextbookError("스캔본 교재라 AI 판독이 필요한데, 지금은 AI 를 쓸 수 없어요")
                if why := quota.reason(db, db.get(m.User, book.user_id)):
                    raise TextbookError(f"{why} — 그때 '이어서 읽기'를 누르면 남은 쪽부터 이어서 해요")
                rows += _ocr(db, book, doc, scans, llm, s.openai_model_ocr)
            db.add_all(rows)
            book.pages_done = len(done) + start + len(step)
            book.ocr_pages += sum(r.method == "ocr" for r in rows)
            _beat(db, book)
    finally:
        doc.close()


def _ocr(db: Session, book: m.Textbook, doc: pdfium.PdfDocument, pages: list[int], llm: LLM, model: str) -> list[m.TextbookPage]:
    """스캔 쪽을 이미지로 그려(이 스레드에서 — pdfium 은 스레드에 안전하지 않다) 몇 쪽씩 묶어 동시에 판독한다."""
    batches = []
    for i in range(0, len(pages), OCR_BATCH):
        group = pages[i:i + OCR_BATCH]
        files = []
        for no in group:
            buf = io.BytesIO()
            _render(doc, no - 1, RENDER_SCALE).save(buf, "JPEG", quality=72, optimize=True)
            files.append(Attachment(buf.getvalue(), "image/jpeg", f"p{no}.jpg"))
        batches.append((group, files))

    def read(batch):
        group, files = batch
        prompt = f"이미지 {len(group)}장 = 이 교재의 PDF {group[0]}~{group[-1]}쪽. 각 이미지의 글자를 빠짐없이 옮겨 주세요."
        last = None
        # 싼 판독 모델로 두 번, 그래도 안 되면 생성 모델로 한 번 (이미지를 못 받는 모델로 바뀌어도 멈추지 않게)
        for use in (model, model, get_settings().openai_model_generate):
            try:
                return group, llm.structured(model=use, effort="low", instructions=OCR_INSTRUCTIONS, prompt=prompt,
                                             schema=OcrResult, files=files, max_output_tokens=12000), None
            except LLMError as e:
                last = e
                log.warning("교재 판독 실패 (%s, %s쪽~): %s", use, group[0], e)
        return group, None, last

    rows = []
    with ThreadPoolExecutor(max_workers=OCR_WORKERS) as pool:
        for group, result, err in pool.map(read, batches):
            if result is None:
                _log_call(db, "textbook_ocr", book.user_id, model=model, error=str(err))
                db.commit()
                raise TextbookError(f"AI 판독이 실패했어요 ({group[0]}쪽 부근). '이어서 읽기'를 누르면 이 쪽부터 다시 해요")
            _log_call(db, "textbook_ocr", book.user_id, result.usage)
            got = {p.index: p for p in result.data.pages}
            for k, no in enumerate(group, 1):
                p = got.get(k)
                text = clean(p.text if p else "").strip()
                label = ((p.printed_page or "").strip()[:16] or None) if p else None
                rows.append(m.TextbookPage(textbook_id=book.id, page_no=no, text=text, method="ocr" if text else "blank", label=label))
    return rows


def _outline(path: Path) -> list[dict]:
    """PDF 책갈피(있으면) → [{title, page, level}]. 목차는 덤이라 어떤 오류가 나도 빈 목록 (처리를 멈추지 않는다)."""
    try:
        doc = pdfium.PdfDocument(str(path))
    except Exception:
        return []
    out = []
    try:
        for b in doc.get_toc(max_depth=2):  # pypdfium2 5.x: PdfBookmark — get_title() · get_dest().get_index() · level
            title = clean(b.get_title() or "").strip()
            dest = b.get_dest()
            index = dest.get_index() if dest is not None else None
            if title and index is not None and index >= 0:
                out.append({"title": title[:160], "page": index + 1, "level": 1 if b.level == 0 else 2})
            if len(out) >= 120:
                break
    except Exception:
        log.exception("교재 책갈피 읽기 실패 %s", path.name)
    finally:
        doc.close()
    return out


def label_to_page(db: Session, book_id: uuid.UUID) -> tuple[dict[str, int], int | None]:
    """인쇄된 쪽 번호 → PDF 쪽, 그리고 둘의 차이(가장 흔한 값). 목차의 쪽 번호를 PDF 쪽으로 바꿀 때 쓴다."""
    rows = db.execute(select(m.TextbookPage.label, m.TextbookPage.page_no)
                      .where(m.TextbookPage.textbook_id == book_id, m.TextbookPage.label.is_not(None))).all()
    mapping = {label: no for label, no in rows}
    diffs = [no - int(label) for label, no in rows if label.isdigit()]
    offset = max(set(diffs), key=diffs.count) if diffs else None
    return mapping, offset


def _read_info(db: Session, book: m.Textbook, llm: LLM | None) -> None:
    if book.info is not None:
        return
    outline = _outline(materials.UPLOAD_DIR / book.storage_path) if book.storage_path else []
    front = db.execute(select(m.TextbookPage.page_no, m.TextbookPage.text).where(
        m.TextbookPage.textbook_id == book.id, m.TextbookPage.page_no <= FRONT_PAGES).order_by(m.TextbookPage.page_no)).all()
    info = {"title": Path(book.filename).stem, "authors": [], "publisher": "", "edition": "", "year": "", "isbn": None,
            "subject": "", "summary": ""}
    toc = outline
    if llm is not None and front:
        s = get_settings()
        prompt = "\n\n".join(f"[PDF {no}쪽]\n{text[:2500]}" for no, text in front)
        try:
            r = llm.structured(model=s.openai_model_generate, effort="low", instructions=INFO_INSTRUCTIONS,
                               prompt=f"파일 이름: {book.filename}\n\n{prompt}", schema=InfoResult, max_output_tokens=8000)
            _log_call(db, "textbook_info", book.user_id, r.usage)
            info = r.data.info.model_dump()
            info["title"] = info["title"].strip() or Path(book.filename).stem
            if not toc:
                mapping, offset = label_to_page(db, book.id)
                toc = []
                for e in r.data.toc[:80]:
                    printed = (e.printed_page or "").strip()
                    page = mapping.get(printed) or (int(printed) + offset if printed.isdigit() and offset is not None else None)
                    if page is not None and not 1 <= page <= book.page_count:
                        page = None
                    toc.append({"title": e.title.strip()[:160], "page": page, "printed": printed or None, "level": 1 if e.level <= 1 else 2})
        except LLMError as e:
            _log_call(db, "textbook_info", book.user_id, model=s.openai_model_generate, error=str(e))
    book.info, book.toc = info, toc
    _beat(db, book)


def _embed_pages(db: Session, book: m.Textbook) -> None:
    """쪽마다 임베딩 (이미 있는 쪽은 건너뜀). 임베딩을 못 하면(키 없음) 검색은 글자 일치로 대신한다."""
    user = db.get(m.User, book.user_id)
    while True:
        rows = list(db.scalars(select(m.TextbookPage).where(
            m.TextbookPage.textbook_id == book.id, m.TextbookPage.embedding.is_(None), m.TextbookPage.method != "blank")
            .order_by(m.TextbookPage.page_no).limit(32)))  # 32쪽 × 4,000자 — 요청당 토큰 한도 안쪽
        if not rows:
            return
        vecs = rag.embed(db, [_embed_text(book, r) for r in rows], user=user)
        if vecs is None:
            return
        for r, v in zip(rows, vecs):
            r.embedding = v
        _beat(db, book)


def _embed_text(book: m.Textbook, page: m.TextbookPage) -> str:
    title = (book.info or {}).get("title") or ""
    return f"{title} p.{page.label or page.page_no}\n{page.text[:EMBED_CHARS]}"


# ---------- 이어서 처리 (재시작 · 멈춤) ----------
def resume_stale(open_session: Callable[[], AbstractContextManager[Session]]) -> int:
    """멈춘(heartbeat 가 끊긴) 교재를 찾아 이어서 처리한다. 처리한 수."""
    cutoff = datetime.now(timezone.utc) - STALE
    with open_session() as db:
        ids = list(db.scalars(select(m.Textbook.id).where(
            m.Textbook.status.in_(ACTIVE), or_(m.Textbook.heartbeat_at.is_(None), m.Textbook.heartbeat_at < cutoff))
            .order_by(m.Textbook.created_at).limit(3)))
    for book_id in ids:
        process(book_id, open_session)
    return len(ids)


_watchdog_started = False


def start_watchdog(open_session: Callable[[], AbstractContextManager[Session]], every: float = 90.0) -> None:
    """서버가 뜰 때 한 번 — 배포·재시작으로 멈춘 교재 처리를 이어받는 스레드 (테스트에서는 켜지 않음)."""
    global _watchdog_started
    if _watchdog_started or "pytest" in sys.modules:
        return
    _watchdog_started = True

    def loop():
        time.sleep(20)  # 서버가 다 뜰 때까지
        while True:
            try:
                resume_stale(open_session)
            except Exception:
                log.exception("교재 이어받기 실패")
            time.sleep(every)

    threading.Thread(target=loop, name="textbook-watchdog", daemon=True).start()


# ---------- 검색 (요약 노트 · 문제 생성 · 튜터가 근거로) ----------
@dataclass
class Hit:
    textbook_id: uuid.UUID
    page_no: int
    label: str | None
    text: str

    @property
    def cite(self) -> str:
        return f"p.{self.label or self.page_no}"


def ready_books(db: Session, user: m.User, project: m.Project | None = None, *, subject_prefix: str | None = None) -> list[m.Textbook]:
    """다 읽은 내 교재 — 프로젝트를 주면 그 프로젝트 것, subject_prefix 를 주면 그 과목 프로젝트들의 것."""
    q = select(m.Textbook).where(m.Textbook.user_id == user.id, m.Textbook.status == "ready")
    if project is not None:
        q = q.where(m.Textbook.project_id == project.id)
    elif subject_prefix:
        q = q.join(m.Project, m.Project.id == m.Textbook.project_id).where(
            or_(m.Project.subject_id == subject_prefix, func.starts_with(subject_prefix, m.Project.subject_id + ".")))
    return list(db.scalars(q.order_by(m.Textbook.created_at)))


def search(db: Session, user: m.User, books: list[m.Textbook], query: str, *, k: int = 6) -> list[Hit]:
    """내 교재 안에서 query 와 가까운 쪽. 임베딩이 없으면 낱말이 많이 겹치는 쪽."""
    ids = [b.id for b in books if b.user_id == user.id]
    if not ids or not query.strip():
        return []
    base = (select(m.TextbookPage).join(m.Textbook, m.Textbook.id == m.TextbookPage.textbook_id)
            .where(m.Textbook.user_id == user.id, m.TextbookPage.textbook_id.in_(ids), m.TextbookPage.method != "blank"))
    has_vec = db.scalar(select(func.count()).select_from(base.where(m.TextbookPage.embedding.is_not(None)).subquery()))
    vec = rag.embed(db, [query[:2000]], user=user) if has_vec else None
    if vec:
        rows = db.scalars(base.where(m.TextbookPage.embedding.is_not(None))
                          .order_by(m.TextbookPage.embedding.cosine_distance(vec[0])).limit(k))
    else:
        words = [w for w in re.findall(r"[\w가-힣]{2,}", query)][:8]
        if not words:
            return []
        rows = _keyword(db, base, words, k)
    return [Hit(r.textbook_id, r.page_no, r.label, r.text) for r in rows]


def _keyword(db: Session, base, words: list[str], k: int) -> list[m.TextbookPage]:
    rows = list(db.scalars(base.where(or_(*(m.TextbookPage.text.ilike(f"%{w}%") for w in words))).limit(400)))
    rows.sort(key=lambda r: -sum(r.text.count(w) for w in words))
    return rows[:k]


def excerpts(hits: list[Hit], *, max_chars: int = 1600, total: int = 12000) -> str:
    """AI 에게 줄 교재 발췌 — '[교재 p.123] …' 형식. 전체 길이를 total 로 자른다."""
    out, used = [], 0
    for h in hits:
        piece = f"[교재 {h.cite}]\n{h.text[:max_chars].strip()}"
        if used + len(piece) > total:
            break
        out.append(piece)
        used += len(piece)
    return "\n\n".join(out)


def context_for(db: Session, user: m.User, project: m.Project | None, query: str, *, k: int = 4,
                subject_prefix: str | None = None, total: int = 6000) -> str:
    """다른 기능이 프롬프트에 붙일 교재 발췌 (교재가 없으면 빈 문자열). 실패해도 본 기능을 막지 않는다."""
    try:
        books = ready_books(db, user, project, subject_prefix=subject_prefix)
        return excerpts(search(db, user, books, query, k=k), total=total) if books else ""
    except Exception:
        log.exception("교재 검색 실패")
        return ""
