import uuid
from datetime import UTC, date, datetime, time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _parse_document_datetime(value: object) -> object:
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=UTC)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        for fmt in ("%d-%m-%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(stripped, fmt).replace(tzinfo=UTC)
            except ValueError:
                continue
    return value


class DocumentLinkCreate(BaseModel):
    source_system: str = Field(..., min_length=1, max_length=50)
    external_document_id: str = Field(..., min_length=1, max_length=150)
    document_name: str = Field(..., min_length=1, max_length=250)
    document_version: str = Field(..., min_length=1, max_length=50)
    upload_dt: datetime
    access_url: str = Field(..., min_length=1)
    source_reference: str | None = Field(default=None, max_length=500)
    notes: str | None = None
    created_by: str | None = Field(default=None, max_length=150)

    @field_validator("upload_dt", mode="before")
    @classmethod
    def parse_upload_dt(cls, value: object) -> object:
        return _parse_document_datetime(value)


class DocumentLinkUpdate(BaseModel):
    source_system: str | None = Field(default=None, min_length=1, max_length=50)
    external_document_id: str | None = Field(default=None, min_length=1, max_length=150)
    document_name: str | None = Field(default=None, min_length=1, max_length=250)
    document_version: str | None = Field(default=None, min_length=1, max_length=50)
    upload_dt: datetime | None = None
    access_url: str | None = Field(default=None, min_length=1)
    source_reference: str | None = Field(default=None, max_length=500)
    notes: str | None = None
    modified_by: str | None = Field(default=None, max_length=150)

    @field_validator("upload_dt", mode="before")
    @classmethod
    def parse_upload_dt(cls, value: object) -> object:
        return _parse_document_datetime(value)


class DocumentLinkResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    document_link_id: uuid.UUID
    asset_id: uuid.UUID | None = None
    release_id: uuid.UUID | None = None
    source_system: str
    external_document_id: str
    document_name: str
    document_version: str
    upload_dt: datetime
    access_url: str
    source_reference: str | None = None
    notes: str | None = None
    created_by: str | None = None
    created_dt: datetime | None = None
    modified_by: str | None = None
    modified_dt: datetime | None = None
    asset_name: str | None = None
    asset_code: str | None = None
    release_version: str | None = None


class ApiResponse(BaseModel):
    success: bool
    message: str
    data: Any | None = None
