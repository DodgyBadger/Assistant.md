"""System database maintenance request and result contracts."""

from pydantic import BaseModel, ConfigDict


class SystemDatabaseInfo(BaseModel):
    name: str
    description: str


class SystemDatabaseBackupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    database: str | None = None


class SystemDatabaseBackupInfo(BaseModel):
    database: str
    path: str | None = None
    error: str | None = None


class SystemDatabaseBackupResponse(BaseModel):
    success: bool
    message: str
    backups: list[SystemDatabaseBackupInfo]
