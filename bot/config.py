"""Конфигурация приложения через pydantic-settings."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Настройки бота, загружаются из .env файла."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
    )

    # Telegram
    TELEGRAM_BOT_TOKEN: str

    # OpenAI
    OPENAI_API_KEY: str

    # Мой склад
    MOYSKLAD_TOKEN: str

    # База данных
    DATABASE_URL: str

    # ID чата оператора для уведомлений
    OPERATOR_CHAT_ID: int


settings = Settings()
