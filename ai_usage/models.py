"""Normalized data structures for AI provider usage and reset windows."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class QuotaWindow:
    id: str
    label: str
    used_percent: float | None = None
    remaining_percent: float | None = None
    used_amount: float | None = None
    total_amount: float | None = None
    unit: str = "%"
    resets_at: str | None = None
    window_seconds: int | None = None
    note: str | None = None


@dataclass
class DetailItem:
    label: str
    value: str


@dataclass
class ActionItem:
    id: str
    label: str
    kind: str = "oauth"


@dataclass
class ProviderStatus:
    id: str
    name: str
    status: str  # "ok" | "partial" | "needs_auth" | "unavailable" | "error"
    updated_at: str
    plan: str | None = None
    account: str | None = None
    windows: list[QuotaWindow] = field(default_factory=list)
    details: list[DetailItem] = field(default_factory=list)
    actions: list[ActionItem] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
