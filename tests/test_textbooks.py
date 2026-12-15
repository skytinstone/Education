"""교재 한 권 업로드 → 쪽 읽기(글자 층 · AI 판독) → 서지·목차 → 검색 → 기출 공식 요약 노트."""

import io
import threading
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image
from sqlalchemy import select

from education.config import get_settings
from education.db import models as m
from education.db.session import session_factory
from education.services import materials, textbook_notes, textbooks
from education.services.llm import LLMResult, Usage
from education.services.textbooks import BookInfo, InfoResult, OcrPage, OcrResult, TocEntry


# ---------- 테스트용 PDF ----------
def text_pdf(pages: list[str], outline: list[tuple[str, int]] | None = None) -> bytes:
    """글자 층이 있는 아주 작은 PDF (쪽마다 여러 줄, 마지막 줄은 쪽 번호). outline: 책갈피 [(제목, 0부터 쪽)]"""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for body in pages:
        lines = body.split("\n")
        ops = "BT /F1 11 Tf 40 760 Td 14 TL " + " ".join(f"({ln}) Tj T*" for ln in lines) + " ET"
        objs.append(f"<< /Length {len(ops)} >>\nstream\n{ops}\nendstream")
        content = len(objs)
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {content} 0 R "
                    "/Resources << /Font << /F1 3 0 R >> >> >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    if outline:  # 실제 교재 PDF 처럼 책갈피(Outlines)를 단다
        root = len(objs) + 1
        first = root + 1
        items = []
        for i, (title, page) in enumerate(outline):
            me = first + i
            links = (f" /Prev {me - 1} 0 R" if i else "") + (f" /Next {me + 1} 0 R" if i < len(outline) - 1 else "")
            items.append(f"<< /Title ({title}) /Parent {root} 0 R /Dest [{kids[page]} /Fit]{links} >>")
        objs.append(f"<< /Type /Outlines /First {first} 0 R /Last {first + len(outline) - 1} 0 R /Count {len(outline)} >>")
        objs += items
        objs[0] = f"<< /Type /Catalog /Pages 2 0 R /Outlines {root} 0 R >>"
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for i, o in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n{o}\nendobj\n".encode())
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    out.write("".join(f"{x:010d} 00000 n \n" for x in offsets).encode())
    out.write(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def scanned_pdf(n: int) -> bytes:
    """글자 층이 없는 PDF (스캔본처럼 이미지뿐)."""
    imgs = [Image.new("RGB", (300, 420), (255, 255, 255 - i * 10)) for i in range(n)]
    buf = io.BytesIO()
    imgs[0].save(buf, "PDF", save_all=True, append_images=imgs[1:])
    return buf.getvalue()


BODY = "Momentum p = m v is conserved when the net external force is zero. Impulse J equals change in momentum."
TEXT_PAGES = [f"Chapter 9 Linear Momentum\n{BODY}\n{BODY}\n{n}" for n in range(101, 104)]


class FakeLLM:
    """스키마별로 정해 둔 응답을 차례로 (스캔 판독은 받은 이미지 수만큼 쪽을 만들어 돌려준다)."""

    def __init__(self, **queues):
        self.queues = {k: list(v) for k, v in queues.items()}
        self.lock = threading.Lock()
        self.calls = []

    def structured(self, *, model, effort, instructions, prompt, schema, max_output_tokens=16000, files=None):
        with self.lock:
            self.calls.append((schema.__name__, model, prompt, len(files or [])))
            if schema is OcrResult and "OcrResult" not in self.queues:
                start = int(prompt.split("PDF ")[1].split("~")[0])
                data = OcrResult(pages=[OcrPage(index=k, printed_page=str(start + k - 1 + 10),
                                                text=f"운동량 보존 법칙 $p = mv$ 설명 {start + k - 1}쪽")
                                        for k in range(1, len(files) + 1)])
            else:
                data = self.queues[schema.__name__].pop(0)
        return LLMResult(data=data, usage=Usage(model=model, input_tokens=100, output_tokens=100))


# ---------- 준비 ----------
@pytest.fixture(autouse=True)
def tmp_uploads(monkeypatch, tmp_path):
    monkeypatch.setattr(materials, "UPLOAD_DIR", tmp_path)


@pytest.fixture
def background_db(db):
    from education.api.main import app
    app.dependency_overrides[session_factory] = lambda: (lambda: nullcontext(db))
    yield
    app.dependency_overrides.pop(session_factory, None)


def make_project(client, auth):
    r = client.post("/api/projects", json={"name": "편입 물리", "subject_id": "math.math1", "question_type": "text"}, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def upload(client, auth, pid, data, name="Halliday 물리학.pdf", rights="true"):
    return client.post(f"/api/projects/{pid}/textbooks", headers=auth,
                       files={"file": (name, data, "application/pdf")}, data={"rights_confirmed": rights})


def info_result(**kw):
    info = BookInfo(title="Fundamentals of Physics", authors=["Halliday", "Resnick", "Walker"], publisher="Wiley",
                    edition="10판", year="2014", isbn=None, subject="일반물리학", summary="역학부터 현대물리까지")
    return InfoResult(info=info, toc=kw.get("toc", [TocEntry(title="9장 운동량", printed_page="12", level=1)]))


# ---------- 업로드 · 처리 ----------
def test_text_pdf_is_read_without_ai_and_original_removed(client, auth, db, background_db, tmp_path):
    pid = make_project(client, auth)
    r = upload(client, auth, pid, text_pdf(TEXT_PAGES))
    assert r.status_code == 201, r.text
    book = r.json()
    assert book["page_count"] == 3 and book["has_cover"]

    listed = client.get(f"/api/projects/{pid}/textbooks", headers=auth).json()
    assert listed[0]["status"] == "ready" and listed[0]["pages_done"] == 3 and listed[0]["ocr_pages"] == 0
    assert listed[0]["info"]["title"] == "Halliday 물리학"  # AI 가 없으면 파일 이름
    pages = db.scalars(select(m.TextbookPage).where(m.TextbookPage.textbook_id == book["id"]).order_by(m.TextbookPage.page_no)).all()
    assert [p.method for p in pages] == ["text"] * 3 and [p.label for p in pages] == ["101", "102", "103"]
    assert not list(tmp_path.rglob("*.pdf"))  # 원본은 지움 (디스크 보호)
    cover = client.get(f"/api/textbooks/{book['id']}/cover", headers=auth)
    assert cover.status_code == 200 and cover.headers["content-type"] == "image/webp"
    # 프로젝트의 교재 칸이 비어 있었으면 채운다
    assert db.get(m.Project, pid).textbook == "Halliday 물리학"


def test_scanned_pdf_is_read_by_ai_with_printed_pages_and_toc(client, auth, db, background_db, monkeypatch):
    llm = FakeLLM(InfoResult=[info_result()])
    monkeypatch.setattr(textbooks, "get_llm", lambda: llm)
    pid = make_project(client, auth)
    book = upload(client, auth, pid, scanned_pdf(5)).json()

    got = client.get(f"/api/projects/{pid}/textbooks", headers=auth).json()[0]
    assert got["status"] == "ready", got["error"]
    assert got["ocr_pages"] == 5 and got["info"]["title"] == "Fundamentals of Physics"
    # 인쇄된 쪽 12 = PDF 2쪽 (가짜 판독기는 PDF 쪽 + 10 을 인쇄 쪽으로 돌려줌)
    assert got["toc"] == [{"title": "9장 운동량", "page": 2, "printed": "12", "level": 1}]
    ocr = [c for c in llm.calls if c[0] == "OcrResult"]
    assert ocr and all(c[1] == "gpt-6-luna" for c in ocr) and sum(c[3] for c in ocr) == 5
    assert db.scalar(select(m.LLMCall).where(m.LLMCall.purpose == "textbook_ocr")) is not None
    assert db.scalar(select(m.TextbookPage.label).where(m.TextbookPage.textbook_id == book["id"], m.TextbookPage.page_no == 1)) == "11"


def test_scanned_without_ai_fails_then_resumes(client, auth, db, background_db, monkeypatch):
    monkeypatch.setattr(textbooks, "get_llm", lambda: None)
    pid = make_project(client, auth)
    book = upload(client, auth, pid, scanned_pdf(2)).json()
    got = client.get(f"/api/projects/{pid}/textbooks", headers=auth).json()[0]
    assert got["status"] == "failed" and "AI 판독" in got["error"]

    monkeypatch.setattr(textbooks, "get_llm", lambda: FakeLLM(InfoResult=[info_result(toc=[])]))
    r = client.post(f"/api/textbooks/{book['id']}/retry", headers=auth)
    assert r.status_code == 202, r.text
    got = client.get(f"/api/projects/{pid}/textbooks", headers=auth).json()[0]
    assert got["status"] == "ready" and got["pages_done"] == 2


def test_rejects_bad_uploads_and_leaves_no_files(client, auth, monkeypatch, tmp_path):
    pid = make_project(client, auth)
    assert upload(client, auth, pid, text_pdf(TEXT_PAGES), rights="false").status_code == 422
    assert "PDF" in upload(client, auth, pid, b"hello world" * 20, name="책.pdf").json()["detail"]
    assert upload(client, auth, pid, b"%PDF", name="책.png").status_code == 422
    monkeypatch.setattr(textbooks, "MAX_BYTES", 1000)
    r = upload(client, auth, pid, text_pdf(TEXT_PAGES))
    assert r.status_code == 422 and "MB" in r.json()["detail"]
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


def test_only_owner_sees_and_deletes(client, auth, new_user, background_db, tmp_path):
    pid = make_project(client, auth)
    book = upload(client, auth, pid, text_pdf(TEXT_PAGES)).json()
    other = new_user()
    assert client.get(f"/api/projects/{pid}/textbooks", headers=other).status_code == 404
    assert client.get(f"/api/textbooks/{book['id']}/cover", headers=other).status_code == 404
    assert client.delete(f"/api/textbooks/{book['id']}", headers=other).status_code == 404
    assert client.delete(f"/api/textbooks/{book['id']}", headers=auth).status_code == 204
    assert client.get(f"/api/projects/{pid}/textbooks", headers=auth).json() == []
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


def test_claim_only_new_or_stale(db, client, auth, background_db):
    pid = make_project(client, auth)
    book = upload(client, auth, pid, text_pdf(TEXT_PAGES)).json()
    row = db.get(m.Textbook, book["id"])
    row.status, row.heartbeat_at = "reading", datetime.now(timezone.utc)
    db.commit()
    assert not textbooks.claim(db, row.id)  # 다른 서버가 처리 중
    row.heartbeat_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    db.commit()
    assert textbooks.claim(db, row.id)  # 멈춘 것 → 이어받음


# ---------- 검색 · 다른 기능에서 쓰기 ----------
def test_search_keyword_fallback_is_owner_scoped(client, auth, new_user, db, background_db):
    pid = make_project(client, auth)
    upload(client, auth, pid, text_pdf(TEXT_PAGES))
    project = db.get(m.Project, pid)
    owner = db.get(m.User, project.user_id)
    new_user()
    books = textbooks.ready_books(db, owner, project)
    hits = textbooks.search(db, owner, books, "Momentum conserved")
    assert hits and hits[0].cite.startswith("p.10")
    stranger = db.scalar(select(m.User).where(m.User.id != owner.id).order_by(m.User.created_at.desc()))
    assert textbooks.search(db, stranger, books, "Momentum") == []
    assert "[교재 p.10" in textbooks.context_for(db, owner, project, "Impulse momentum")


def test_summary_note_retries_after_verifier_issue(client, auth, db, background_db, monkeypatch):
    pid = make_project(client, auth)
    upload(client, auth, pid, text_pdf(TEXT_PAGES))
    section = textbook_notes.Section(title="운동량", summary="운동량은 보존된다", key_points=["외력 0"],
                                     formulas=[textbook_notes.Formula(name="운동량", latex="$p=mv$", meaning="p 운동량",
                                                                      conditions="항상", page="p.101")],
                                     exam_links=[], pages=["p.101"])
    note = textbook_notes.SummaryNote(title="기출 공식 요약", overview="역학 위주", sections=[section],
                                      must_memorize=["$p=mv$"], pitfalls=["부호"])
    llm = FakeLLM(SummaryNote=[note, note], SummaryVerdict=[
        textbook_notes.SummaryVerdict(issues=[textbook_notes.Issue(target="S1.F1", problem="조건 빠짐")]),
        textbook_notes.SummaryVerdict(issues=[])])
    monkeypatch.setattr("education.api.routers.textbooks.get_llm", lambda: llm)
    assert client.get(f"/api/projects/{pid}/summary-note", headers=auth).json() is None

    r = client.post(f"/api/projects/{pid}/summary-note", headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["content"]["sections"][0]["formulas"][0]["latex"] == "$p=mv$"
    second_prompt = [c[2] for c in llm.calls if c[0] == "SummaryNote"][1]
    assert "S1.F1: 조건 빠짐" in second_prompt and "[지난 초안]" in second_prompt and "[교재 p.10" in second_prompt
    assert client.get(f"/api/projects/{pid}/summary-note", headers=auth).json()["content"]["title"] == "기출 공식 요약"


def summary_draft(**kw):
    F, S = textbook_notes.Formula, textbook_notes.Section
    f = [F(name=n, latex=f"${n}$", meaning="", conditions="", page=pg) for n, pg in (("a", "p.101"), ("b", "p.999"))]
    sec = [S(title=t, summary="", key_points=["k"], formulas=[x.model_copy() for x in f], exam_links=[], pages=["p.101", "p.999"])
           for t in ("하나", "둘")]
    return textbook_notes.SummaryNote(**{"title": "t", "overview": "o", "sections": sec, "must_memorize": ["m1", "m2"], "pitfalls": []} | kw)


def verdict(*targets):
    return textbook_notes.SummaryVerdict(issues=[textbook_notes.Issue(target=t, problem="틀림") for t in targets])


def test_summary_note_drops_only_flagged_items(client, auth, db, background_db, monkeypatch):
    """두 번 검증해도 지적이 남으면 노트를 버리지 않고 그 항목만 뺀다. 발췌에 없는 쪽 번호는 지운다."""
    pid = make_project(client, auth)
    upload(client, auth, pid, text_pdf(TEXT_PAGES))
    monkeypatch.setattr("education.services.textbooks.search", lambda *a, **k: [textbooks.Hit(uuid.uuid4(), 1, "101", "글")])
    llm = FakeLLM(SummaryNote=[summary_draft(), summary_draft()], SummaryVerdict=[verdict("S1.F2"), verdict("S1.F1", "M2")])
    monkeypatch.setattr("education.api.routers.textbooks.get_llm", lambda: llm)
    r = client.post(f"/api/projects/{pid}/summary-note", headers=auth)
    assert r.status_code == 200, r.text
    c = r.json()["content"]
    assert [f["name"] for f in c["sections"][0]["formulas"]] == ["b"] and len(c["sections"][1]["formulas"]) == 2
    assert c["must_memorize"] == ["m1"] and c["removed"] == 2
    assert c["sections"][0]["pages"] == ["p.101"] and c["sections"][0]["formulas"][0]["page"] is None


def test_summary_prune_targets():
    d = summary_draft()
    out, n = textbook_notes.prune(d, verdict("S1", "S2.K1", "O", "O").issues)
    assert [s.title for s in out.sections] == ["둘"] and out.sections[0].key_points == [] and out.overview == "" and n == 3
    assert len(d.sections) == 2  # 원본은 그대로
    assert textbook_notes.prune(d, verdict("어딘가").issues) is None  # 어디인지 모르는 지적은 무시하지 않는다
    assert textbook_notes.prune(d, verdict("S1.F9").issues) is None
    assert textbook_notes.prune(d, verdict("S1", "S2").issues) is None


def test_summary_note_needs_ready_textbook(client, auth, monkeypatch):
    monkeypatch.setattr("education.api.routers.textbooks.get_llm", lambda: FakeLLM())
    pid = make_project(client, auth)
    r = client.post(f"/api/projects/{pid}/summary-note", headers=auth)
    assert r.status_code == 422 and "교재" in r.json()["detail"]


def test_ocr_falls_back_to_generate_model(client, auth, db, background_db, monkeypatch):
    class NoVision(FakeLLM):
        def structured(self, *, model, **kw):
            if kw["schema"] is OcrResult and model == "gpt-6-luna":
                from education.services.llm import LLMError
                raise LLMError("이미지를 받지 않는 모델")
            return super().structured(model=model, **kw)

    llm = NoVision(InfoResult=[info_result(toc=[])])
    monkeypatch.setattr(textbooks, "get_llm", lambda: llm)
    pid = make_project(client, auth)
    upload(client, auth, pid, scanned_pdf(2))
    got = client.get(f"/api/projects/{pid}/textbooks", headers=auth).json()[0]
    assert got["status"] == "ready" and got["ocr_pages"] == 2
    assert {c[1] for c in llm.calls if c[0] == "OcrResult"} == {get_settings().openai_model_generate}  # 판독 모델이 실패하면 생성 모델로


def test_pdf_bookmarks_become_toc_and_control_chars_are_removed(client, auth, db, background_db):
    """실제 교재(Halliday)처럼 책갈피가 있는 PDF — 예전에는 pypdfium2 5.x 책갈피 API 를 잘못 불러 '읽다가 멈췄어요' 로 실패했다."""
    pid = make_project(client, auth)
    pages = [p + "\n\x00\x07" for p in TEXT_PAGES]
    upload(client, auth, pid, text_pdf(pages, outline=[("Chapter 9 Momentum", 0), ("Chapter 10 Rotation", 2)]))
    got = client.get(f"/api/projects/{pid}/textbooks", headers=auth).json()[0]
    assert got["status"] == "ready", got["error"]
    assert got["toc"] == [{"title": "Chapter 9 Momentum", "page": 1, "level": 1}, {"title": "Chapter 10 Rotation", "page": 3, "level": 1}]
    assert "\x00" not in textbooks.clean("a\x00b\x07c\r\nd") and textbooks.clean("a\x00b\r\nd") == "ab\nd"


def test_failed_after_reading_resumes_from_indexing(client, auth, db, background_db, monkeypatch):
    """쪽은 다 읽고 서지·목차 단계에서 멈춘 교재 — '이어서 읽기' 는 쪽을 다시 읽지 않고 그 단계부터."""
    pid = make_project(client, auth)
    real = textbooks._read_info
    monkeypatch.setattr(textbooks, "_read_info", lambda db, book, llm: (_ for _ in ()).throw(RuntimeError("boom")))
    book = upload(client, auth, pid, text_pdf(TEXT_PAGES)).json()
    got = client.get(f"/api/projects/{pid}/textbooks", headers=auth).json()[0]
    assert got["status"] == "failed" and got["pages_done"] == 3
    monkeypatch.setattr(textbooks, "_read_info", real)
    r = client.post(f"/api/textbooks/{book['id']}/retry", headers=auth)
    assert r.status_code == 202 and r.json()["status"] == "indexing"
    assert client.get(f"/api/projects/{pid}/textbooks", headers=auth).json()[0]["status"] == "ready"
