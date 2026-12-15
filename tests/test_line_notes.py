"""줄노트 — QR 로 연 기기에서 쓴 풀이의 줄별 첨삭 (가짜 LLM, 실제 API 를 부르지 않음)."""

from datetime import datetime, timedelta, timezone
from io import BytesIO

import pytest
from PIL import Image
from sqlalchemy import select
from test_review import FakeLLM, png_data_url

from education import security
from education.ai.math_check import MathCheck
from education.api.routers import line_notes as router
from education.db import models as m
from education.services import line_notes, materials
from education.services.line_notes import HIDE_ANSWER, NoteReview, NoteStep, tidy
from education.services.llm import Attachment, LLMError, Usage

PID = "pb_subst"


def step(a, b, result="correct", **kw):
    return NoteStep(**{**dict(row_from=a, row_to=b, step=f"줄 {a}", thinking="치환", result=result, comment="-", guide="", fix=""), **kw})


def note_review(**kw):
    base = dict(verdict="partial", summary="치환은 맞았어요", solution_path=["$e-1$"],
                steps=[step(3, 4, "wrong", guide="아래끝은?", fix="$e^1-e^0=e-1$"), step(1, 2), step(5, 5, "carried", fix="$e-1$")])
    return NoteReview(**{**base, **kw})


@pytest.fixture(autouse=True)
def uploads(monkeypatch, tmp_path):
    monkeypatch.setattr(materials, "UPLOAD_DIR", tmp_path)


def use(monkeypatch, result):
    llm = FakeLLM(result)
    monkeypatch.setattr(router, "get_llm", lambda: llm)
    return llm


def opened(client, auth):
    r = client.post(f"/api/problems/{PID}/line-note", headers=auth)
    assert r.status_code == 200, r.text
    return r.json(), {"X-Note-Ticket": r.json()["url"].split("#")[1]}


def send(client, ticket, **kw):
    return client.post("/api/line-note/review", json={"image": png_data_url(), "rows": 12, **kw}, headers=ticket)


def test_tidy_orders_top_down_and_keeps_rows_inside():
    out = tidy(note_review(verdict="correct", steps=[step(9, 40), step(6, 4, "wrong"), step(0, 5)]), 12, True)
    assert [(s["row_from"], s["row_to"]) for s in out["steps"]] == [(1, 3), (4, 6), (9, 12)]
    assert out["first_error"] == 2 and out["verdict"] == "partial"  # 틀린 단계가 있으면 '모두 맞음'일 수 없다


def test_qr_flow_marks_steps(client, auth, db, monkeypatch):
    llm = use(monkeypatch, note_review())
    body, ticket = opened(client, auth)
    assert body["qr_svg"].startswith("<svg") and body["note"]["opened_at"] is None
    nid = body["note"]["id"]

    phone = client.get("/api/line-note", headers=ticket)  # 로그인 없이 티켓만으로
    assert phone.status_code == 200 and phone.json()["stem"]
    assert client.get(f"/api/line-notes/{nid}", headers=auth).json()["opened_at"]  # 컴퓨터 화면에 '연결됨'
    assert client.get(f"/api/line-notes/{nid}/image", headers=auth).status_code == 404

    r = send(client, ticket)
    assert r.status_code == 200, r.text
    rv = r.json()["review"]
    assert [s["result"] for s in rv["steps"]] == ["correct", "wrong", "carried"] and rv["first_error"] == 2
    assert HIDE_ANSWER in llm.calls[0]["instructions"] and rv["solution_path"] == []  # 아직 답을 안 낸 문제
    assert llm.calls[0]["files"][0].mime == "image/png"
    assert client.get(f"/api/line-notes/{nid}", headers=auth).json()["review"] == rv
    img = client.get(f"/api/line-notes/{nid}/image", headers=auth)
    assert img.status_code == 200 and img.content.startswith(b"\x89PNG")

    client.post("/api/attempts", json={"problem_id": PID, "answer": "2"}, headers=auth)
    assert send(client, ticket).json()["review"]["solution_path"] == ["$e-1$"]
    assert HIDE_ANSWER not in llm.calls[1]["instructions"]
    again, _ = opened(client, auth)  # 다시 열면 쓰던 노트
    assert again["note"]["id"] == nid and again["note"]["review"]["first_error"] == 2
    assert db.scalar(select(m.LLMCall.purpose).where(m.LLMCall.problem_id == PID)) == "line_note"


def test_ticket_opens_only_its_note(client, auth, new_user, db):
    body, ticket = opened(client, auth)
    nid = body["note"]["id"]
    other = new_user()
    assert client.get(f"/api/line-notes/{nid}", headers=other).status_code == 404
    assert client.get(f"/api/line-notes/{nid}/image", headers=other).status_code == 404
    token = ticket["X-Note-Ticket"]
    assert client.get("/api/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401  # 로그인 토큰으로는 못 쓴다
    login = auth["Authorization"].removeprefix("Bearer ")
    expired = security.create_ticket("note", {"nid": nid}, timedelta(seconds=-5))
    for bad in (None, "x", login, expired):
        assert client.get("/api/line-note", headers={"X-Note-Ticket": bad} if bad else {}).status_code == 401
    db.get(m.User, db.get(m.SolutionNote, nid).user_id).suspended_at = datetime.now(timezone.utc)
    db.flush()
    assert client.get("/api/line-note", headers=ticket).status_code == 401


def test_errors_busy_and_daily_limit(client, auth, db, monkeypatch):
    use(monkeypatch, LLMError("timeout"))
    body, ticket = opened(client, auth)
    assert client.post("/api/problems/nope/line-note", headers=auth).status_code == 404
    assert send(client, ticket, image="data:image/png;base64,AAAA").status_code == 422
    assert send(client, ticket, rows=0).status_code == 422
    assert send(client, ticket).status_code == 502
    note = db.get(m.SolutionNote, body["note"]["id"])
    assert note.status == "failed" and note.error

    use(monkeypatch, note_review())
    note.status, note.submitted_at = "reviewing", datetime.now(timezone.utc)
    db.commit()
    assert send(client, ticket).status_code == 409
    note.submitted_at -= line_notes.STALE * 2  # 서버 재시작으로 멈춘 확인은 다시 보낼 수 있다
    db.commit()
    assert client.get("/api/line-note", headers=ticket).json()["status"] == "failed"
    assert send(client, ticket).status_code == 200
    monkeypatch.setattr(line_notes, "DAILY_REVIEWS", 1)
    assert send(client, ticket).status_code == 429


def test_wrong_fix_is_regraded_once(client, auth, monkeypatch):
    """계산 도구가 '바른 계산'이 틀렸다고 하면 이유를 알려 주고 한 번 다시 첨삭한다."""
    llm = use(monkeypatch, note_review())
    _, ticket = opened(client, auth)
    agrees = iter([False, True])
    monkeypatch.setattr(line_notes.math_check, "enabled", lambda d: True)
    monkeypatch.setattr(line_notes.math_check, "check", lambda q, a: (
        MathCheck(checkable=True, computed="", agrees=next(agrees), reason="값이 달라요"), Usage(model="gpt-6.2-sol"), []))
    assert send(client, ticket).json()["review"]["checked"] is True
    assert len(llm.calls) == 2 and "값이 달라요" in llm.calls[1]["prompt"]

    def broken(q, a):
        raise LLMError("x")
    monkeypatch.setattr(line_notes.math_check, "check", broken)
    assert send(client, ticket).json()["review"]["checked"] is None  # 검산이 안 돼도 첨삭은 나온다


def test_typed_solution_is_reviewed_by_line(client, auth, monkeypatch):
    llm = use(monkeypatch, note_review())
    body, ticket = opened(client, auth)
    send(client, ticket)
    r = client.post("/api/line-note/review", json={"text": "t = x²\ndt = 2x dx\n\n∫e^t dt = e\n\n"}, headers=ticket)
    assert r.status_code == 200, r.text
    assert r.json()["rows"] == 4 and r.json()["text"].startswith("t = x²")
    assert "L2: dt = 2x dx" in llm.calls[1]["prompt"] and llm.calls[1]["files"] is None
    assert max(s["row_to"] for s in r.json()["review"]["steps"]) == 4  # 글의 줄 수 안으로
    assert send(client, ticket).json()["text"] is None  # 다시 손으로 쓴 것을 내면 그림이 기준
    for bad in ({}, {"text": "  "}, {"text": "a", "image": png_data_url(), "rows": 4}, {"text": "a\n" * 61 + "b"}, {"image": png_data_url()}):
        assert client.post("/api/line-note/review", json=bad, headers=ticket).status_code == 422


def test_long_note_is_split_with_one_row_overlap():
    buf = BytesIO()
    Image.new("RGB", (100, 400), "white").save(buf, "PNG")  # 한 줄 10px, 40줄
    img = Attachment(data=buf.getvalue(), mime="image/png")
    heights = [Image.open(BytesIO(f.data)).height for f in line_notes.pages(img, 40)]
    assert heights == [160, 160, 100]  # L1~16, L16~31, L31~40
    assert line_notes.pages(img, 16) == [img]
