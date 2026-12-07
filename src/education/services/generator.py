"""AI 문제 생성 + 검증 엔진.

생성 에이전트가 문제·정답·해설을 만들면, 검증 에이전트가 정답을 모르는 상태에서 독립적으로 다시 푼다.
형식 검사를 통과하고, 검증자가 같은 답을 고르고, 문제 자체에 결함(복수 정답·조건 누락 등)이 없을 때만
VERIFIED 로 저장해 학생에게 낸다. 실패한 문제도 REJECTED 로 남겨 품질 분석에 쓴다.

(계산을 코드로 다시 확인하는 단계는 AI 가 만든 코드를 안전하게 실행할 격리 환경을 갖춘 뒤에 붙인다.)
"""

from __future__ import annotations

import random
import re
import uuid
from collections import Counter
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from education.harness import prompts
from education.concepts import load_template_courses
from education.config import get_settings
from education.db import models as m
from education.schemas import ProblemSource, ProblemType, VerificationStatus
from education.ai import math_check, rag
from education.harness import guardrails, review
from education.harness.trace import Trace
from education.services import item_stats, learning
from education.services.llm import LLM, LLMError, Usage

# 어느 시험에나 쓰는 난이도 (수능이면 괄호 안 배점에 맞춘다)
DIFFICULTY_GUIDE = {
    1: "기본 — 개념·공식을 바로 적용 (수능 2점)",
    2: "쉬움 — 한두 단계 적용 (수능 쉬운 3점)",
    3: "보통 — 개념 두 개를 연결하거나 여러 단계 (수능 3점)",
    4: "어려움 — 조건 해석과 여러 개념의 결합, 흔한 실수를 노리는 함정 (수능 4점)",
    5: "최고난도 — 조건을 깊게 해석하고 풀이 방향을 스스로 찾아야 함 (수능 킬러)",
}


# ---------- 에이전트 입출력 ----------
class GeneratedProblem(BaseModel):
    stem: str = Field(description="문제 본문")
    choices: list[str] = Field(description="보기 — '문제 형태'에 적힌 개수만큼 (번호 없이 내용만)")
    answer: Literal["1", "2", "3", "4", "5"] = Field(description="정답 보기 번호")
    solution: str = Field(description="학생이 따라갈 수 있는 단계별 해설")
    traps: list[str] = Field(description="이 문제가 노리는 흔한 실수나 함정")


class GeneratedShort(BaseModel):
    stem: str = Field(description="문제 본문")
    answer: int = Field(description="정답 — 0 이상 999 이하의 정수 하나")
    solution: str = Field(description="학생이 따라갈 수 있는 단계별 해설")
    traps: list[str] = Field(description="이 문제가 노리는 흔한 실수나 함정")


class GeneratedText(BaseModel):
    stem: str = Field(description="문제 본문 — 답이 짧은 단어·구·수식 하나로 정해지게")
    answer: str = Field(description="정답")
    accepted: list[str] = Field(description="정답으로 인정할 다른 표기 (동의어, 원어, 약어, 띄어쓰기가 다른 것). 없으면 빈 목록")
    solution: str = Field(description="학생이 따라갈 수 있는 단계별 해설")
    traps: list[str] = Field(description="이 문제가 노리는 흔한 실수나 함정")


class GeneratedNumeric(BaseModel):
    stem: str = Field(description="문제 본문 — 답이 수 하나로 정해지게 (구할 단위를 문제에 밝힌다)")
    answer: float = Field(description="정답 수치")
    unit: str = Field(description="정답의 단위 (없으면 빈 문자열)")
    tolerance: float = Field(description="정답으로 인정할 오차의 절댓값 (반올림 자릿수에 맞춰, 정확한 값이면 0)")
    solution: str = Field(description="학생이 따라갈 수 있는 단계별 해설")
    traps: list[str] = Field(description="이 문제가 노리는 흔한 실수나 함정")


class RubricItem(BaseModel):
    criterion: str = Field(description="채점 기준 — 답안에 있어야 할 내용 한 가지")
    points: int = Field(description="배점")


class GeneratedEssay(BaseModel):
    stem: str = Field(description="서술형 문제 본문 — 무엇을 어떤 범위로 쓰라는지 분명하게")
    model_answer: str = Field(description="모범 답안")
    rubric: list[RubricItem] = Field(description="채점 기준 2~5개, 배점 합계 10점")
    solution: str = Field(description="해설 — 왜 그렇게 답하는지, 흔히 빠뜨리는 점")
    traps: list[str] = Field(description="흔히 틀리거나 빠뜨리는 점")


class Verdict(BaseModel):
    answer: Literal["1", "2", "3", "4", "5", "none"] = Field(description="스스로 풀어서 고른 보기 번호, 정답이 없으면 none")
    work: str = Field(description="풀이 과정 요약")
    well_posed: bool = Field(description="정답이 정확히 하나이고 조건에 모순·누락이 없으면 true")
    issues: list[str] = Field(description="발견한 문제점 (복수 정답, 조건 누락, 계산 오류, 코스 범위·수준 밖, 난이도 불일치 등)")


class ShortVerdict(BaseModel):
    answer: int | None = Field(description="스스로 풀어서 구한 답 (정수), 구할 수 없으면 null")
    work: str = Field(description="풀이 과정 요약")
    well_posed: bool = Field(description="답이 정확히 하나로 정해지고 조건에 모순·누락이 없으면 true")
    issues: list[str] = Field(description="발견한 문제점 (답이 여러 개, 조건 누락, 계산 오류, 코스 범위·수준 밖 등)")


class TextVerdict(BaseModel):
    answer: str | None = Field(description="스스로 풀어서 구한 답 (짧게), 구할 수 없으면 null")
    work: str = Field(description="풀이 과정 요약")
    well_posed: bool = Field(description="답이 하나로 정해지고 조건에 모순·누락이 없으면 true")
    issues: list[str] = Field(description="발견한 문제점 (답이 여러 개, 조건 누락, 코스 범위·수준 밖 등)")


class NumericVerdict(BaseModel):
    answer: float | None = Field(description="스스로 풀어서 구한 수치 (문제가 정한 단위로), 구할 수 없으면 null")
    work: str = Field(description="풀이 과정 요약")
    well_posed: bool = Field(description="답이 하나로 정해지고 조건에 모순·누락이 없으면 true")
    issues: list[str] = Field(description="발견한 문제점 (단위 불명확, 조건 누락, 계산 오류, 코스 범위·수준 밖 등)")


class EssayVerdict(BaseModel):
    well_posed: bool = Field(description="무엇을 쓰라는지 분명하고, 채점 기준으로 누가 채점해도 비슷한 점수가 나오면 true")
    model_answer_ok: bool = Field(description="모범 답안이 내용상 맞고 채점 기준을 모두 만족하면 true")
    work: str = Field(description="검토 요약")
    issues: list[str] = Field(description="발견한 문제점 (모호한 질문, 틀린 모범 답안, 기준과 맞지 않는 배점, 범위 밖 등)")


GENERATOR_INSTRUCTIONS = prompts.text("generator.generator_instructions")  # harness/prompts/generator/generator_instructions.md

VERIFIER_INSTRUCTIONS = prompts.text("generator.verifier_instructions")  # harness/prompts/generator/verifier_instructions.md


# ---------- 요청 분석 ----------
@dataclass
class Plan:
    concept_id: str
    difficulty: int
    count: int


@lru_cache
def _template_aliases() -> list[tuple[str, tuple[str, ...]]]:
    """DB 없이 쓸 때 (공식 템플릿 YAML 의 별칭)."""
    return [(c.id, tuple(c.aliases)) for c in load_template_courses()[0]]


def course_aliases(db: Session) -> list[tuple[str, tuple[str, ...]]]:
    """모든 코스의 (id, 별칭들) — 코스 이름도 별칭으로 친다."""
    return [(cid, tuple(dict.fromkeys([*aliases, _norm(title)]))) for cid, aliases, title in
            db.execute(select(m.Course.id, m.Course.aliases, m.Course.title))]




def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text.lower().replace("Ⅱ", "ii").replace("Ⅰ", "i"))


def _words(name: str) -> list[str]:
    return [w for w in re.split(r"[\s·,()과와의]+", name) if len(w) >= 2]


def detect_subject(text: str, db: Session | None = None, prefer: list[str] | None = None) -> str | None:
    """요청 문장에 나오는 코스. 가장 길게 맞는 별칭이 이기고 (수학II > 수학I), 같으면 prefer(내 프로젝트 코스) 먼저."""
    t = _norm(text)
    # 숫자로 끝나는 별칭은 뒤에 숫자·등급·점·문제가 붙으면 아님 ("수학 10문제", "수학 2등급" 은 수학I·II 가 아니다)
    # (띄어쓰기를 지우면 "물1 3문제" 가 "물13" 이 되므로 이 경우는 띄어쓰기를 남긴 글에서 본다)
    spaced = re.sub(r"\s+", " ", text.lower().replace("Ⅱ", "ii").replace("Ⅰ", "i"))

    def found(k: str) -> bool:
        if not k[-1].isdigit():
            return k in t
        return bool(re.search(r"\s*".join(map(re.escape, k)) + r"(?!\d|등급|점|문제|문항|개)", spaced))
    hits = [(len(k), sid in (prefer or []), sid) for sid, keys in (course_aliases(db) if db else _template_aliases())
            for k in keys if k and found(k)]
    return max(hits)[2] if hits else None


def _in_scope(concept_id: str, scope_ids: list[str]) -> bool:
    return any(concept_id == s or concept_id.startswith(f"{s}.") for s in scope_ids)


def resolve_scope(db: Session, text: str, scope_ids: list[str] | None = None) -> list[str] | None:
    """요청이 가리키는 개념 트리 범위 — 문장의 과목 이름이 프로젝트 범위보다 우선하고, 단원 이름이 있으면 그 단원으로 좁힌다."""
    subject = detect_subject(text, db, prefer=scope_ids)
    base = [subject] if subject else scope_ids
    units = db.scalars(select(m.Concept).where(m.Concept.level == "unit")).all()
    named = [u.id for u in units if (not base or _in_scope(u.id, base)) and any(w in text for w in _words(u.name))]
    return named or base


def plan_request(db: Session, text: str, *, user: m.User | None = None, domain=None, scope_ids: list[str] | None = None,
                 max_count: int = 3) -> Plan | None:
    """요청 문장에서 개념·난이도·문항 수를 읽는다.
    개념 이름의 낱말이 가장 많이 겹치는 개념을 고르고, 개념 이름은 없지만 과목·단원(또는 프로젝트 범위)이 정해지면
    그 안에서 내가 가장 약한 개념(기록이 없으면 아무 개념)을 고른다."""
    subject = detect_subject(text, db, prefer=scope_ids)
    q = select(m.Concept).where(m.Concept.level == "concept")
    if domain and not subject:
        q = q.where(m.Concept.domain == domain)
    if not subject and not scope_ids:
        # 범위가 없으면(일반 대화) 공식 코스에서만 개념 이름을 찾는다. 내가 만든 코스는 문장에 그 코스 이름이 나올 때만
        # (위 detect_subject) — 프로젝트를 만들며 생긴 코스의 개념이 일반 대화 문제에 붙지 않게
        q = q.where(m.Concept.course_id.in_(select(m.Course.id).where(m.Course.source == "template")))
    all_concepts = list(db.scalars(q))
    base = [subject] if subject else scope_ids
    concepts = [c for c in all_concepts if _in_scope(c.id, base)] if base else all_concepts
    if not concepts:
        return None

    def score(c: m.Concept) -> int:
        return sum(len(w) for w in _words(c.name) if w in text)

    best = max(concepts, key=score)
    if score(best) == 0:
        # 개념 이름은 없다. 범위가 전혀 없거나, 프로젝트 범위 밖의 개념을 콕 집어 말했으면(물리 프로젝트에서 '치환적분') 고르지 않는다
        if not base or (not subject and any(score(c) for c in all_concepts)):
            return None
        scope = resolve_scope(db, text, scope_ids)  # 단원 이름이 있으면 그 단원으로 좁힌다
        pool = [c for c in concepts if _in_scope(c.id, scope)] or concepts
        ids = {c.id for c in pool}
        weak = [w.concept_id for w in learning.concept_stats(db, user) if w.concept_id in ids] if user else []
        best = db.get(m.Concept, weak[0]) if weak else random.choice(pool)

    difficulty = 3
    if re.search(r"킬러|최고난도", text):
        difficulty = 5
    elif re.search(r"4\s*점|어려운|고난도", text):
        difficulty = 4
    elif re.search(r"2\s*점|기초|쉬운", text):
        difficulty = 1
    count_match = re.search(r"(\d+)\s*(문제|문항|개)", text)
    count = max(1, min(int(count_match.group(1)) if count_match else 2, max_count))
    return Plan(concept_id=best.id, difficulty=difficulty, count=count)


# ---------- 생성 · 검증 ----------
@dataclass
class CallLog:
    purpose: str
    usage: Usage | None
    model: str
    error: str | None = None


@dataclass
class Candidate:
    problem: GeneratedProblem | None
    verdict: Verdict | None
    reason: str | None  # 통과 못 한 이유. None 이면 통과
    calls: list[CallLog] = field(default_factory=list)
    trace: Trace | None = None  # 실행 기록 (harness/trace.py)
    needs_review: str | None = None  # 통과했지만 사람이 확인할 것 (검산 에이전트 실패 등)


GEN_PROMPTS = ["generator.generator_instructions", "generator.verifier_instructions", "generator.repair_instructions"]
REPAIR_TEMPLATE = prompts.text("generator.repair_instructions")


def repair_prompt(problem, reason: str, verdict=None, check: dict | None = None) -> str:
    """자기 수정 루프 (하네스 3단계): 떨어진 문제와 이유를 다음 생성 시도에 붙인다."""
    details = []
    if verdict is not None:
        if getattr(verdict, "answer", None) is not None:
            details.append(f"검증자가 직접 푼 답: {verdict.answer}")
        if verdict.issues:
            details.append("검증자 지적: " + "; ".join(verdict.issues))
        if getattr(verdict, "work", ""):
            details.append(f"검증자 풀이 요약: {verdict.work[:400]}")
    if check:
        details.append(f"계산 도구 검산 결과: {check.get('computed') or '?'} — {check.get('reason', '')[:200]}")
    choices = getattr(problem, "choices", None)
    return REPAIR_TEMPLATE.format(
        stem=problem.stem, reason=reason, details="\n".join(details),
        choices=" / ".join(f"{i}. {c}" for i, c in enumerate(choices, 1)) if choices else "(없음)",
        answer=str(getattr(problem, "answer", getattr(problem, "model_answer", ""))))


def format_issues(p, choice_count: int = 5) -> list[str]:
    """모델 호출 없이 잡을 수 있는 형식 오류."""
    empty = ["본문이나 해설이 비어 있음"] if not p.stem.strip() or not p.solution.strip() else []
    if isinstance(p, GeneratedShort):
        return ([] if 0 <= p.answer <= 999 else [f"단답형 정답 범위 밖: {p.answer}"]) + empty
    if isinstance(p, GeneratedText):
        return (["정답이 비어 있음"] if not p.answer.strip() else []) + empty
    if isinstance(p, GeneratedNumeric):
        return (["오차가 음수"] if p.tolerance < 0 else []) + empty
    if isinstance(p, GeneratedEssay):
        errors = [] if 2 <= len(p.rubric) <= 6 and all(r.points > 0 for r in p.rubric) else ["채점 기준이 2~6개가 아니거나 배점이 0"]
        return errors + (["모범 답안이 비어 있음"] if not p.model_answer.strip() else []) + (["본문이 비어 있음"] if not p.stem.strip() else [])
    errors = []
    if len(p.choices) != choice_count:
        errors.append(f"보기가 {len(p.choices)}개 (필요 {choice_count}개)")
    if int(p.answer) > len(p.choices):
        errors.append("정답 번호가 보기 밖")
    norm = [re.sub(r"\s+", "", c).lower() for c in p.choices]
    if len(set(norm)) != len(norm):
        errors.append("중복된 보기")
    if not p.stem.strip() or not p.solution.strip():
        errors.append("본문이나 해설이 비어 있음")
    if any(not c.strip() for c in p.choices):
        errors.append("빈 보기")
    return errors


def _concept_brief(db: Session, concept_id: str) -> str:
    path, node = [], db.get(m.Concept, concept_id)
    target = node
    while node:
        path.insert(0, node.name)
        node = db.get(m.Concept, node.parent_id) if node.parent_id else None
    pre = [db.get(m.Concept, p).name for p in target.prerequisites if db.get(m.Concept, p)]
    return course_brief(db, target.course_id) + f"\n개념: {' > '.join(path)}" + (f"\n선수 개념: {', '.join(pre)}" if pre else "")


FOREIGN_LANGUAGE_DOMAINS = ("english", "language")  # 외국어 자체를 평가하는 어학 코스 — 지문·보기는 그 언어로 둔다


def course_brief(db: Session, course_id: str) -> str:
    """AI 에게 줄 코스 설명 — 시험·과목·수준·교육과정·교재·언어."""
    c = db.get(m.Course, course_id)
    if c is None:
        return ""
    parts = [f"시험 {c.exam}" if c.exam else "", f"분야 {c.category}", f"수준 {c.level}" if c.level else "",
             f"교육과정 {c.curriculum}" if c.curriculum else "",
             (f"교재 {c.textbook}" + (f" (ISBN {c.textbook_isbn})" if c.textbook_isbn else "")) if c.textbook else "",
             ("원서(영어) 교재 — 문제는 한국어로" if c.domain not in FOREIGN_LANGUAGE_DOMAINS else "언어 영어")
             if c.language == "en" else ""]
    return f"코스: {c.title} ({' · '.join(p for p in parts if p)})"


norm_text, numbers_match = learning.norm_text, learning.numbers_match


# 형식마다: (출제 스키마, 검증 스키마, 문제 형태 설명, 검증자에게 보일 문제, 검증 결과가 맞는지)
FORMATS = {
    "multiple_choice": (GeneratedProblem, Verdict, lambda n: f"객관식 {n}지선다 (보기 정확히 {n}개)",
                        lambda p: p.stem + "\n\n" + "\n".join(f"{i}) {c}" for i, c in enumerate(p.choices, 1)),
                        lambda p, v: v.answer == p.answer),
    "short_answer": (GeneratedShort, ShortVerdict, lambda n: "단답형 (정답은 0 이상 999 이하의 정수)",
                     lambda p: p.stem + "\n\n(단답형 · 정수로 답)", lambda p, v: v.answer == p.answer),
    "text": (GeneratedText, TextVerdict, lambda n: "주관식 (짧은 단어·구·수식으로 답)",
             lambda p: p.stem + "\n\n(주관식 · 짧게 답)",
             lambda p, v: v.answer is not None and norm_text(v.answer) in {norm_text(x) for x in [p.answer, *p.accepted]}),
    "numeric": (GeneratedNumeric, NumericVerdict, lambda n: "수치형 (답이 수 하나, 단위·반올림을 문제에 밝힘)",
                lambda p: p.stem + f"\n\n(수치로 답{f' · 단위 {p.unit}' if p.unit else ''})",
                lambda p, v: numbers_match(v.answer, p.answer, p.tolerance)),
    "essay": (GeneratedEssay, EssayVerdict, lambda n: "서술형 (모범 답안과 합계 10점의 채점 기준)",
              lambda p: f"{p.stem}\n\n[모범 답안]\n{p.model_answer}\n\n[채점 기준]\n"
                        + "\n".join(f"- {r.criterion} ({r.points}점)" for r in p.rubric),
              lambda p, v: v.model_answer_ok),
}


def _one(llm: LLM, prompt: str, max_attempts: int, question_type: str = "multiple_choice", choice_count: int = 5,
         tool_check: bool = False, trace: Trace | None = None, korean: bool = True) -> Candidate:
    """문제 하나: 생성 → 형식 검사 → 독립 검증 → (수학·물리) 계산 도구 검산. 실패하면 max_attempts 까지 다시 만든다."""
    s = get_settings()
    gen_schema, ver_schema, describe, question_of, agrees = FORMATS[question_type]
    prompt = f"{prompt}\n문제 형태: {describe(choice_count)}"
    calls: list[CallLog] = []
    t = trace or Trace("generate", prompts_used=GEN_PROMPTS + (["math_check.instructions"] if tool_check else []))
    last = Candidate(None, None, "생성하지 못함", calls, t)
    repair = ""  # 직전 시도가 떨어진 이유 (자기 수정 루프)
    for attempt in range(1, max_attempts + 1):
        if repair:
            t.step("self_correct", data={"feedback": repair})
        try:
            gen = llm.structured(model=s.openai_model_generate, effort=s.openai_effort_generate,
                                 instructions=GENERATOR_INSTRUCTIONS, prompt=prompt + (f"\n\n{repair}" if repair else ""),
                                 schema=gen_schema)
            calls.append(CallLog("generate", gen.usage, s.openai_model_generate))
            t.step("generate", usage=gen.usage, data={"attempt": attempt, "stem": gen.data.stem,
                                                     "answer": str(getattr(gen.data, "answer", ""))})
        except LLMError as e:
            calls.append(CallLog("generate", None, s.openai_model_generate, str(e)))
            t.step("generate", model=s.openai_model_generate, error=str(e), data={"attempt": attempt})
            last = Candidate(None, None, f"생성 실패: {e}", calls, t)
            continue
        problem = gen.data
        if errors := format_issues(problem, choice_count):
            t.step("format_check", ok=False, data={"issues": errors})
            last = Candidate(problem, None, f"형식 오류: {', '.join(errors)}", calls, t)
            repair = repair_prompt(problem, last.reason) if s.ai_self_correct else ""
            continue
        t.step("format_check")
        if issues := guardrails.check_problem(problem, korean):  # 출력 가드레일 (수식 표기 · 보기 중복 · 정답 노출 등)
            t.step("policy_check", ok=False, data={"issues": issues})
            last = Candidate(problem, None, f"규칙 위반: {', '.join(issues)}", calls, t)
            repair = repair_prompt(problem, last.reason) if s.ai_self_correct else ""
            continue
        t.step("policy_check")

        question = question_of(problem)
        try:
            ver = llm.structured(model=s.openai_model_verify, effort=s.openai_effort_verify,
                                 instructions=VERIFIER_INSTRUCTIONS, prompt=question, schema=ver_schema)
            calls.append(CallLog("verify", ver.usage, s.openai_model_verify))
        except LLMError as e:
            calls.append(CallLog("verify", None, s.openai_model_verify, str(e)))
            t.step("verify", model=s.openai_model_verify, error=str(e))
            last = Candidate(problem, None, f"검증 실패: {e}", calls, t)
            continue
        verdict = ver.data
        ok_answer = verdict.well_posed and agrees(problem, verdict)
        t.step("verify", ok=ok_answer, usage=ver.usage, data={
            "verifier_answer": str(getattr(verdict, "answer", "")), "well_posed": verdict.well_posed, "issues": verdict.issues})
        check: dict = {}
        if not verdict.well_posed:
            last = Candidate(problem, verdict, f"문제 결함: {'; '.join(verdict.issues) or '검증자가 결함 지적'}", calls, t)
        elif not agrees(problem, verdict):
            got = getattr(verdict, "answer", "모범 답안 오류")
            last = Candidate(problem, verdict, f"정답 불일치: 출제 {getattr(problem, 'answer', '')}, 검증 {got}", calls, t)
        elif tool_check and (why := _tool_check(problem, question, calls, t, check)):
            last = Candidate(problem, verdict, why, calls, t)
        else:
            return Candidate(problem, verdict, None, calls, t,
                             needs_review="검산 에이전트가 실패해 계산을 확인하지 못했어요" if check.get("error") else None)
        repair = repair_prompt(problem, last.reason, verdict, check) if s.ai_self_correct else ""
    return last


def _answer_for_check(problem) -> str:
    answer, _ = _answer_fields(problem)
    choices = getattr(problem, "choices", None)
    if choices and answer.isdigit() and 1 <= int(answer) <= len(choices):
        return f"{answer}번 ({choices[int(answer) - 1]})"
    return answer


def _tool_check(problem, question: str, calls: list[CallLog], trace: Trace | None = None, out: dict | None = None) -> str | None:
    """계산 도구 검산 (ai/math_check.py). 다르면 버릴 이유를, 같거나 확인할 수 없거나 검산이 실패하면 None."""
    if isinstance(problem, GeneratedEssay):
        return None
    s = get_settings()
    try:
        res, usage, messages = math_check.check(question, _answer_for_check(problem))
    except LLMError as e:
        calls.append(CallLog("math_check", None, s.openai_model_verify, str(e)))
        if trace:
            trace.step("math_check", model=s.openai_model_verify, error=str(e))
        if out is not None:
            out["error"] = str(e)
        return None  # 검산이 실패해도 문제를 막지 않는다 (이미 독립 재풀이 검증을 통과) — 대신 사람 검토 큐로
    calls.append(CallLog("math_check", usage, s.openai_model_verify))
    if trace:
        trace.tool_steps(messages)
        trace.step("math_check", ok=not (res.checkable and not res.agrees), usage=usage,
                   data={"checkable": res.checkable, "computed": res.computed, "agrees": res.agrees, "reason": res.reason})
    if out is not None:
        out.update(computed=res.computed, reason=res.reason)
    if res.checkable and not res.agrees:
        return f"검산 불일치: 계산 {res.computed or '?'} — {res.reason[:120]}"
    return None


@dataclass
class GenerationReport:
    accepted: list[str]  # 통과한 문제 id
    rejected: list[str]  # 기록만 남긴 문제 id
    reasons: list[str]
    cost_usd: float

    @property
    def calls_summary(self) -> str:
        return f"통과 {len(self.accepted)} · 탈락 {len(self.rejected)} · 비용 ${self.cost_usd:.4f}"


def _answer_fields(p) -> tuple[str, dict | None]:
    """저장할 정답과 형식별 채점 정보."""
    if isinstance(p, GeneratedText):
        return p.answer.strip(), {"accepted": list(dict.fromkeys(x.strip() for x in [p.answer, *p.accepted] if x.strip()))}
    if isinstance(p, GeneratedNumeric):
        return f"{p.answer:g}", {"unit": p.unit.strip(), "tolerance": p.tolerance}
    if isinstance(p, GeneratedEssay):
        return p.model_answer.strip(), {"rubric": [r.model_dump() for r in p.rubric], "max_score": sum(r.points for r in p.rubric)}
    return str(p.answer), None


def _exemplar_text(p: m.Problem) -> str:
    lines = [p.stem]
    if p.choices:
        lines += [f"{i}) {c}" for i, c in enumerate(p.choices, 1)]
    if p.answer:
        lines.append(f"정답: {p.answer}")
    return "\n".join(lines)


def past_format(exemplars: list[m.Problem]) -> tuple[list[str], int | None]:
    """올린 기출의 문제 형식(많이 나온 순)과 객관식 보기 개수.
    코스(예: 고등 미적분 5지선다)와 기출(예: 편입 4지선다)이 다르면 기출대로 만들어야 형식 검사를 통과한다."""
    kinds: Counter[str] = Counter()
    for p in exemplars:
        if p.choices:
            kinds["multiple_choice"] += 1
        elif p.answer:
            kinds["short_answer" if p.answer.strip().isdigit() and int(p.answer) <= 999 else "text"] += 1
    sizes = Counter(len(p.choices) for p in exemplars if p.choices and 3 <= len(p.choices) <= 6)
    return [k for k, _ in kinds.most_common()], (sizes.most_common(1)[0][0] if sizes else None)


def generate_problems(db: Session, llm: LLM, *, concept_id: str | None, difficulty: int, count: int,
                      user: m.User | None = None, question_type: str = "multiple_choice",
                      exemplars: list[m.Problem] | None = None, owner: m.User | None = None,
                      textbook: str | None = None, formats: list[str] | None = None,
                      choice_count: int | None = None, request: str | None = None,
                      textbook_excerpt: str | None = None, brief: str | None = None,
                      topic: str | None = None, domain: str | None = None, meta: dict | None = None) -> GenerationReport:
    """question_type: multiple_choice · short_answer · mixed(번갈아).
    exemplars: 본보기로 삼을 기출 문제. owner: 만든 문제를 그 사용자만 보게 할 때 (기출 기반 문제).
    textbook: 학생이 공부하는 교재 — 그 교재의 단원 구성·문제 유형·난이도 결을 따르게 한다 (문제를 베끼지는 않음).
    formats·choice_count: 코스 대신 쓸 문제 형식·보기 개수 (기출 기반 문제는 올린 기출을 따른다 — past_format).
    request: 학생이 실제로 한 요청 — RAG 로 본보기를 고를 때 검색어로 쓴다 (없으면 개념 이름·난이도).
    textbook_excerpt: 학생이 올린 교재에서 찾은 관련 쪽 (services/textbooks.context_for) — 용어·기호·범위를 그 교재에 맞춘다.
    brief: AI 가 해석한 학생 요청(대상 시험·수준·조건)과 웹에서 찾은 출제 경향 (services/open_request.py) — 코스 설명보다 우선한다.
    concept_id 가 None 이면 공식 개념 트리에 없는 주제(자유 주제) — topic(보일 이름)·domain 이 있어야 하고, 개념 연결 없이 저장한다.
    meta: generation_meta 에 더 남길 것 (해석한 요청·웹 출처 등)."""
    concept = db.get(m.Concept, concept_id) if concept_id else None
    if concept_id and (concept is None or concept.level != "concept"):
        raise ValueError(f"개념이 아님: {concept_id}")
    if concept is None and not (topic and domain and brief):
        raise ValueError("개념 없이 만들려면 주제·분야·요청 해석이 필요해요")
    domain = concept.domain if concept else domain
    name = concept.name if concept else topic
    s = get_settings()
    query = request or f"{name} · 난이도 {difficulty} ({DIFFICULTY_GUIDE[difficulty]})"
    references: list[m.Problem] = []
    if exemplars and len(exemplars) > 3:  # 올린 기출이 많으면 요청과 의미가 가장 가까운 것부터
        rag.index(db, exemplars)
        if (vec := rag.embed(db, [query], user=user)):
            ranked = rag.similar(db, vec[0], user=owner or user, k=3, verified_only=False, only=[e.id for e in exemplars])
            if ranked:
                exemplars = [h.problem for h in ranked]
    elif not exemplars and concept:  # 기출이 없으면 같은 개념의 검증된 좋은 문제(성적표 C·D 제외)를 참고 문제로
        references = [h.problem for h in rag.search(db, user, query, concept_id=concept_id, k=3, good_only=True)]
    if concept:
        recent = list(db.scalars(
            select(m.Problem.stem).join(m.ProblemConcept).where(m.ProblemConcept.concept_id == concept_id)
            .order_by(m.Problem.created_at.desc()).limit(5)))
    else:  # 자유 주제: 이 학생이 같은 주제로 받은 문제와 겹치지 않게
        recent = list(db.scalars(
            select(m.Problem.stem).where(m.Problem.generation_meta["topic"].astext == topic,
                                         m.Problem.owner_user_id == (owner.id if owner else None))
            .order_by(m.Problem.created_at.desc()).limit(5)))
    head = _concept_brief(db, concept_id) if concept else f"주제: {topic} (공식 개념 트리에 없는 주제 — 아래 학생 요청을 기준으로 범위·수준을 정한다)"
    prompt = (f"{head}\n난이도: {difficulty} ({DIFFICULTY_GUIDE[difficulty]})\n"
              + (f"\n{brief}\n" if brief else "")
              + (f"\n학생이 공부하는 교재: {textbook} — 이 교재의 단원 구성·자주 나오는 문제 유형·난이도의 결을 따르되, "
                 "교재에 실린 문제를 그대로 옮기지 말고 새로 만든다" if textbook else "")
              + ("\n\n학생이 올린 교재의 관련 쪽 (용어·기호·공식 표기와 범위를 이 교재에 맞춘다. 교재의 예제·문제를 그대로 옮기지 말 것):\n"
                 + textbook_excerpt if textbook_excerpt else "")
              + ("\n이미 있는 문제 (겹치지 않게):\n" + "\n".join(f"- {r[:120]}" for r in recent) if recent else "")
              + ("\n\n참고할 기출 문제 (이 결을 따르되 베끼지 말 것 · 수준과 표기는 코스보다 기출을 따른다):\n\n"
                 + "\n\n---\n\n".join(_exemplar_text(e) for e in exemplars[:3]) if exemplars else "")
              + ("\n\n잘 만들어진 기존 문제 (비슷한 요청으로 찾은 것 — 형식·수준·함정의 결만 참고하고 새로 만들 것):\n\n"
                 + "\n\n---\n\n".join(_exemplar_text(e) for e in references) if references else ""))
    tool_check = math_check.enabled(domain)
    korean = domain not in FOREIGN_LANGUAGE_DOMAINS  # 어학 코스가 아니면 문제·해설은 반드시 한국어

    def run_input(qtype: str) -> str:
        return (f"{name} · 난이도 {difficulty} · {qtype}" + (f" · 요청: {request}" if request else "")
                + (f" · 기출 본보기 {len(exemplars[:3])}개" if exemplars else "") + (f" · 참고 문제 {len(references)}개" if references else ""))
    # 실제 학생 풀이로 본 기존 문제 성적 — 난이도 보정 · 잘 먹힌 함정 · 죽은 보기 · 모호했던 문제
    if concept and (feedback := item_stats.concept_feedback(db, concept_id)):
        prompt += "\n\n" + feedback
    course = db.get(m.Course, concept.course_id) if concept else None
    choice_count = choice_count or (course.choice_count if course else 5)
    if formats:
        types = [t for t in formats if t in FORMATS] or ["multiple_choice"]
    elif question_type == "mixed":
        types = ["multiple_choice", "short_answer"]
    elif question_type == "auto":  # 코스(시험) 형식대로 번갈아
        types = [t for t in (course.formats if course else []) if t in FORMATS] or ["multiple_choice"]
    else:
        types = [question_type]

    # 문제마다 독립적이라 동시에 만든다 (DB 기록은 아래에서 한 스레드로)
    with ThreadPoolExecutor(max_workers=min(count, 4)) as pool:
        candidates = list(pool.map(lambda i: (_one(llm, prompt, s.ai_max_attempts, types[i % len(types)], choice_count, tool_check,
                                                   Trace("generate", prompts_used=GEN_PROMPTS + (["math_check.instructions"] if tool_check else []),
                                                         user=user, input=run_input(types[i % len(types)])), korean),
                                              types[i % len(types)]), range(count)))

    # RAG 중복 확인 — 검증을 통과한 새 문제가 같은 개념의 기존 문제와 의미상 거의 같으면 버린다
    passed = [c for c, _ in candidates if c.problem is not None and c.reason is None]
    vectors = rag.embed(db, [c.problem.stem + "\n" + " / ".join(getattr(c.problem, "choices", None) or []) for c in passed], user=user) or []
    vec_of: dict[int, list[float]] = {}
    for c, v, dup in zip(passed, vectors, rag.duplicates(db, vectors, concept_id=concept_id, user=owner or user,
                                                        mine_only=concept is None) if vectors else []):
        if dup is not None:
            c.reason = f"중복: 기존 문제와 거의 같아요 (유사도 {dup.similarity:.2f})"
            c.trace and c.trace.step("duplicate_check", ok=False, data={"similar_to": dup.problem.id, "similarity": round(dup.similarity, 3)})
        else:
            vec_of[id(c)] = v
            c.trace and c.trace.step("duplicate_check", data={"checked": True})

    report = GenerationReport(accepted=[], rejected=[], reasons=[], cost_usd=0.0)
    new_index: list[tuple[str, list[float]]] = []
    for cand, qtype in candidates:
        pid = None
        if cand.problem is not None and not format_issues(cand.problem, choice_count):
            pid = f"ai_{uuid.uuid4().hex[:12]}"
            ok = cand.reason is None
            answer, spec = _answer_fields(cand.problem)
            db.add(m.Problem(
                id=pid, domain=domain, difficulty=difficulty, problem_type=ProblemType(qtype),
                stem=cand.problem.stem, choices=cand.problem.choices if qtype == "multiple_choice" else None,
                answer=answer, answer_spec=spec, owner_user_id=owner.id if owner else None,
                solution=cand.problem.solution, traps=cand.problem.traps, source=ProblemSource.GENERATED,
                verification=VerificationStatus.VERIFIED if ok else VerificationStatus.REJECTED,
                generation_meta={
                    "generate_model": s.openai_model_generate, "verify_model": s.openai_model_verify,
                    "verifier_answer": str(getattr(cand.verdict, "answer", "")) if cand.verdict else None,
                    "exemplar_ids": [e.id for e in exemplars[:3]] if exemplars else [],
                    "reference_ids": [r.id for r in references],
                    "verifier_issues": cand.verdict.issues if cand.verdict else [],
                    "verifier_work": cand.verdict.work if cand.verdict else None,
                    "reject_reason": cand.reason,
                    **({"topic": topic} if topic else {}),
                    **(meta or {}),
                },
            ))
            db.flush()
            if concept:
                db.add(m.ProblemConcept(problem_id=pid, concept_id=concept_id))
            (report.accepted if ok else report.rejected).append(pid)
            if ok and id(cand) in vec_of:
                new_index.append((pid, vec_of[id(cand)]))
            if ok and cand.needs_review:
                review.enqueue(db, pid, "math_check", cand.needs_review)
        if cand.reason:
            report.reasons.append(cand.reason)
        if cand.trace:
            cand.trace.save(db, status="rejected" if cand.reason else "passed", output=cand.reason or "통과", problem_id=pid)
        for c in cand.calls:
            cost = c.usage.cost_usd if c.usage else None
            report.cost_usd += cost or 0
            db.add(m.LLMCall(
                purpose=c.purpose, model=c.model, ok=c.error is None, error=c.error, user_id=user.id if user else None,
                problem_id=pid, cost_usd=cost,
                **({"input_tokens": c.usage.input_tokens, "cached_tokens": c.usage.cached_tokens,
                    "output_tokens": c.usage.output_tokens, "reasoning_tokens": c.usage.reasoning_tokens,
                    "latency_ms": c.usage.latency_ms} if c.usage else {}),
            ))
    if new_index:  # 새로 통과한 문제는 바로 검색에 잡히게
        rag.index(db, [db.get(m.Problem, pid) for pid, _ in new_index], vectors=[v for _, v in new_index])
    db.commit()
    return report
