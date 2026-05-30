"""SQLAlchemy модели для базы данных бота."""

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    """Базовый класс для всех моделей."""
    pass


# --- Перечисления (Enums) ---

class OrderStatus(str, enum.Enum):
    """Статусы заказа."""
    COLLECTING = "collecting"
    CALCULATED = "calculated"
    CONFIRMED = "confirmed"
    HANDED_TO_OPERATOR = "handed_to_operator"


class PackagingType(str, enum.Enum):
    """Тип упаковки."""
    BOX = "box"
    PAPER = "paper"


class MessageRole(str, enum.Enum):
    """Роль автора сообщения."""
    USER = "user"
    ASSISTANT = "assistant"


# --- Модели ---

class Order(Base):
    """Заказ на упаковку подарка."""

    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    telegram_username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[OrderStatus] = mapped_column(
        Enum(OrderStatus), default=OrderStatus.COLLECTING, nullable=False
    )
    packaging_type: Mapped[PackagingType | None] = mapped_column(
        Enum(PackagingType), nullable=True
    )

    # Подарок
    gift_name: Mapped[str | None] = mapped_column(String(500), nullable=True)
    gift_shape: Mapped[str | None] = mapped_column(String(20), nullable=True)  # regular / irregular

    # Размеры подарка
    gift_length_cm: Mapped[float | None] = mapped_column(Float, nullable=True)
    gift_width_cm: Mapped[float | None] = mapped_column(Float, nullable=True)
    gift_height_cm: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Количество
    quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Способ упаковки: wrap_only / box_only / box_and_wrap
    packaging_option: Mapped[str | None] = mapped_column(String(50), nullable=True)

    # Выбранная коробка
    selected_box_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    selected_box_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    box_design: Mapped[str | None] = mapped_column(String(100), nullable=True)

    # Склад: taganka / plyushchikha / any
    warehouse: Mapped[str | None] = mapped_column(String(50), nullable=True)

    # Цены
    price_retail: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_from_30: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_from_100: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Детали заказа
    recipient_gender: Mapped[str | None] = mapped_column(String(50), nullable=True)
    occasion: Mapped[str | None] = mapped_column(String(255), nullable=True)
    extra_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Выбор ленты и бумаги
    selected_ribbon: Mapped[str | None] = mapped_column(String(100), nullable=True)
    selected_paper: Mapped[str | None] = mapped_column(String(100), nullable=True)

    # Контакт, который клиент оставил вручную, если у него нет @username.
    # Может быть телефоном, ником в другом мессенджере или просто именем.
    manual_contact: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Аналитика отваливания: на каком шаге клиент в последний раз был активен,
    # когда сработало уведомление в чат отвалившихся.
    last_step: Mapped[str | None] = mapped_column(String(50), nullable=True)
    last_activity_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    notified_abandoned: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default="false"
    )
    abandon_reason: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # Временные метки
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    # Связь с логом сообщений
    messages: Mapped[list["MessageLog"]] = relationship(back_populates="order")


class MessageLog(Base):
    """Лог сообщений между ботом и пользователем."""

    __tablename__ = "messages_log"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id"), nullable=True
    )
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    role: Mapped[MessageRole] = mapped_column(Enum(MessageRole), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    # Связь с заказом
    order: Mapped[Order | None] = relationship(back_populates="messages")
