"""Shared application settings loaded from environment / .env."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    google_api_key: str = ""
    gemini_api_key: str = ""
    openai_api_key: str = ""
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    public_base_url: str = ""
    email_upload_base_url: str = ""
    resend_api_key: str = ""
    resend_from_email: str = "onboarding@resend.dev"
    uploads_dir: str = "uploads"


settings = Settings()
