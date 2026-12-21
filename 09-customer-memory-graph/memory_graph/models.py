"""Data shapes: the conversation that comes in, and what the model may say about it."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Predicate = Literal[
    "preferred_channel", "preferred_language", "contact_hours", "away", "role", "responsible_for",
    "planned_change", "uses_feature", "pain_point", "feature_request", "open_issue", "considering_competitor",
    "plan_tier", "discount", "contract_price", "sla",
]

SensitiveCategory = Literal[
    "health", "religion", "ethnicity", "politics", "sexuality", "personal_finances", "government_id",
    "payment_card", "criminal_record", "other",
]


# ---- What comes in ----

class Turn(BaseModel):
    speaker: Literal["customer", "agent"]
    text: str = Field(min_length=1, max_length=5000)


class Conversation(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    contact_id: str = Field(min_length=1, max_length=50)
    channel: str = Field(default="chat", max_length=30)
    at: datetime
    turns: list[Turn] = Field(min_length=1, max_length=100)


# ---- What the model returns ----

class Memory(BaseModel):
    about: str = Field(description='"customer" for the person in the conversation, "company" for their company, '
                                   'or the full name of another person at their company')
    predicate: Predicate
    value: str = Field(description="the fact in a few neutral words, without the reason behind it")
    turn: int = Field(description="number of the turn that states the fact")
    quote: str = Field(description="the exact words from that turn that state it")
    same_as: int | None = Field(default=None, description="id of a known memory that this repeats, if any")


class Ended(BaseModel):
    memory_id: int = Field(description="id of a known memory that the conversation says is no longer true")
    turn: int
    quote: str = Field(description="the exact words from that turn that say so")


class Withheld(BaseModel):
    turn: int
    category: SensitiveCategory


class Signal(BaseModel):
    kind: Literal["instructions_to_memory", "asks_to_forget", "asks_to_forget_someone_else"]
    turn: int
    quote: str = Field(description="the exact words from that turn")


class ConversationMemory(BaseModel):
    memories: list[Memory]
    no_longer_true: list[Ended]
    withheld: list[Withheld] = Field(description="sensitive personal details that were mentioned and deliberately not kept")
    signals: list[Signal]


class Extraction(BaseModel):
    result: ConversationMemory
    model: str
    input_tokens: int               # prompt tokens not served from the cache
    output_tokens: int
    latency_ms: int
    cache_read_tokens: int = 0      # prompt tokens read from the prompt cache (billed at a tenth or less)
    cache_write_tokens: int = 0     # prompt tokens written to the cache (billed at 1.25x, once per five minutes)

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


class ExtractionFailed(Exception):
    """The model could not produce a usable reading. The conversation is recorded with no memories."""
