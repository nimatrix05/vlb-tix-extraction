"""Request bodies (obs-contract-v2, accepts v1). Validation errors are reported per row, never for the whole batch."""
from __future__ import annotations

import datetime as dt
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import ids

SNAKE = r"^[a-z][a-z0-9_]{0,79}$"
REFERENCE_LEVELS = ("current_book", "author", "earlier_book", "series", "comparison_title", "publisher", "other",
                    "unknown")
SECTION_STATUS = Literal["complete", "partial", "failed", "absent"]


class BookRef(BaseModel):
    model_config = ConfigDict(extra="ignore")
    isbn13: Optional[str] = Field(None, validation_alias="isbn13")
    isbn: Optional[str] = None                      # v1 name; ISBN-10 or EAN, normalised to isbn13
    asin: Optional[str] = None

    @model_validator(mode="after")
    def _ids(self):
        self.isbn13 = ids.isbn13(self.isbn13 or self.isbn)
        self.asin = ids.asin(self.asin)
        if not self.isbn13 and not self.asin:
            raise ValueError("isbn13 oder asin ist erforderlich")
        return self


class ObservationIn(BookRef):
    producer: Optional[str] = None                  # must match the token's producer; v1 rows take the token's
    source_type: str = Field(pattern=SNAKE)
    source_id: Optional[str] = Field(None, max_length=200)
    source_url: Optional[str] = Field(None, max_length=1000)
    section: Optional[str] = Field(None, max_length=120)
    snapshot_date: Optional[dt.date] = None         # DATE the fact was seen; default: date of collected_at (UTC)
    collected_at: dt.datetime
    available_at: Optional[dt.date] = None
    attribute: str = Field(pattern=SNAKE)
    value: Any
    evidence_text: Optional[str] = None
    reference_level: Optional[str] = None
    method: Optional[str] = Field(None, pattern=SNAKE)
    extraction_method: Optional[str] = None         # v1 name of method
    method_version: Optional[str] = Field(None, max_length=120)
    ambiguity: Optional[str] = Field(None, max_length=60)
    review_status: Literal["candidate", "verified", "rejected"] = "candidate"
    extracted_at: Optional[dt.datetime] = None
    schema_version: Literal["obs-contract-v2", "obs-contract-v1"] = "obs-contract-v1"

    @field_validator("available_at", mode="before")
    @classmethod
    def _date_only(cls, v):
        return v[:10] if isinstance(v, str) else v

    @model_validator(mode="after")
    def _rules(self):
        if self.value is None:
            raise ValueError("value ist erforderlich")
        if self.collected_at.tzinfo is None:
            self.collected_at = self.collected_at.replace(tzinfo=dt.timezone.utc)
        if self.extracted_at is not None and self.extracted_at.tzinfo is None:
            self.extracted_at = self.extracted_at.replace(tzinfo=dt.timezone.utc)
        self.snapshot_date = self.snapshot_date or self.collected_at.astimezone(dt.timezone.utc).date()
        if self.reference_level is not None and self.reference_level not in REFERENCE_LEVELS:
            raise ValueError(f"reference_level muss eines davon sein: {', '.join(REFERENCE_LEVELS)}")
        self.method = self.method or (self.extraction_method or "").strip().lower() or None
        if self.schema_version == "obs-contract-v2":
            missing = [k for k in ("producer", "source_id", "method", "method_version") if not getattr(self, k)]
            if missing:
                raise ValueError(f"obs-contract-v2 braucht {', '.join(missing)}")
        else:                                      # v1 defaults
            self.method = self.method or "unknown"
            self.method_version = self.method_version or f"{self.method}|v1"
            self.source_id = self.source_id or f"{self.isbn13 or self.asin}@{self.collected_at.isoformat()}"
        if self.evidence_text and len(self.evidence_text) > 1000:
            self.evidence_text = self.evidence_text[:1000]
        return self


class BatchIn(BaseModel):
    observations: list[dict]                        # validated row by row, so one bad row doesn't block the batch


class CoverageIn(BookRef):
    producer: Optional[str] = None
    snapshot_date: dt.date
    sections: dict[str, SECTION_STATUS]
    items_total: Optional[int] = Field(None, ge=0)
    items_read: Optional[int] = Field(None, ge=0)
    gemini_mode: Optional[str] = Field(None, max_length=40)
    versions: dict[str, str] = Field(default_factory=dict)


class CoverageBatchIn(BaseModel):
    coverage: list[dict]


class BookIn(BookRef):
    title: Optional[str] = Field(None, max_length=500)
    author: Optional[str] = Field(None, max_length=500)
    publisher: Optional[str] = Field(None, max_length=300)
    release_date: Optional[dt.date] = None

    @field_validator("release_date", mode="before")
    @classmethod
    def _german_date(cls, v):
        if isinstance(v, str) and len(v) == 10 and v[2] == "." and v[5] == ".":
            return f"{v[6:]}-{v[3:5]}-{v[:2]}"     # 30.12.2026 -> 2026-12-30
        return v


class BooksIn(BaseModel):
    books: list[dict]
