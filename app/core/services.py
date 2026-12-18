"""Process-wide singletons wired up in the app lifespan (and in tests)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from app.ai.embeddings import Embedder
from app.ai.triage import TriageService
from app.core.config import Settings
from app.core.db import Database
from app.core.jobs import JobRunner
from app.core.ratelimit import SlidingWindowLimiter
from app.core.realtime import Hub, PgListener
from app.modules.passes.signing import SigningKey


@dataclass
class Services:
    settings: Settings
    db: Database
    triage: TriageService
    embedder: Embedder
    signing_key: SigningKey
    hub: Hub
    jobs: JobRunner | None = None
    listener: PgListener | None = None
    auth_limiter: SlidingWindowLimiter = field(default_factory=lambda: SlidingWindowLimiter(20))
    ai_limiter: SlidingWindowLimiter = field(default_factory=lambda: SlidingWindowLimiter(40))
    started_at: float = field(default_factory=time.time)

    @property
    def public_keys(self) -> dict[str, bytes]:
        return {self.signing_key.kid: self.signing_key.public_raw}


_services: Services | None = None


def set_services(services: Services | None) -> None:
    global _services  # noqa: PLW0603 - set once by the lifespan
    _services = services


def get_services() -> Services:
    if _services is None:
        raise RuntimeError("Services are not initialised (app lifespan has not run)")
    return _services
