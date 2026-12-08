"""Helpers for capturing and restoring translation state in batch rollbacks.

A rollback must restore the *content and review state* of the translation
that was current before the replace batch, while still treating later
edits/reviews as later work. Snapshots are JSON-safe so they can be stored
in :class:`django.db.models.JSONField`.
"""

from typing import Any

from django.utils.dateparse import parse_datetime


# Fields that define the review/status state of a Translation.
REVIEW_STATE_FIELDS = (
    "approved",
    "approved_user_id",
    "approved_date",
    "rejected",
    "rejected_user_id",
    "rejected_date",
    "pretranslated",
    "fuzzy",
)


def iso_datetime(value) -> str | None:
    """Return an ISO-8601 string for a datetime (or ``None``)."""
    if value is None:
        return None
    return value.isoformat()


def parse_snapshot_datetime(value: str | None):
    """Parse an ISO-8601 string produced by :func:`iso_datetime`."""
    if not value:
        return None
    return parse_datetime(value)


def translation_snapshot(translation) -> dict[str, Any]:
    """Capture the content and review state of a Translation instance.

    Must be called *before* the batch mutates the old translation (or on the
    freshly built batch translation after its fields were set).
    """
    return {
        "string": translation.string,
        "value": translation.value,
        "properties": translation.properties,
        "user_id": translation.user_id,
        "date": iso_datetime(translation.date),
        "active": translation.active,
        **{
            field: (
                iso_datetime(getattr(translation, field))
                if field.endswith("_date")
                else getattr(translation, field)
            )
            for field in REVIEW_STATE_FIELDS
        },
    }


def review_state_fingerprint(snapshot: dict[str, Any]) -> tuple:
    """A hashable representation of the content + review state."""
    return (
        snapshot.get("string"),
        _canonical_json(snapshot.get("value")),
        _canonical_json(snapshot.get("properties")),
        snapshot.get("approved"),
        snapshot.get("approved_user_id"),
        snapshot.get("approved_date"),
        snapshot.get("rejected"),
        snapshot.get("rejected_user_id"),
        snapshot.get("rejected_date"),
        snapshot.get("pretranslated"),
        snapshot.get("fuzzy"),
        snapshot.get("active"),
    )


def _canonical_json(value: Any) -> str:
    import json

    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
