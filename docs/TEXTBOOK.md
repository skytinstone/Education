# 교재 한 권 — 전공서적 PDF 통째로 올리기

> 2026-12-07 1차 구현. 코드: `services/textbooks.py` · `services/textbook_notes.py` · `api/routers/textbooks.py`
> · 화면 `prototype/app.js` 의 `bindBooks` · `renderSummary`

## 1. 왜 따로 만들었나

기출 업로드(`materials`)는 **시험지 한 부**용이다 (20MB·30쪽, 파일 전체를 메모리에 올려 AI 에 통째로 보냄).
200MB 가 넘는 전공서적에 상한만 올리면 쪽수 제한·AI 입력 한도·서버 메모리(2GB)·디스크(20GB, 매일 백업 tar)·
배포 때마다 끊기는 백그라운드 작업에 모두 걸린다. 그래서 교재 한 권은 별도 기능으로 받는다.
(기존 '교재 몇 쪽' 업로드는 몇 쪽만 빠르게 쓰는 용도로 그대로 둔다.)

## 2. 흐름

```
[교재 칸] PDF 올리기 (XHR, 진행률 표시)
   → API 가 1MB 씩 디스크에 바로 씀 (메모리에 파일 전체를 올리지 않음) · 쪽수 확인 · 첫 쪽을 표지(webp)로
   → 백그라운드: 쪽마다
        글자 층 있음(60자 이상) → pypdfium2 로 추출 (무료)
        스캔 쪽               → 150dpi JPEG 로 그려 3쪽씩 AI 판독 (gpt-6-luna, 3개 동시, 실패하면 생성 모델로)
        24쪽마다 저장 + heartbeat  → 재시작돼도 남은 쪽부터
   → 앞 16쪽으로 서지 정보(제목·저자·출판사·판·연도)와 목차 → 인쇄 쪽 번호를 PDF 쪽으로 맞춤
   → 쪽마다 임베딩 (text-embedding-3-small, pgvector)
   → 원본 PDF 삭제 (표지·쪽 글자만 남김) · 완료 알림
```

- **이어받기**: 서버마다 `textbook-watchdog` 스레드가 90초마다 heartbeat 가 4분 넘게 끊긴 교재를 찾아 이어서 처리한다.
  맡기(`claim`)는 UPDATE 한 문장이라 uvicorn 워커 2개가 같은 책을 동시에 잡지 않는다.
- **실패**: AI 사용 한도·판독 실패·AI 없음이면 `failed` + 이유. 화면의 '이어서 읽기'(`POST /textbooks/{id}/retry`)로 남은 쪽부터.
- **비용(대략)**: 600쪽 스캔본 판독 약 $0.3~0.5, 서지·목차 몇 센트, 임베딩 1센트 미만. 모두 `llm_calls` 에 남는다
  (`textbook_ocr` · `textbook_info` · `embed`). 처리 시간은 600쪽 스캔본 20~40분.

## 3. 쓰는 곳

| 기능 | 어떻게 |
|---|---|
| **기출 공식 요약 노트** (`#/summary/{project}`) | 기출 문항을 개념별로 모아 자주 나온 순서로 → 개념마다 교재에서 가까운 쪽 3개 → 생성 에이전트가 공식(LaTeX)·조건·교재 쪽·기출 연결을 정리 → 검증 에이전트가 발췌와 대조, 지적이 있으면 한 번 고쳐 만든다. 인쇄 가능 |
| 기출을 닮은 새 문제 | 고른 개념 + 기출 본문으로 교재를 검색해 프롬프트에 발췌를 붙인다 (용어·기호를 교재에 맞추고, 교재 문제는 옮기지 않음) |
| 대화에서 문제 만들기 | 요청 문장으로 교재 검색 → 같은 방식 |
| 개념 정리(Phase 3) | 그 개념 과목의 프로젝트에 다 읽은 교재가 있으면 발췌를 붙이고 'p.123 참고'를 적게 한다 |
| 튜터 에이전트 | `search_textbook` 도구 — 개념·공식 설명, "교재 몇 쪽?" 질문에 쪽 번호와 함께 답한다 |

검색은 쪽 임베딩의 코사인 거리(교재 하나 안에서 정확 계산, 근사 인덱스 없음). 임베딩이 없으면 낱말 일치로 대신한다.

## 4. 한도

| 항목 | 값 | 위치 |
|---|---|---|
| 파일 | 500MB, PDF 만 | `textbooks.MAX_BYTES` (화면도 같은 값) |
| 쪽수 | 2,000쪽 | `textbooks.MAX_PAGES` |
| 프로젝트당 교재 | 3권 | `routers/textbooks.MAX_PER_PROJECT` |
| 판독 모델 | gpt-6-luna | `.env` `OPENAI_MODEL_OCR` |

AI 비용은 기존 사용 한도(`quota`)를 그대로 따른다. 판독 도중 한도에 걸리면 멈추고, 다음 날 '이어서 읽기'로 계속한다.

## 5. 저작권·개인정보

- 올린 사람에게만 보인다. 검색(`textbooks.search`)은 항상 `textbooks.user_id = 나` 조건으로만 돈다.
- 업로드 때 "본인이 학습용으로 쓸 수 있는 교재" 확인(`rights_confirmed`)을 받는다.
- 프롬프트마다 교재 문장을 길게 옮기지 말고 쪽 번호로 근거를 밝히게 한다.
- 원본 PDF 는 다 읽으면 지운다. 파일은 `data/uploads/{user}/textbooks/` 에 있어 탈퇴 시 폴더째 지워지고,
  처리 중인 PDF 는 매일 백업 tar 에서 뺀다 (`scripts/backup.sh`).

## 6. 데이터

```
textbooks       교재 한 권 — 상태(uploaded·reading·indexing·ready·failed), 쪽수·진행·판독 쪽, info(JSONB 서지), toc(JSONB),
                storage_path(처리 중 원본, 끝나면 null), cover_path, heartbeat_at
textbook_pages  (textbook_id, page_no) — text, method(text·ocr·blank), label(인쇄 쪽 번호), embedding vector(1536)
textbook_notes  프로젝트당 하나 — 요약 노트 content(JSONB), 다시 만들면 덮어씀
```

## 7. 다음에 할 것

- 사용자가 고칠 수 있는 목차 화면, 목차 단원별 요약·문제 만들기
- 사용자 수가 늘면 저장소를 S3 로 (브라우저 → S3 직접 멀티파트 업로드), 처리를 별도 worker 컨테이너로
- 요금제별 판독 쪽수 한도
