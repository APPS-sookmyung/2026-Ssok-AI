# app/config.py
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings, extra="ignore"):
    GOOGLE_API_KEY: str
    DATABASE_URL: str
    # text-embedding-004는 Google Gemini API에서 서비스 종료되어
    # gemini-embedding-001로 교체했습니다. EMBEDDING_DIM(768)은 그대로 두고
    # 호출 시 output_dimensionality로 맞춥니다 (기본 출력은 3072차원).
    EMBEDDING_MODEL: str = "models/gemini-embedding-001"
    EMBEDDING_DIM: int = 768

    # 이전 .env와 호환되는 설정. 실제 콜백 수신처는 SPRING_CALLBACK_BASE_URL로 고정합니다.
    CALLBACK_ALLOWED_HOSTS: str = ""
    # Spring → AI 벡터 삭제·이동 요청에 사용하는 공유 시크릿
    VECTOR_DELETE_SECRET: SecretStr | None = None

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")


settings = Settings()
