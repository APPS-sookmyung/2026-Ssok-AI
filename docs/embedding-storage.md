# 북마크 분석과 임베딩 저장

Spring은 북마크를 처음 저장하거나 재분석할 때 `POST /api/v1/ai/analyze`를 호출합니다.

2026-11-30 [Spring ↔ AI 연동 규격](https://app.notion.com/p/42867858ace180739b5feecdec8283e3)을 따릅니다.

AI에는 `DATABASE_URL`, `GOOGLE_API_KEY`, `SPRING_CALLBACK_BASE_URL`, `AI_CALLBACK_SECRET`, `AI_SERVICE_SECRET`을 설정합니다. `SPRING_CALLBACK_BASE_URL`은 `https://spring.example.org`처럼 경로·쿼리·인증정보 없는 서버 주소이며, 콜백 경로 `/api/v1/bookmarks/ai-result`를 덧붙입니다. 이전 `AI_CALLBACK_URL` 설정은 사용하지 않습니다.

양쪽 서버의 `AI_SERVICE_SECRET`과 `AI_CALLBACK_SECRET`은 각각 동일한 값으로 맞추고, 두 종류의 시크릿은 구분합니다. Spring은 분석·검색 요청에 `X-AI-Service-Secret`을 보냅니다. AI는 등록된 콜백 URL에만 `X-AI-Callback-Secret`을 보내며 리다이렉트를 따라가지 않습니다. **새 명세에는 Spring → AI 인증 헤더가 빠져 있으므로 배포 전 백엔드 설정을 확인해야 합니다. 기존 인증은 유지합니다.**

호출 인증 누락·불일치는 401, AI 쪽 필수 설정 누락은 503입니다. 요청의 `callback_url`이 등록된 전체 URL과 다르면 분석을 시작하기 전에 422를 반환합니다.

```json
{
  "bookmark_id": 123,
  "url": "https://example.org/react",
  "callback_url": "https://spring.example.org/api/v1/bookmarks/ai-result",
  "space_id": 7,
  "saved_at": "2026-11-23T10:15:30.120+09:00",
  "analysis_request_id": "4f1c2b0e-8a1d-4c55-9a77-2f0c1e6b9d3a"
}
```

- 위 6개 필드는 모두 필수입니다. 이전 형식 요청, 필드 누락·null, 잘못된 UUID는 422입니다.
- `bookmark_id`와 `space_id`는 양의 BIGINT 범위의 JSON 정수입니다. `saved_at`은 최초 저장 시각이며 `YYYY-MM-DDTHH:mm:ss.sss±HH:mm` 형식입니다. UTC도 `Z` 대신 `+00:00`으로 보냅니다.
- Spring은 분석 요청마다 새 UUID를 생성합니다. 서버는 최신 접수 ID를 DB에 기록한 뒤 202와 `PROCESSING`, `bookmark_id`, `analysis_request_id`를 반환합니다. 등록 실패는 503, 10초 초과는 504이며 분석을 시작하지 않습니다.
- 분석이 성공하면 제목·요약·태그로 문서 임베딩을 만든 뒤 `content_vectors`에 저장하고 콜백을 보냅니다. 성공·실패 콜백 모두 요청 UUID를 그대로 포함합니다. 제목은 최상위 필드가 아닌 `analysis.title`에 담습니다. 제목이 없으면 빈 문자열입니다.
- 문서는 `RETRIEVAL_DOCUMENT`, 검색어는 `RETRIEVAL_QUERY`로 임베딩합니다. 두 호출은 같은 모델과 출력 차원을 사용합니다. 기본값은 `models/gemini-embedding-001`, 768차원입니다.
- 재분석하면 같은 `bookmark_id`의 제목·요약·벡터를 갱신하고 기존 스페이스 위치는 유지합니다. 위치 변경은 [PATCH API](vector-deletion.md)가 담당합니다. 이미 기록한 최초 저장 시각은 유지하고 기존 행의 `saved_at`이 NULL이면 요청값으로 채웁니다.
- 임베딩 생성·저장 실패 시 변경을 롤백하거나 건너뛰고 분석 성공 콜백을 보냅니다. 분석 자체가 실패하면 벡터를 쓰지 않고 실패 콜백을 보냅니다.

```json
{
  "bookmark_id": 123,
  "analysis_request_id": "4f1c2b0e-8a1d-4c55-9a77-2f0c1e6b9d3a",
  "status": "SUCCESS",
  "analysis": {"title": "리액트 비교", "summary": "요약", "category": "개발", "tags": ["React"]}
}
```

실패 콜백은 `bookmark_id`, `analysis_request_id`, `status: "FAILED"`를 보냅니다. 네트워크 오류·5xx는 기존처럼 재시도하고, 3xx·4xx는 재시도하지 않습니다.

## 재분석 순서와 배포

`bookmark_analysis_requests`에는 북마크별 최신 접수 UUID를 기록합니다. 벡터를 저장하는 트랜잭션에서 해당 행을 잠근 뒤 요청 UUID가 같은지 확인하므로, 먼저 접수된 분석이 늦게 끝나도 최신 벡터를 덮어쓸 수 없습니다. 다른 worker도 같은 DB 기록을 확인합니다. 대체된 분석의 콜백도 원래 UUID를 포함해 보내며 Spring이 무시합니다. 최신 분석이 실패한 경우에는 기존 벡터를 유지합니다.

UUID에는 요청 생성 순서가 없으므로 여기서 최신은 **AI의 DB 등록 순서**입니다. Spring이 서로 다른 분석 요청을 생성 순서와 다르게 전달하는 상황까지 판별하려면 순서 번호 등 별도 계약이 필요합니다.

기존 DB는 [004 마이그레이션](../sql/004_track_analysis_requests.sql)을 먼저 적용합니다. 새 DB의 001에도 같은 테이블이 포함돼 있습니다. Spring이 요청 ID를 필수로 검사하므로 AI와 Spring의 새 요청·콜백 형식을 함께 배포합니다. 삭제·이동은 [별도 API](vector-deletion.md)로 처리하며 이 브랜치에는 #16의 분석 변경도 함께 반영돼 있습니다.

저장 후 Spring이 접근 권한을 확인한 스페이스 ID를 검색 요청에 전달합니다.

```json
{"query": "리액트", "space_ids": [7]}
```

`POST /api/v1/ai/search`는 목록 안의 후보만 반환합니다. 빈 목록의 결과는 빈 배열입니다.

## 테스트

[DB 설정](../sql/README.md)에 따라 pgvector가 설치된 전용 DB의 `TEST_DATABASE_URL`을 지정합니다.

```sh
python -m pip install -r requirements-test.txt
python -m unittest discover -s tests -v
```

`test_analyze_search.py`는 운영 FastAPI 앱의 분석·검색 라우트와 PostgreSQL 저장소를 연결해 테스트합니다. 외부 HTTP 응답과 Gemini 모델 응답은 고정해 재현할 수 있습니다.

실제 Gemini 검증은 앱 설정과 유효한 `GOOGLE_API_KEY`가 있는 환경에서 아래 명령으로 실행합니다. 운영 어댑터로 문서와 검색어를 각각 한 번 호출해 벡터를 검증하고 모델 ID, 두 길이, 코사인 유사도를 출력합니다. 현재 DB 스키마와 맞는 길이는 둘 다 768입니다.

```sh
python -m scripts.check_gemini_embeddings
```
