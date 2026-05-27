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

    # ID отдельного чата для аналитики отвалившихся клиентов
    # (тех, кто дошёл до выбора дизайна, но не подтвердил заказ).
    # Если не задан — фича отключена.
    ABANDONED_CHAT_ID: int | None = None


settings = Settings()
