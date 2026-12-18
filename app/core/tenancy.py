"""Who is calling: the authenticated principal and the tenant scope derived from it.

The principal is decoded from the access token. Its org and tower scope are written into the
database transaction (see `app.core.db`), where PostgreSQL row-level security enforces them.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from enum import StrEnum


class Role(StrEnum):
    SUPER_ADMIN = "super_admin"
    ORG_ADMIN = "org_admin"
    PROPERTY_MANAGER = "property_manager"
    TECHNICIAN = "technician"
    SECURITY_GUARD = "security_guard"
    RESIDENT = "resident"


STAFF_ROLES = frozenset({Role.ORG_ADMIN, Role.PROPERTY_MANAGER, Role.TECHNICIAN, Role.SECURITY_GUARD})
MANAGER_ROLES = frozenset({Role.ORG_ADMIN, Role.PROPERTY_MANAGER})


@dataclass(frozen=True, slots=True)
class Principal:
    user_id: uuid.UUID
    org_id: uuid.UUID | None
    role: Role
    name: str = ""
    all_towers: bool = False
    tower_ids: tuple[uuid.UUID, ...] = field(default_factory=tuple)
    unit_ids: tuple[uuid.UUID, ...] = field(default_factory=tuple)

    @property
    def tower_scope(self) -> str:
        """Value for the `app.tower_scope` setting: '*' or a comma-separated list of tower ids."""
        if self.all_towers:
            return "*"
        return ",".join(str(tower_id) for tower_id in self.tower_ids)

    @property
    def is_manager(self) -> bool:
        return self.role in MANAGER_ROLES

    def can_access_tower(self, tower_id: uuid.UUID) -> bool:
        return self.all_towers or tower_id in self.tower_ids
