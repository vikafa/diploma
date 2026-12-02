from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    database_url: SecretStr = SecretStr("postgresql://localhost/stroykai")
    yandex_api_key: SecretStr = SecretStr("")
    yandex_folder_id: str = ""
    yandex_model: str = "yandexgpt-5.1"
    yandex_doc_model: str = "text-search-doc/latest"
    yandex_query_model: str = "text-search-query/latest"
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_staff_chat_id: int = 0
    telegram_staff_user_id: int = 0
    session_secret: SecretStr = SecretStr("")
    cookie_secure: bool = False
    request_timeout: float = 60.0
    max_pending_per_session: int = 5
    max_requests_per_hour: int = 60

    @property
    def yandex_configured(self) -> bool:
        return bool(self.yandex_folder_id and self.yandex_api_key.get_secret_value())

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token.get_secret_value() and self.telegram_staff_chat_id
                    and self.telegram_staff_user_id)


settings = Settings()
