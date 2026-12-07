"""기출 업로드 → AI 분석 → 기출 기반 생성, 주관식, 사용자별 공개 범위, 화면 동기화."""

import io
import threading
from contextlib import nullcontext

import pytest
from pypdf import PdfWriter
from sqlalchemy import select

from education.api.routers import projects as projects_router
from education.db import models as m
from education.db.session import session_factory
from education.services import materials
from education.services.generator import GeneratedProblem, GeneratedShort, ShortVerdict, Verdict
from education.services.llm import LLMResult, Usage
from education.services.materials import Extraction, ExtractedProblem

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


class QueueLLM:
    """스키마별로 정해 둔 응답을 차례로 돌려주는 가짜 LLM."""

    def __init__(self, **queues):
        self.queues = {k: list(v) for k, v in queues.items()}
        self.lock = threading.Lock()
        self.files_seen = []

    def structured(self, *, model, effort, instructions, prompt, schema, max_output_tokens=16000, files=None):
        with self.lock:
            self.files_seen.append(files)
            item = self.queues[schema.__name__].pop(0)
        return LLMResult(data=item, usage=Usage(model="gpt-6.1-sol", input_tokens=100, output_tokens=100))


def extracted(**kw):
    base = dict(number=1, stem="$\\log_2 32$의 값은?", choices=["3", "4", "5", "6", "7"], answer="3",
                concept_id="math.math1.exp_log.log_properties", difficulty=2, needs_figure=False)
    return ExtractedProblem(**{**base, **kw})


@pytest.fixture(autouse=True)
def tmp_uploads(monkeypatch, tmp_path):
    """업로드 파일은 임시 폴더에 (프로젝트 폴더를 더럽히지 않게)."""
    monkeypatch.setattr(materials, "UPLOAD_DIR", tmp_path)


@pytest.fixture
def background_db(db):
    """업로드 후 백그라운드 분석도 테스트 DB 세션을 쓰게 한다."""
    from education.api.main import app
    app.dependency_overrides[session_factory] = lambda: (lambda: nullcontext(db))
    yield
    app.dependency_overrides.pop(session_factory, None)


def make_project(client, auth, **kw):
    body = {"name": "수학I 기말", "subject_id": "math.math1", "question_type": "multiple_choice", **kw}
    r = client.post("/api/projects", json=body, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def upload(client, auth, pid, data=PNG, ctype="image/png", rights="true"):
    return client.post(f"/api/projects/{pid}/materials", headers=auth,
                       files={"file": ("시험지.png", data, ctype)}, data={"rights_confirmed": rights})


@pytest.fixture
def uploaded(client, auth, monkeypatch, background_db):
    """정답 있는 문제 1개 + 정답 없는 문제 1개 + 그림 필요 문제 1개를 뽑아 낸 업로드."""
    llm = QueueLLM(Extraction=[Extraction(problems=[
        extracted(),
        extracted(number=2, stem="$\\log_3 81$의 값은?", answer=None),
        extracted(number=3, stem="그래프를 보고 답하시오 [그림: 로그함수]", needs_figure=True),
    ])])
    monkeypatch.setattr(materials, "get_llm", lambda: llm)
    pid = make_project(client, auth)
    r = upload(client, auth, pid)
    assert r.status_code == 201, r.text
    return pid, r.json()["id"], llm


# ---------- 프로젝트 설정 ----------
def test_project_question_type(client, auth):
    pid = make_project(client, auth, question_type="short_answer")
    assert client.get(f"/api/projects/{pid}", headers=auth).json()["project"]["question_type"] == "short_answer"
    bad = client.post("/api/projects", json={"name": "x", "subject_id": "math.math1", "question_type": "oral"}, headers=auth)
    assert bad.status_code == 422


# ---------- 업로드 검증 ----------
def test_upload_requires_rights_and_valid_file(client, auth, background_db):
    pid = make_project(client, auth)
    assert upload(client, auth, pid, rights="false").status_code == 422
    assert "PDF 또는 사진" in upload(client, auth, pid, data=b"hi", ctype="text/plain").json()["detail"]
    writer = PdfWriter()
    for _ in range(31):
        writer.add_blank_page(width=100, height=100)
    buf = io.BytesIO()
    writer.write(buf)
    assert "30쪽" in upload(client, auth, pid, data=buf.getvalue(), ctype="application/pdf").json()["detail"]


def test_upload_without_ai_marks_failed(client, auth, monkeypatch, background_db):
    monkeypatch.setattr(materials, "get_llm", lambda: None)
    pid = make_project(client, auth)
    upload(client, auth, pid)
    m_ = client.get(f"/api/projects/{pid}/materials", headers=auth).json()[0]
    assert m_["status"] == "failed" and "AI" in m_["error"]


# ---------- 분석 결과 ----------
def test_extraction_creates_private_past_problems(client, auth, uploaded, new_user, db):
    pid, material_id, llm = uploaded
    assert llm.files_seen[0][0].mime == "image/png"  # 파일이 AI 로 전달됨
    mat = client.get(f"/api/projects/{pid}/materials", headers=auth).json()[0]
    assert mat["status"] == "ready" and mat["problem_count"] == 3

    past = client.get(f"/api/projects/{pid}/past-problems", headers=auth).json()
    assert [(p["number"], p["has_answer"], p["needs_figure"]) for p in past] == [(1, True, False), (2, False, False), (3, True, True)]
    assert all("answer" not in p for p in past)

    servable, no_answer, figure = (p["id"] for p in past)
    assert client.post("/api/attempts", json={"problem_id": servable, "answer": "3"}, headers=auth).json()["correct"]
    assert client.post("/api/attempts", json={"problem_id": no_answer, "answer": "4"}, headers=auth).status_code == 404

    # 다른 사용자에게는 존재하지 않는 것처럼
    other = new_user()
    assert client.get(f"/api/problems/{servable}", headers=other).status_code == 404
    assert client.post("/api/attempts", json={"problem_id": servable, "answer": "3"}, headers=other).status_code == 404
    assert client.put(f"/api/saved/{servable}", headers=other).status_code == 404
    assert servable not in {p["id"] for p in client.get("/api/sync", headers=other).json()["problems"]}


def test_delete_material_removes_file_and_past_problems(client, auth, uploaded, db):
    pid, material_id, _ = uploaded
    path = materials.UPLOAD_DIR / db.get(m.Material, material_id).storage_path
    assert path.exists()
    assert client.delete(f"/api/materials/{material_id}", headers=auth).status_code == 204
    assert not path.exists()
    assert client.get(f"/api/projects/{pid}/past-problems", headers=auth).json() == []


# ---------- 기출 기반 생성 ----------
def gen_mc(stem="새 문제"):
    return GeneratedProblem(stem=stem, choices=["1", "2", "3", "4", "5"], answer="2", solution="풀이", traps=[])


def test_generate_from_past_uses_exemplars_and_level(client, auth, uploaded, monkeypatch, new_user, db):
    pid, _, _ = uploaded
    llm = QueueLLM(GeneratedProblem=[gen_mc("A"), gen_mc("B")],
                   Verdict=[Verdict(answer="2", work="", well_posed=True, issues=[])] * 2)
    monkeypatch.setattr(projects_router, "get_llm", lambda: llm)
    r = client.post(f"/api/projects/{pid}/generate", json={"level": "harder", "count": 2}, headers=auth)
    assert r.status_code == 201, r.text
    s = r.json()
    assert s["project_id"] == pid and "어렵게" in s["title"]
    problems = s["messages"][1]["problems"]
    assert len(problems) == 2
    row = db.get(m.Problem, problems[0]["id"])
    assert row.difficulty == 3  # 기출 난이도 2 → 어렵게 +1
    assert row.owner_user_id is not None  # 기출 기반 문제는 올린 사람만
    assert len(row.generation_meta["exemplar_ids"]) == 3
    other = new_user()
    assert client.get(f"/api/problems/{row.id}", headers=other).status_code == 404


def test_non_integer_answer_becomes_text(client, auth, monkeypatch, background_db, db):
    ext = QueueLLM(Extraction=[Extraction(problems=[extracted(choices=[], answer="\\sqrt{2}"), extracted(number=2, choices=[], answer="12")])])
    monkeypatch.setattr(materials, "get_llm", lambda: ext)
    pid = make_project(client, auth)
    mid = upload(client, auth, pid).json()["id"]
    rows = db.scalars(select(m.Problem).where(m.Problem.material_id == __import__("uuid").UUID(mid)))
    assert {(p.problem_type, p.answer) for p in rows} == {("short_answer", "12"), ("text", "\\sqrt{2}")}


def test_generate_follows_past_format(client, auth, monkeypatch, background_db, db):
    """5지선다 코스에 4지선다 기출(편입 등)을 올리면 기출대로 4지선다를 만든다. 다 떨어지면 이유를 알려 준다."""
    four = ["1", "2", "3", "4"]
    ext = QueueLLM(Extraction=[Extraction(problems=[extracted(choices=four), extracted(number=2, choices=four)])])
    monkeypatch.setattr(materials, "get_llm", lambda: ext)
    pid = make_project(client, auth, question_type="auto")  # 수학I 은 5지선다·단답형 코스
    upload(client, auth, pid)
    past = {p.problem_type: p for p in db.scalars(select(m.Problem).where(m.Problem.material_id.is_not(None)))}
    assert len(past["multiple_choice"].choices) == 4 and past["multiple_choice"].answer == "3"  # 4지선다도 객관식
    gen4 =GeneratedProblem(stem="새 문제", choices=four, answer="2", solution="풀이", traps=[])
    llm = QueueLLM(GeneratedProblem=[gen4, gen4], Verdict=[Verdict(answer="2", work="", well_posed=True, issues=[])] * 2)
    monkeypatch.setattr(projects_router, "get_llm", lambda: llm)
    s = client.post(f"/api/projects/{pid}/generate", json={"count": 2}, headers=auth).json()
    assert [len(p["choices"]) for p in s["messages"][1]["problems"]] == [4, 4]  # 단답형 없이 기출 형식대로

    bad = QueueLLM(GeneratedProblem=[gen4] * 3, Verdict=[Verdict(answer="3", work="", well_posed=True, issues=[])] * 3)
    monkeypatch.setattr(projects_router, "get_llm", lambda: bad)
    r = client.post(f"/api/projects/{pid}/generate", json={"count": 1}, headers=auth)
    assert r.status_code == 502 and "정답 불일치" in r.json()["detail"]


def test_generate_without_ai(client, auth, monkeypatch):
    monkeypatch.setattr(projects_router, "get_llm", lambda: None)
    pid = make_project(client, auth)
    assert client.post(f"/api/projects/{pid}/generate", json={}, headers=auth).status_code == 503


def test_short_answer_project(client, auth, monkeypatch):
    pid = make_project(client, auth, question_type="short_answer")
    llm = QueueLLM(GeneratedShort=[GeneratedShort(stem="$2^3 - 1$의 값은?", answer=7, solution="8 - 1 = 7", traps=[])],
                   ShortVerdict=[ShortVerdict(answer=7, work="", well_posed=True, issues=[])])
    monkeypatch.setattr(projects_router, "get_llm", lambda: llm)
    s = client.post(f"/api/projects/{pid}/generate", json={"count": 1}, headers=auth).json()
    p = s["messages"][1]["problems"][0]
    assert p["problem_type"] == "short_answer" and p["choices"] is None
    r = client.post("/api/attempts", json={"problem_id": p["id"], "answer": " 007 "}, headers=auth).json()
    assert r["correct"] is True and r["answer"] == "7"


# ---------- 화면 동기화 ----------
def test_sync_shape_and_answer_reveal(client, auth):
    data = client.get("/api/sync", headers=auth).json()
    assert set(data) >= {"user", "projects", "sessions", "attempts", "wrongNotes", "cards", "savedProblemIds", "problems"}
    log = next(p for p in data["problems"] if p["id"] == "pb_log")
    assert log["answer"] is None and log["solution"] is None  # 안 푼 문제는 정답 숨김
    client.post("/api/attempts", json={"problem_id": "pb_log", "answer": "1"}, headers=auth)
    data = client.get("/api/sync", headers=auth).json()
    log = next(p for p in data["problems"] if p["id"] == "pb_log")
    assert log["answer"] == "3" and data["attempts"][0]["correct"] is False
    assert isinstance(data["attempts"][0]["at"], int)  # epoch 밀리초


def test_failed_material_can_be_read_again(client, auth, db, monkeypatch, background_db):
    """읽지 못한 자료(AI 실패 · 서버 재시작으로 멈춤)는 올린 파일 그대로 '다시 읽기'."""
    from datetime import datetime, timedelta, timezone

    from education.services.llm import LLMError

    class Broken:
        def structured(self, **kw):
            raise LLMError("잠시 오류")

    monkeypatch.setattr(materials, "get_llm", lambda: Broken())
    pid = make_project(client, auth)
    mid = upload(client, auth, pid).json()["id"]
    got = next(x for x in client.get(f"/api/projects/{pid}/materials", headers=auth).json() if x["id"] == mid)
    assert got["status"] == "failed"
    row = db.get(m.Material, mid)

    llm = QueueLLM(Extraction=[Extraction(problems=[extracted()])])
    monkeypatch.setattr(materials, "get_llm", lambda: llm)
    monkeypatch.setattr(projects_router, "get_llm", lambda: llm)
    r = client.post(f"/api/materials/{mid}/retry", headers=auth)
    assert r.status_code == 202, r.text
    got = next(x for x in client.get(f"/api/projects/{pid}/materials", headers=auth).json() if x["id"] == mid)
    assert got["status"] == "ready" and got["problem_count"] == 1 and got["error"] is None
    assert client.post(f"/api/materials/{mid}/retry", headers=auth).status_code == 409  # 이미 읽은 자료

    # 오래전에 올렸어도 다시 시작한 때를 기준으로 멈춤을 판단한다 (바로 '멈췄어요' 로 돌아가지 않게)
    row.created_at = datetime.now(timezone.utc) - timedelta(days=3)
    row.status, row.extract_started_at = "extracting", datetime.now(timezone.utc)
    db.commit()
    from education.services import jobs
    assert jobs.heal(db, row) is False and row.status == "extracting"
    row.extract_started_at = datetime.now(timezone.utc) - timedelta(hours=1)
    assert jobs.heal(db, row) is True and row.status == "failed"


def test_retry_needs_owner_and_original_file(client, auth, new_user, db, monkeypatch, background_db, tmp_path):
    monkeypatch.setattr(materials, "get_llm", lambda: None)
    pid = make_project(client, auth)
    mid = upload(client, auth, pid).json()["id"]
    assert client.post(f"/api/materials/{mid}/retry", headers=new_user()).status_code == 404
    (materials.UPLOAD_DIR / db.get(m.Material, mid).storage_path).unlink()
    assert client.post(f"/api/materials/{mid}/retry", headers=auth).status_code == 410
