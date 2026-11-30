-- pgvector 확장 및 임베딩 테이블
-- 실행 전 EMBEDDING_DIM(아래 vector(768)) 이 실제 모델 출력 차원과 같은지 반드시 확인할 것.

CREATE EXTENSION IF NOT EXISTS vector;

-- 영구 삭제한 북마크를 늦은 분석이 다시 저장하지 못하게 합니다.
-- 기존 배포의 스페이스 삭제 기록도 계속 보호합니다.
CREATE TABLE IF NOT EXISTS vector_deletions (
    scope TEXT NOT NULL CHECK (scope IN ('bookmark', 'space')),
    target_id BIGINT NOT NULL CHECK (target_id > 0),
    PRIMARY KEY (scope, target_id)
);

-- 벡터 생성 전 접수한 최신 분석 요청. UUID 자체에는 시간 순서가 없습니다.
CREATE TABLE IF NOT EXISTS bookmark_analysis_requests (
    bookmark_id BIGINT PRIMARY KEY,
    analysis_request_id UUID NOT NULL
);

CREATE TABLE IF NOT EXISTS content_vectors (
    bookmark_id BIGINT PRIMARY KEY,          -- 스프링 메인 DB의 북마크 PK
    space_id    BIGINT NOT NULL,             -- 개인/팀 스페이스 구분 (검색 격리용)
    embedding   vector(768) NOT NULL,
    title       TEXT,                        -- 검색용 제목 (기존 행은 NULL)
    summary     TEXT,                        -- 검색용 요약
    saved_at    TIMESTAMPTZ,                  -- 실제 북마크 저장 시각, 기본값 없음
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_content_vectors_space
    ON content_vectors (space_id);

CREATE INDEX IF NOT EXISTS idx_content_vectors_saved_at
    ON content_vectors (saved_at);

-- 코사인 거리 기준 ANN 인덱스.
-- 데이터가 쌓인 뒤에 만들 예정
-- CREATE INDEX idx_content_vectors_embedding
--     ON content_vectors USING hnsw (embedding vector_cosine_ops);
