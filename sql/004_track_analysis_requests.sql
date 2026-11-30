-- 기존 DB에 최신 접수 분석 요청 기록을 추가합니다.
-- 003은 별도 삭제 PR(#17)의 마이그레이션 번호로 남겨 둡니다.
BEGIN;

CREATE TABLE IF NOT EXISTS bookmark_analysis_requests (
    bookmark_id BIGINT PRIMARY KEY,
    analysis_request_id UUID NOT NULL
);

COMMIT;
