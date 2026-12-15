"""统一本地时钟测试。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app import __version__
from app.clock import local_now, local_today, now_text, parse_tz_offset, tz_offset_label


def test_default_offset_is_utc_plus_8(monkeypatch):
    monkeypatch.delenv("BOOKING_TZ_OFFSET", raising=False)
    assert parse_tz_offset() == timedelta(hours=8)
    assert tz_offset_label() == "+08:00"


def test_offset_formats_and_negative(monkeypatch):
    monkeypatch.setenv("BOOKING_TZ_OFFSET", "-05:30")
    assert parse_tz_offset() == -timedelta(hours=5, minutes=30)
    assert tz_offset_label() == "-05:30"
    assert tz_offset_label("+0800") == "+08:00"
    assert parse_tz_offset("+14:59") == timedelta(hours=14, minutes=59)


@pytest.mark.parametrize("bad", ["8", "UTC+8", "+15:00", "+08:60", "x"])
def test_invalid_offset_rejected(monkeypatch, bad):
    monkeypatch.setenv("BOOKING_TZ_OFFSET", bad)
    with pytest.raises(ValueError):
        parse_tz_offset()


def test_local_now_and_today_follow_offset(monkeypatch):
    monkeypatch.setenv("BOOKING_TZ_OFFSET", "+00:00")
    utc = local_now()
    monkeypatch.setenv("BOOKING_TZ_OFFSET", "+08:00")
    shanghai = local_now()
    assert shanghai.tzinfo is None
    assert abs((shanghai - utc) - timedelta(hours=8)) < timedelta(seconds=1)
    before = local_now().date()
    today = local_today()
    after = local_now().date()
    assert today in (before, after)


def test_now_text_accepts_explicit_moment(monkeypatch):
    monkeypatch.setenv("BOOKING_TZ_OFFSET", "+08:00")
    moment = datetime(2026, 1, 2, 3, 4, 5)
    assert now_text(moment) == "2026-01-02 03:04:05"
    assert now_text() == local_now().strftime("%Y-%m-%d %H:%M:%S")


def test_health_reports_version_and_timezone(app):
    resp = app.test_client().get("/health")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["version"] == __version__
    assert data["timezone"] == "UTC+08:00"
    assert "server_time" in data
