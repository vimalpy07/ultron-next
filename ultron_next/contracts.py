"""Validation shared by the HTTP, interaction, planning and voice layers."""
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import memory


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


Scope = Annotated[str, Field(pattern=r"^(personal|project/[a-z0-9_-]{1,40})$")]


class Correction(Payload):
    scope: Scope
    text: str = Field(min_length=1, max_length=500)

    @field_validator("text")
    @classmethod
    def validate_text(cls, value):
        if any(not c.isprintable() for c in value) or re.search(
            r"(?i)password|passcode|private key|api[ _-]?key|bearer\s|secret|token\b|sk-[a-z0-9]{12,}",
            memory.folded(value)
        ):
            raise ValueError("Unsafe text")
        return value


class Note(Correction):
    kind: Literal["preference", "experience", "fact", "procedure", "goal", "intention", "unfinished"]
