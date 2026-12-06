"""Backup review source (task 2.17): redacted only, newer than the last fetch, strictly validated."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from src.core.db import Review
from src.weekly_loop import review_backup as rb
from src.weekly_loop.review_backup import (
    BackupUnavailable,
    load_backup,
    save_backup,
    usable_backup,
)
from src.weekly_loop.review_redactor import RedactedReview

NOW = datetime(2026, 12, 7, 3, 30, tzinfo=UTC)
SAVED = NOW - timedelta(hours=2)


def red(n: int, text: str = "charges are far too high for small trades") -> RedactedReview:
    return RedactedReview(
        synthetic_review_id=f"rev-{n}",
        hashed_store_id=f"hash-{n}",
        rating=2,
        text_redacted=text,
        review_date=date(2026, 12, 5),
        created_at=datetime(2026, 12, 5, 10, 0, tzinfo=UTC),
    )


def write(path, **override):
    payload = {
        "version": 1,
        "saved_at": SAVED.isoformat(),
        "reviews": [
            {
                "hashed_store_id": "h1",
                "rating": 3,
                "review_date": "2026-12-05",
                "created_at": "2026-12-05T10:00:00+00:00",
                "text": "slow app on weekends",
            }
        ],
    }
    payload.update(override)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class TestSaveAndLoad:
    def test_round_trip(self, tmp_path):
        path = tmp_path / "b.json"
        assert save_backup(path, [red(1), red(2)], SAVED) == 2
        backup = load_backup(path)
        assert backup.saved_at == SAVED and len(backup.reviews) == 2
        first = backup.reviews[0]
        assert (first.hashed_store_id, first.rating, first.review_date) == (
            "hash-1",
            2,
            date(2026, 12, 5),
        )
        assert first.content == "charges are far too high for small trades"

    def test_the_file_holds_no_raw_identity_or_synthetic_id(self, tmp_path):
        path = tmp_path / "b.json"
        save_backup(path, [red(1)], SAVED)
        data = json.loads(path.read_text(encoding="utf-8"))
        assert set(data["reviews"][0]) == {
            "hashed_store_id",
            "rating",
            "review_date",
            "created_at",
            "text",
        }
        assert "rev-1" not in path.read_text(
            encoding="utf-8"
        )  # the synthetic ID is created on ingest

    def test_a_naive_save_time_is_refused(self, tmp_path):
        with pytest.raises(ValueError):
            save_backup(tmp_path / "b.json", [red(1)], datetime(2026, 12, 7))

    def test_creates_the_folder(self, tmp_path):
        path = tmp_path / "data" / "b.json"
        save_backup(path, [red(1)], SAVED)
        assert path.is_file()


class TestInvalidFiles:
    def code(self, path) -> str:
        with pytest.raises(BackupUnavailable) as exc:
            load_backup(path)
        return exc.value.code

    def test_missing(self, tmp_path):
        assert self.code(tmp_path / "nope.json") == "missing"

    @pytest.mark.parametrize("content", ["", "not json", "[1, 2]", "{"])
    def test_unreadable_or_wrong_shape(self, tmp_path, content):
        path = tmp_path / "b.json"
        path.write_text(content, encoding="utf-8")
        assert self.code(path) in ("unreadable", "malformed")

    def test_unsupported_version(self, tmp_path):
        assert self.code(write(tmp_path / "b.json", version=2)) == "unsupported_version"

    def test_naive_or_bad_save_time(self, tmp_path):
        assert self.code(write(tmp_path / "b.json", saved_at="2026-12-07T01:00:00")) == "malformed"
        assert self.code(write(tmp_path / "b.json", saved_at="yesterday")) == "malformed"

    @pytest.mark.parametrize(
        "bad",
        [
            {
                "hashed_store_id": "h",
                "rating": 6,
                "review_date": "2026-12-05",
                "created_at": "2026-12-05T10:00:00+00:00",
                "text": "x y",
            },
            {
                "hashed_store_id": "h",
                "rating": True,
                "review_date": "2026-12-05",
                "created_at": "2026-12-05T10:00:00+00:00",
                "text": "x y",
            },
            {
                "hashed_store_id": "h",
                "rating": 3,
                "review_date": "2026-12-05",
                "created_at": "2026-12-05T10:00:00+00:00",
                "text": "   ",
            },
            {
                "hashed_store_id": "",
                "rating": 3,
                "review_date": "2026-12-05",
                "created_at": "2026-12-05T10:00:00+00:00",
                "text": "x y",
            },
            {
                "hashed_store_id": "h",
                "rating": 3,
                "review_date": "5 Dec",
                "created_at": "2026-12-05T10:00:00+00:00",
                "text": "x y",
            },
            {
                "hashed_store_id": "h",
                "rating": 3,
                "review_date": "2026-12-05",
                "created_at": "2026-12-05T10:00:00",
                "text": "x y",
            },
            {"rating": 3, "text": "missing fields"},
        ],
    )
    def test_a_bad_review_rejects_the_whole_file(self, tmp_path, bad):
        assert self.code(write(tmp_path / "b.json", reviews=[bad])) == "malformed"

    def test_too_many_reviews(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rb, "MAX_REVIEWS", 1)
        row = {
            "hashed_store_id": "h",
            "rating": 3,
            "review_date": "2026-12-05",
            "created_at": "2026-12-05T10:00:00+00:00",
            "text": "x y",
        }
        assert (
            self.code(write(tmp_path / "b.json", reviews=[row, {**row, "hashed_store_id": "h2"}]))
            == "too_large"
        )


class TestUsable:
    async def test_used_when_the_database_has_nothing_yet(self, db_session, tmp_path):
        backup, why = await usable_backup(db_session, write(tmp_path / "b.json"), NOW)
        assert why == "used" and backup is not None and len(backup.reviews) == 1

    async def test_used_when_newer_than_the_last_ingested_review(self, db_session, tmp_path):
        db_session.add(
            Review(
                synthetic_review_id="r",
                hashed_store_id="h",
                rating=1,
                text_redacted="x y",
                review_date=date(2026, 12, 1),
                ingested_on=SAVED - timedelta(days=1),
            )
        )
        await db_session.flush()
        backup, why = await usable_backup(db_session, write(tmp_path / "b.json"), NOW)
        assert why == "used" and backup is not None

    @pytest.mark.parametrize("delta", [timedelta(0), timedelta(hours=1)])
    async def test_not_used_when_not_newer_than_the_last_fetch(self, db_session, tmp_path, delta):
        db_session.add(
            Review(
                synthetic_review_id="r",
                hashed_store_id="h",
                rating=1,
                text_redacted="x y",
                review_date=date(2026, 12, 1),
                ingested_on=SAVED + delta,
            )
        )
        await db_session.flush()
        assert await usable_backup(db_session, write(tmp_path / "b.json"), NOW) == (
            None,
            "not_newer",
        )

    async def test_not_used_when_dated_in_the_future(self, db_session, tmp_path):
        future = (NOW + timedelta(days=2)).isoformat()
        assert await usable_backup(
            db_session, write(tmp_path / "b.json", saved_at=future), NOW
        ) == (None, "saved_in_the_future")

    async def test_not_used_when_empty(self, db_session, tmp_path):
        assert await usable_backup(db_session, write(tmp_path / "b.json", reviews=[]), NOW) == (
            None,
            "empty",
        )

    async def test_missing_and_unreadable_give_their_code(self, db_session, tmp_path):
        assert await usable_backup(db_session, tmp_path / "none.json", NOW) == (None, "missing")
        bad = tmp_path / "bad.json"
        bad.write_text("nope", encoding="utf-8")
        assert await usable_backup(db_session, bad, NOW) == (None, "unreadable")
