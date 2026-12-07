"""Explicit preview/apply contracts for chat image retention."""

from pydantic import BaseModel, Field


class ImageTrimRequest(BaseModel):
    vault_name: str
    older_than_days: int | None = Field(default=30, ge=1, le=36500)
    dry_run: bool = True
    preview_token: str | None = None


class ImageTrimResponse(BaseModel):
    preview_token: str
    eligible_originals: int
    reclaimable_bytes: int
    protected_originals: int
    affected_sessions: int
    image_occurrences: int
    removed_originals: int
    removed_bytes: int
    message: str


class ImageDatabaseCompactResponse(BaseModel):
    before_bytes: int
    after_bytes: int
    reclaimed_bytes: int
    message: str
