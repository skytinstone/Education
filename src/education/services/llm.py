"""LLM 호출 — 모델 제공자를 이 파일 한 곳에 가둔다.

다른 제공자로 바꾸거나 비교 실험을 할 때는 LLM 프로토콜을 구현한 클래스를 하나 더 만들면 된다.
모든 호출은 토큰 사용량과 예상 비용을 함께 돌려주고, 호출한 쪽이 llm_calls 테이블에 기록한다.
"""

from __future__ import annotations

import base64
import time
from dataclasses import dataclass
from typing import Generic, Protocol, TypeVar

import openai
from pydantic import BaseModel

from education.harness.guardrails import BREAKER
from education.config import get_settings

T = TypeVar("T", bound=BaseModel)

# 100만 토큰당 (입력, 출력) USD — https://developers.openai.com/api/docs/pricing (2026-10 확인, gpt-6.2-sol 2026-12 추가)
# 여기 없는 모델은 비용이 None 으로 남아 AI 사용량·하루 한도에 잡히지 않는다 — 모델을 바꾸면 꼭 함께 추가할 것
# 추론 토큰은 출력 요금으로 청구된다. 캐시된 입력 할인은 반영하지 않아 실제보다 약간 높게 잡힌다.
PRICES: dict[str, tuple[float, float]] = {
    "gpt-6-astra": (10.0, 50.0),
    "gpt-6.2-sol": (2.0, 10.0),
    "gpt-6.1-sol": (2.0, 10.0),  # 지난 기록·되돌릴 때
    "gpt-6-luna": (0.10, 0.50),
    "text-embedding-3-small": (0.02, 0.0),  # 임베딩 (RAG) — 입력 토큰만
    "text-embedding-3-large": (0.13, 0.0),
}
# 웹 검색 도구는 토큰과 별도로 검색 한 번마다 청구된다 (1,000번에 $10 — 위 모델 문서의 도구 요금, 2026-12 기준으로 다시 확인할 것)
WEB_SEARCH_USD = 0.01


@dataclass(frozen=True)
class Attachment:
    """함께 보낼 파일 — PDF 또는 이미지(png·jpeg·webp)."""
    data: bytes
    mime: str
    filename: str = "file"

    def to_input(self) -> dict:
        b64 = base64.b64encode(self.data).decode()
        if self.mime == "application/pdf":
            return {"type": "input_file", "filename": self.filename, "file_data": f"data:{self.mime};base64,{b64}"}
        return {"type": "input_image", "image_url": f"data:{self.mime};base64,{b64}", "detail": "high"}


class LLMError(Exception):
    """API 오류, 거절, 출력 잘림 등 — 호출한 쪽은 재시도하거나 대체 경로로 간다."""


@dataclass
class Usage:
    model: str
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    latency_ms: int = 0

    @property
    def cost_usd(self) -> float | None:
        price = PRICES.get(self.model)
        if price is None:
            return None
        return (self.input_tokens * price[0] + self.output_tokens * price[1]) / 1_000_000


@dataclass
class LLMResult(Generic[T]):
    data: T
    usage: Usage


@dataclass(frozen=True)
class Source:
    title: str
    url: str


@dataclass
class SearchResult:
    """웹 검색을 거친 글 답 — 답이 인용한 출처와, 검색한 횟수(요금이 검색마다 붙는다)."""
    text: str
    sources: list[Source]
    searches: int
    usage: Usage

    @property
    def cost_usd(self) -> float | None:
        base = self.usage.cost_usd
        return None if base is None else base + self.searches * WEB_SEARCH_USD


class LLM(Protocol):
    def structured(self, *, model: str, effort: str, instructions: str, prompt: str, schema: type[T],
                   max_output_tokens: int = 16000, files: list[Attachment] | None = None) -> LLMResult[T]: ...

    # 웹 검색 (선택) — 없는 구현(테스트용 가짜 등)은 웹 검색 없이 진행한다
    # def search(self, *, model: str, effort: str, instructions: str, prompt: str, max_output_tokens: int = 4000) -> SearchResult


class OpenAILLM:
    def __init__(self, api_key: str):
        self.client = openai.OpenAI(api_key=api_key, timeout=180, max_retries=2)

    def structured(self, *, model: str, effort: str, instructions: str, prompt: str, schema: type[T],
                   max_output_tokens: int = 16000, files: list[Attachment] | None = None) -> LLMResult[T]:
        if (left := BREAKER.allow(model)) is not None:
            raise LLMError(f"AI 응답이 연속으로 실패해 잠시 쉬어요 ({int(left)}초 뒤 다시)")
        started = time.monotonic()
        content = prompt if not files else [
            {"role": "user", "content": [*(f.to_input() for f in files), {"type": "input_text", "text": prompt}]}]
        try:
            res = self.client.responses.parse(
                model=model, instructions=instructions, input=content, text_format=schema,
                reasoning={"effort": effort}, max_output_tokens=max_output_tokens, store=False,
            )
        except openai.APIError as e:
            BREAKER.record(model, ok=False)  # 연속으로 실패하면 잠시 막는다 (harness/guardrails.py)
            raise LLMError(f"OpenAI 호출 실패: {type(e).__name__}: {e}") from e
        BREAKER.record(model, ok=True)
        usage = Usage(model=model, latency_ms=int((time.monotonic() - started) * 1000))
        if res.usage:
            usage.input_tokens = res.usage.input_tokens
            usage.output_tokens = res.usage.output_tokens
            usage.cached_tokens = res.usage.input_tokens_details.cached_tokens or 0
            usage.reasoning_tokens = res.usage.output_tokens_details.reasoning_tokens or 0
        if res.output_parsed is None:  # 거절이거나 max_output_tokens 에 걸려 잘림
            raise LLMError(f"구조화된 응답을 받지 못했어요 (status={res.status})")
        return LLMResult(data=res.output_parsed, usage=usage)

    def search(self, *, model: str, effort: str, instructions: str, prompt: str,
               max_output_tokens: int = 4000) -> SearchResult:
        """OpenAI 내장 web_search 도구로 찾아보고 글로 답한다. 출처는 답이 인용한 것(url_citation)을 먼저,
        없으면 검색이 읽은 페이지를 쓴다."""
        if (left := BREAKER.allow(model)) is not None:
            raise LLMError(f"AI 응답이 연속으로 실패해 잠시 쉬어요 ({int(left)}초 뒤 다시)")
        started = time.monotonic()
        try:
            res = self.client.responses.create(
                model=model, instructions=instructions, input=prompt,
                tools=[{"type": "web_search", "user_location": {"type": "approximate", "country": "KR", "timezone": "Asia/Seoul"}}],
                include=["web_search_call.action.sources"],
                reasoning={"effort": effort}, max_output_tokens=max_output_tokens, store=False,
            )
        except openai.APIError as e:
            BREAKER.record(model, ok=False)
            raise LLMError(f"OpenAI 웹 검색 실패: {type(e).__name__}: {e}") from e
        BREAKER.record(model, ok=True)
        usage = Usage(model=model, latency_ms=int((time.monotonic() - started) * 1000))
        if res.usage:
            usage.input_tokens = res.usage.input_tokens
            usage.output_tokens = res.usage.output_tokens
            usage.cached_tokens = res.usage.input_tokens_details.cached_tokens or 0
            usage.reasoning_tokens = res.usage.output_tokens_details.reasoning_tokens or 0
        cited: list[Source] = []
        read: list[Source] = []
        searches = 0
        for item in res.output or []:
            if item.type == "web_search_call":
                searches += 1
                for src in getattr(getattr(item, "action", None), "sources", None) or []:
                    if getattr(src, "url", None):
                        read.append(Source(title="", url=src.url))
            elif item.type == "message":
                for part in item.content or []:
                    for a in getattr(part, "annotations", None) or []:
                        if getattr(a, "type", "") == "url_citation":
                            cited.append(Source(title=a.title or "", url=a.url))
        seen: set[str] = set()
        sources = [x for x in (cited or read) if not (x.url in seen or seen.add(x.url))]
        text = (res.output_text or "").strip()
        if not text:
            raise LLMError(f"웹 검색 답을 받지 못했어요 (status={res.status})")
        return SearchResult(text=text, sources=sources, searches=searches, usage=usage)


def get_llm() -> LLM | None:
    key = get_settings().openai_api_key
    return OpenAILLM(key) if key else None
