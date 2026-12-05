"""Shared pytest fixtures for Чат БК tests."""

from __future__ import annotations

from pathlib import Path

import pytest

FIXTURES_DIR = Path(__file__).parent / "fixtures"
WHATSAPP_FIXTURES_DIR = FIXTURES_DIR / "whatsapp"


@pytest.fixture
def whatsapp_fixtures_dir() -> Path:
    return WHATSAPP_FIXTURES_DIR


@pytest.fixture
def wa_android_ru_dir() -> Path:
    return WHATSAPP_FIXTURES_DIR / "android_ru"


@pytest.fixture
def wa_android_en_dir() -> Path:
    return WHATSAPP_FIXTURES_DIR / "android_en"


@pytest.fixture
def wa_ios_ru_zip() -> Path:
    return WHATSAPP_FIXTURES_DIR / "Чат WhatsApp с Даша.zip"


@pytest.fixture
def wa_ios_en_dir() -> Path:
    return WHATSAPP_FIXTURES_DIR / "ios_en"


@pytest.fixture
def wa_invalid_txt() -> Path:
    return WHATSAPP_FIXTURES_DIR / "invalid_not_whatsapp.txt"
