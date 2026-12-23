"""Request/response shapes. These must match frontend/lib/types.ts exactly."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


# ---------- auth ----------
class Credentials(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6)

    @field_validator("password")
    @classmethod
    def _bcrypt_limit(cls, v: str) -> str:
        if len(v.encode()) > 72:  # bcrypt only uses the first 72 bytes
            raise ValueError("Password must be at most 72 bytes")
        return v


class AuthResponse(BaseModel):
    access_token: str
    email: str


# ---------- books ----------
class Progress(BaseModel):
    """Where a processing book is: stage name, a short message, optional done/total."""
    stage: str
    message: str
    done: int | None = None
    total: int | None = None


class BookOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)  # build from ORM objects

    id: uuid.UUID
    title: str
    status: Literal["processing", "ready", "failed"]
    summary: str | None
    error: str | None
    created_at: datetime
    progress: Progress | None = None
    # Which chat model wrote the summary. "fake-chat" = offline test stand-in
    # (not a real summary); null for books summarized before this was recorded.
    summary_model: str | None = None


# ---------- Q&A ----------
class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    # The frontend sends crypto.randomUUID(); accept any short safe id.
    session_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")

    @field_validator("question")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Question must not be empty")
        return v.strip()


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    session_id: str
    question: str
    answer: str
    created_at: datetime


# ---------- frontend logs ----------
class ClientLog(BaseModel):
    context: str = Field(default="", max_length=200)
    message: str = Field(default="", max_length=2000)
    url: str = Field(default="", max_length=500)
