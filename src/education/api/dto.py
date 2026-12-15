"""API 요청·응답 모델.

문제 정답(answer)과 해설(solution)은 학생이 답을 제출한 뒤에만 내려보낸다.
아직 안 푼 문제는 ProblemOut 으로만 보여 주므로 개발자 도구로도 정답을 볼 수 없다.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from uuid import UUID

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, computed_field, field_validator, model_validator

from education.schemas import ConceptLevel, ErrorType


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---------- 인증 · 사용자 ----------
def _must_agree(v: bool) -> bool:
    if not v:
        raise ValueError("필수 항목에 동의해야 가입할 수 있어요")
    return v


RequiredAgree = Annotated[bool, AfterValidator(_must_agree)]


def _strong(v: str) -> str:
    if not (re.search(r"[A-Za-z]", v) and re.search(r"\d", v)):
        raise ValueError("비밀번호는 영문과 숫자를 함께 써야 해요")
    return v


Password = Annotated[str, Field(min_length=8, max_length=128), AfterValidator(_strong)]


class ForgotIn(BaseModel):
    email: EmailStr


class ResetIn(BaseModel):
    token: str = Field(max_length=2000)
    password: Password


class SignupIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    email: EmailStr
    password: Password
    over_14: RequiredAgree  # 만 14세 이상
    agreed_terms: RequiredAgree  # 이용약관 + 개인정보 수집·이용
    agreed_marketing: bool = False


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class UserOut(Out):
    id: UUID
    email: str
    name: str
    daily_goal: int
    birth_date: date | None = None
    school: str | None = None
    major: str | None = None
    address: str | None = None
    avatar_type: str = "initial"
    avatar_preset: str | None = None
    avatar_version: int = 0

    @computed_field
    @property
    def avatar_url(self) -> str | None:
        return f"/api/users/{self.id}/avatar?v={self.avatar_version}" if self.avatar_type == "photo" else None


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class TicketIn(BaseModel):
    ticket: str


class SocialLinkIn(BaseModel):
    """간편 로그인을 이미 있는 이메일 계정에 연결 — 그 계정의 비밀번호로 본인임을 확인한다."""
    link_token: str
    password: str


class ConnectionOut(Out):
    provider: str
    email: str | None
    created_at: datetime


class ConnectionsOut(BaseModel):
    """계정 설정의 '로그인 방법'. 마지막 남은 방법은 해제할 수 없다."""
    has_password: bool
    accounts: list[ConnectionOut]
    available: dict[str, bool]  # 서버에 키가 설정된 간편 로그인


class LinkStartOut(BaseModel):
    url: str  # 이 주소로 이동하면 제공자 로그인 화면이 열린다


class PasswordIn(BaseModel):
    """비밀번호 만들기(간편 로그인으로만 가입한 경우) 또는 바꾸기(현재 비밀번호 필요)."""
    current_password: str | None = None
    new_password: Password


class SocialSignupIn(BaseModel):
    """간편 로그인으로 처음 온 사용자의 약관 동의. 이메일을 못 받은 경우(카카오 이메일 미동의)에만 email 을 입력받는다."""
    signup_token: str
    email: EmailStr | None = None
    over_14: RequiredAgree
    agreed_terms: RequiredAgree
    agreed_marketing: bool = False


class AccountDeleteIn(BaseModel):
    """회원 탈퇴 — 실수로 누르지 않도록 내 이메일을 그대로 입력받는다."""
    confirm_email: str


class UserPatch(BaseModel):
    """보낸 필드만 바꾼다. 학교·전공·주소·생년월일은 빈 값("" 또는 null)을 보내면 지운다."""
    name: str | None = Field(default=None, min_length=1, max_length=40)
    daily_goal: int | None = Field(default=None, ge=1, le=200)
    birth_date: date | None = None
    school: str | None = Field(default=None, max_length=80)
    major: str | None = Field(default=None, max_length=80)
    address: str | None = Field(default=None, max_length=200)
    avatar: str | None = Field(default=None, description="initial 또는 Eureka 캐릭터 이름 (사진은 POST /me/avatar)")

    @field_validator("birth_date")
    @classmethod
    def _birth(cls, v: date | None) -> date | None:
        if v and not (date(1900, 1, 1) <= v <= date.today()):
            raise ValueError("생년월일을 확인해 주세요")
        return v


# ---------- 개념 · 문제 ----------
class ConceptOut(Out):
    id: str
    name: str
    domain: str
    level: ConceptLevel
    parent_id: str | None
    prerequisites: list[str]
    course_id: str
    position: int


class CourseOut(Out):
    """코스 — 시험·과목·교재·범위. id 는 개념 트리 뿌리 개념 id 와 같다 (프로젝트의 subject_id)."""
    id: str
    title: str
    exam: str
    category: str
    domain: str
    level: str
    curriculum: str
    textbook: str
    textbook_isbn: str | None = None
    language: str
    aliases: list[str]
    choice_count: int = 5
    formats: list[str] = []
    source: Literal["template", "user"]
    units: int = 0
    concepts: int = 0
    mine: bool = False


class CourseDetail(BaseModel):
    course: CourseOut
    concepts: list[ConceptOut]  # 뿌리·단원·개념 (순서대로)


class CourseIn(BaseModel):
    """출제 범위로 새 코스 만들기 — AI 가 단원·개념 트리로 정리한다."""
    title: str = Field(min_length=2, max_length=120)
    scope_text: str = Field(min_length=2, max_length=8000)  # 목차·출제 범위 붙여넣기
    exam: str = Field(default="", max_length=120)
    level: str = Field(default="", max_length=40)
    textbook: str = Field(default="", max_length=200)
    textbook_isbn: str | None = Field(default=None, max_length=13)


class ProblemOut(Out):
    """정답·해설을 뺀 문제."""
    id: str
    domain: str
    concept_ids: list[str]
    difficulty: int
    problem_type: str
    stem: str
    choices: list[str] | None
    unit: str | None = None  # 수치형 답의 단위 (풀기 전에도 보임)
    topic: str | None = None  # 개념 없이 만든 문제의 주제 이름 (일반 대화 — 개념 대신 이걸 보인다)


class AttemptView(BaseModel):
    answer: str
    correct: bool
    score: int | None = None  # 서술형 점수
    feedback: dict | None = None  # 서술형 채점 결과


class ProblemView(ProblemOut):
    """대화·라이브러리에서 보여 주는 문제. 푼 적이 있으면 정답·해설도 함께."""
    attempt: AttemptView | None = None
    answer: str | None = None
    solution: str | None = None
    saved: bool = False


class AttemptIn(BaseModel):
    problem_id: str
    answer: str = Field(min_length=1, max_length=4000)  # 서술형 답안까지
    project_id: UUID | None = None
    session_id: UUID | None = None


class AttemptResult(BaseModel):
    correct: bool
    answer: str  # 정답
    solution: str
    wrong_note_id: UUID | None = None  # 틀려서 오답노트에 있으면
    resolved: bool = False  # 이번 풀이로 오답을 극복했으면
    score: int | None = None  # 서술형: 받은 점수
    feedback: dict | None = None  # 서술형: {score, max_score, criteria[{criterion, points, earned, comment}], summary}


# ---------- 프로젝트 · 대화 ----------
QuestionType = Literal["auto", "multiple_choice", "short_answer", "text", "numeric", "essay", "mixed"]


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    subject_id: str
    unit_ids: list[str] = []
    goal: str = Field(default="", max_length=60)
    textbook: str = Field(default="", max_length=120)
    textbook_isbn: str | None = Field(default=None, max_length=13)
    exam_date: date | None = None
    question_type: QuestionType = "auto"


class ProjectPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=60)
    subject_id: str | None = None
    unit_ids: list[str] | None = None
    goal: str | None = Field(default=None, max_length=60)
    textbook: str | None = Field(default=None, max_length=120)
    textbook_isbn: str | None = Field(default=None, max_length=13)
    exam_date: date | None = None
    question_type: QuestionType | None = None
    pinned: bool | None = None


class ProjectOut(Out):
    id: UUID
    name: str
    subject_id: str
    unit_ids: list[str]
    goal: str
    textbook: str
    textbook_isbn: str | None = None
    exam_date: date | None
    question_type: str
    pinned: bool
    created_at: datetime


class MaterialOut(Out):
    id: UUID
    filename: str
    content_type: str
    size_bytes: int
    status: str  # uploaded | extracting | ready | failed
    kind: str = "past_exam"  # past_exam | textbook
    error: str | None
    problem_count: int
    answer_key_status: str | None = None  # 정답지: null · running · done · failed
    answer_key_done: int = 0               # 정답지 진행률 (풀이를 마친 문항 수)
    answer_for_id: UUID | None = None      # 정답 파일이면 어느 문제지의 정답인지 (1:1)
    answer_map: dict | None = None         # 정답 파일 매핑 결과 {matched, total, missing, extra}
    created_at: datetime


class PastProblemOut(ProblemOut):
    number: int | None
    has_answer: bool
    needs_figure: bool


class AskTurn(BaseModel):
    q: str = Field(max_length=500)
    a: str = Field(max_length=2000)


class AskIn(BaseModel):
    """정답지에서 고른 부분에 대해 묻기 (드래그 → 답변)."""
    problem_id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=1, max_length=500)
    quote: str = Field(default="", max_length=2000)
    history: list[AskTurn] = Field(default_factory=list, max_length=6)


class GenerateIn(BaseModel):
    """기출 기반 문제 만들기 — 기출보다 쉽게 / 비슷하게 / 어렵게."""
    level: Literal["easier", "same", "harder"] = "same"
    count: int = Field(default=3, ge=1, le=5)
    concept_id: str | None = None


class WeakConcept(BaseModel):
    concept_id: str
    name: str
    attempts: int
    correct: int
    accuracy: float


class ProjectSummary(BaseModel):
    project: ProjectOut
    attempts: int
    accuracy: float | None
    open_notes: int
    weak_concepts: list[WeakConcept]


FILE_ONLY_TEXT = "첨부한 자료를 보고 풀이해 줘"


QUOTE_ONLY_TEXT = "이 부분을 더 자세히 설명해 줘"  # 답글에 글 없이 보냈을 때 (화면 store.js 와 같게)


class MessageIn(BaseModel):
    """글이나 첨부(POST /sessions/files 로 먼저 올린 id) 중 하나는 있어야 한다. 첨부만 보내면 기본 요청 문장을 쓴다."""
    text: str = Field(default="", max_length=2000)
    attachment_ids: list[UUID] = Field(default_factory=list, max_length=5)
    ref: UUID | None = None  # 화면이 붙인 요청 표시 — '답변 멈추기'(POST /sessions/stop)가 이걸로 가리킨다
    quote: str | None = Field(default=None, max_length=1500)  # 답글: 앞 답변에서 고른 부분

    @model_validator(mode="after")
    def _text_or_files(self):
        self.text = self.text.strip()
        self.quote = (self.quote or "").strip() or None
        if not self.text:
            if self.quote:
                self.text = QUOTE_ONLY_TEXT
            elif not self.attachment_ids:
                raise ValueError("질문을 입력하거나 파일을 첨부해 주세요")
            else:
                self.text = FILE_ONLY_TEXT
        return self


class SessionIn(MessageIn):
    project_id: UUID | None = None


class MessageEdit(BaseModel):
    """보낸 질문 고치기 — 그 질문부터 뒤의 대화를 지우고 고친 글로 다시 묻는다 (첨부는 그대로)."""
    text: str = Field(min_length=1, max_length=2000)
    ref: UUID | None = None


class StopIn(BaseModel):
    ref: UUID


class SessionPatch(BaseModel):
    """보낸 필드만 바꾼다. project_id 를 null 로 보내면 프로젝트에서 뺀다."""
    title: str | None = Field(default=None, min_length=1, max_length=80)
    project_id: UUID | None = None


class SessionOut(Out):
    id: UUID
    project_id: UUID | None
    title: str
    created_at: datetime
    updated_at: datetime


class ChatFileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    filename: str
    content_type: str
    size_bytes: int


class DriveConfig(BaseModel):
    """Google Drive 에서 고르기 (Google Picker) — 설정이 없으면 화면에서 메뉴를 숨긴다."""
    client_id: str
    api_key: str
    app_id: str


class MessageOut(BaseModel):
    id: UUID
    role: str
    text: str
    quote: str | None = None  # 답글이 인용한 부분
    attachments: list[ChatFileOut] = []
    problems: list[ProblemView]
    explanation: dict | None = None  # 계산·설명 질문의 풀이 (services/explain.py)
    intent: str | None = None  # 어떤 요청으로 판단했는지 (services/intent.py) · stopped = 학생이 멈춤
    suggestions: list[str] = []  # 답 아래 '이어서 보낼 요청' 버튼
    action: dict | None = None  # 화면에 시키는 일 (예: 오른쪽 패널에 시험 화면)
    sources: list[dict] = []  # 답을 만들며 참고한 웹 자료 [{title, url}] (일반 대화의 웹 검색)
    created_at: datetime


class SessionDetail(SessionOut):
    messages: list[MessageOut]


# ---------- 오답노트 · 카드 · 통계 ----------
class WrongNoteOut(BaseModel):
    id: UUID
    problem: ProblemOut
    project_id: UUID | None
    answer: str
    error_type: ErrorType
    created_at: datetime
    resolved_at: datetime | None


class WrongNotePatch(BaseModel):
    error_type: ErrorType


class CardOut(Out):
    id: UUID
    concept_id: str
    front: str
    back: str
    known: bool | None


class CardPatch(BaseModel):
    known: bool | None


FeedbackKind = Literal["problem", "solution", "review", "feature", "bug", "other"]


class FeedbackIn(BaseModel):
    kind: FeedbackKind
    message: str = Field(min_length=2, max_length=2000)
    problem_id: str | None = None
    page: str | None = Field(default=None, max_length=200)


class FeedbackOut(Out):
    id: UUID
    kind: FeedbackKind
    message: str
    problem_id: str | None
    page: str | None
    status: Literal["open", "reviewing", "resolved"]
    reply: str | None
    replied_at: datetime | None
    created_at: datetime


class AdminFeedbackOut(FeedbackOut):
    user_id: UUID
    user_email: str
    user_name: str
    problem_hidden: bool = False  # 신고로 숨겨진 문제인지
    problem_stem: str | None = None


class AdminFeedbackPatch(BaseModel):
    status: Literal["open", "reviewing", "resolved"] | None = None
    reply: str | None = Field(default=None, max_length=2000)


class NotificationOut(Out):
    id: UUID
    kind: str
    title: str
    body: str | None
    link: str | None
    read_at: datetime | None
    created_at: datetime


class NotificationList(BaseModel):
    unread: int
    items: list[NotificationOut]


class NotificationRead(BaseModel):
    ids: list[UUID] | None = None  # 비우면 모두 읽음


class AnnouncementIn(BaseModel):
    title: str = Field(min_length=2, max_length=120)
    body: str | None = Field(default=None, max_length=2000)
    link: str | None = Field(default=None, max_length=200)


class SolutionReviewIn(BaseModel):
    """서술형 풀이 — 타이핑한 글, 손글씨 캔버스(PNG data URL) 중 하나 이상."""
    text: str | None = Field(default=None, max_length=4000)
    image: str | None = Field(default=None, max_length=5_000_000)

    @field_validator("image")
    @classmethod
    def _png(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith("data:image/png;base64,"):
            raise ValueError("손글씨는 PNG 이미지여야 해요")
        return v


class LineNoteReviewIn(BaseModel):
    """손으로 쓴 그림(줄 높이가 모두 같고 여백에 L1, L2 … 가 찍힘)과 줄 수, 또는 직접 입력한 글 중 하나."""
    image: str | None = Field(default=None, max_length=5_000_000)
    rows: int | None = Field(default=None, ge=1, le=60)
    text: str | None = Field(default=None, max_length=4000)

    @model_validator(mode="after")
    def _one(self) -> "LineNoteReviewIn":
        if self.text is not None:
            if self.image is not None or not self.text.strip():
                raise ValueError("풀이를 먼저 써 주세요")
            if self.text.rstrip().count("\n") >= 60:
                raise ValueError("풀이는 60줄까지 쓸 수 있어요")
        elif self.image is None or self.rows is None:
            raise ValueError("풀이를 먼저 써 주세요")
        return self


class LineNoteOut(BaseModel):
    id: UUID
    problem_id: str
    stem: str
    choices: list[str] | None
    status: Literal["open", "reviewing", "done", "failed"]
    rows: int | None
    text: str | None  # 직접 입력으로 낸 풀이 (그림으로 냈으면 null)
    review: dict | None  # services/line_notes.py
    error: str | None
    opened_at: datetime | None
    submitted_at: datetime | None


class LineNoteOpened(BaseModel):
    note: LineNoteOut
    url: str
    qr_svg: str
    expires_at: datetime


class ConceptNoteOut(Out):
    """내 맞춤 개념 정리 — content 는 services/notes.py 의 NoteContent
    (summary, must_memorize[{title, body}], pitfalls, example{question, solution}, personal_tip)."""
    concept_id: str
    content: dict
    created_at: datetime


class ConceptNoteCreated(BaseModel):
    note: ConceptNoteOut
    added_cards: list[CardOut]  # 이번에 내 카드 덱에 새로 들어간 카드 (이미 있던 것과 겹치면 빠짐)


class StatsOut(BaseModel):
    today_count: int
    daily_goal: int
    streak: int
    open_notes: int
    accuracy_by_domain: dict[str, float | None]
    weak_concepts: list[WeakConcept]


class ConceptDetail(BaseModel):
    concept: ConceptOut
    path: list[ConceptOut]
    next_concepts: list[ConceptOut]
    stats: WeakConcept | None
    problems: list[ProblemView]
    cards: list[CardOut]
