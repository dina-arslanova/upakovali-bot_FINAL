"""Тесты анализатора подарков (analyze_gift) с мокированием ответа OpenAI."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.utils import gpt


@pytest.fixture(autouse=True)
def _clear_analysis_cache():
    """Чистим кеш разбора между тестами, иначе кеш отдаёт результат первого теста."""
    gpt._analysis_cache.clear()
    yield
    gpt._analysis_cache.clear()


def _fake_openai_response(payload: dict):
    """Собирает mock-объект AsyncOpenAI, возвращающий payload как ответ модели."""
    message = MagicMock()
    message.content = json.dumps(payload, ensure_ascii=False)
    choice = MagicMock()
    choice.message = message
    completion = MagicMock()
    completion.choices = [choice]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=completion)
    return client


# --- Тесты _parse_analysis_response (без сети) ---

class TestParseAnalysisResponse:
    def test_valid_with_dims(self):
        raw = '{"shape": "regular", "dimensions": [30, 20, 15], "gift_name": "книга"}'
        result = gpt._parse_analysis_response(raw)
        assert result == {
            "shape": "regular",
            "dimensions": (30.0, 20.0, 15.0),
            "gift_name": "книга",
            "quantity": None,
        }

    def test_valid_without_dims(self):
        raw = '{"shape": "irregular", "dimensions": null, "gift_name": "бутылка"}'
        assert gpt._parse_analysis_response(raw) == {
            "shape": "irregular",
            "dimensions": None,
            "gift_name": "бутылка",
            "quantity": None,
        }

    def test_unknown_shape_with_quantity(self):
        raw = (
            '{"shape": "unknown", "dimensions": null, '
            '"gift_name": null, "quantity": 50}'
        )
        assert gpt._parse_analysis_response(raw) == {
            "shape": "unknown",
            "dimensions": None,
            "gift_name": None,
            "quantity": 50,
        }

    def test_regular_without_name_returns_none(self):
        raw = '{"shape": "regular", "dimensions": null, "gift_name": null}'
        assert gpt._parse_analysis_response(raw) is None

    def test_markdown_wrapped(self):
        raw = '```json\n{"shape": "regular", "dimensions": null, "gift_name": "книга"}\n```'
        result = gpt._parse_analysis_response(raw)
        assert result is not None
        assert result["shape"] == "regular"

    def test_invalid_shape_returns_none(self):
        raw = '{"shape": "weird", "dimensions": null, "gift_name": "x"}'
        assert gpt._parse_analysis_response(raw) is None

    def test_empty_gift_name_returns_none(self):
        raw = '{"shape": "regular", "dimensions": null, "gift_name": ""}'
        assert gpt._parse_analysis_response(raw) is None

    def test_malformed_json_returns_none(self):
        assert gpt._parse_analysis_response("это не json") is None

    def test_invalid_dims_length_drops_dims(self):
        raw = '{"shape": "regular", "dimensions": [10, 20], "gift_name": "x"}'
        result = gpt._parse_analysis_response(raw)
        assert result["dimensions"] is None
        assert result["gift_name"] == "x"

    def test_negative_dims_drops_dims(self):
        raw = '{"shape": "regular", "dimensions": [10, -5, 3], "gift_name": "x"}'
        result = gpt._parse_analysis_response(raw)
        assert result["dimensions"] is None


# --- Интеграционные тесты analyze_gift с мок-GPT ---

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_text, gpt_payload, expected_shape, expected_dims, expected_name",
    [
        (
            "картину 50 30 5",
            {"shape": "regular", "dimensions": [50, 30, 5], "gift_name": "картина"},
            "regular", (50.0, 30.0, 5.0), "картина",
        ),
        (
            "бутылку шампанского",
            {"shape": "irregular", "dimensions": None, "gift_name": "шампанское"},
            "irregular", None, "шампанское",
        ),
        (
            "телефону размером 15 7 1",
            {"shape": "regular", "dimensions": [15, 7, 1], "gift_name": "телефон"},
            "regular", (15.0, 7.0, 1.0), "телефон",
        ),
        (
            "мягкой игрушке",
            {"shape": "irregular", "dimensions": None, "gift_name": "мягкая игрушка"},
            "irregular", None, "мягкая игрушка",
        ),
        (
            "блендер 25 20 35",
            {"shape": "regular", "dimensions": [25, 20, 35], "gift_name": "блендер"},
            "regular", (25.0, 20.0, 35.0), "блендер",
        ),
    ],
)
async def test_analyze_gift_cases(
    user_text, gpt_payload, expected_shape, expected_dims, expected_name,
):
    with patch("bot.utils.gpt.AsyncOpenAI", return_value=_fake_openai_response(gpt_payload)):
        result = await gpt.analyze_gift(user_text)

    assert result["shape"] == expected_shape
    assert result["dimensions"] == expected_dims
    assert result["gift_name"] == expected_name


@pytest.mark.asyncio
async def test_analyze_gift_falls_back_on_invalid_json():
    """Если GPT вернул мусор — получаем безопасный fallback."""
    bad_payload = "не json"

    message = MagicMock()
    message.content = bad_payload
    choice = MagicMock()
    choice.message = message
    completion = MagicMock()
    completion.choices = [choice]
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=completion)

    with patch("bot.utils.gpt.AsyncOpenAI", return_value=client):
        result = await gpt.analyze_gift("всякое")

    assert result == {
        "shape": "irregular",
        "dimensions": None,
        "gift_name": "всякое",
        "quantity": None,
    }


@pytest.mark.asyncio
async def test_analyze_gift_falls_back_on_api_error():
    """Исключение при обращении к API → fallback без краша."""
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=RuntimeError("network down"))

    with patch("bot.utils.gpt.AsyncOpenAI", return_value=client):
        result = await gpt.analyze_gift("картина")

    assert result["shape"] == "irregular"
    assert result["dimensions"] is None
    assert result["gift_name"] == "картина"


@pytest.mark.asyncio
async def test_analyze_gift_uses_cache():
    """Повторный вызов для того же текста не должен обращаться к API."""
    payload = {"shape": "regular", "dimensions": None, "gift_name": "книга"}
    client = _fake_openai_response(payload)

    with patch("bot.utils.gpt.AsyncOpenAI", return_value=client):
        await gpt.analyze_gift("книгу")
        await gpt.analyze_gift("книгу")

    assert client.chat.completions.create.await_count == 1
