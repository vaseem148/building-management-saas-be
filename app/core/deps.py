"""FastAPI dependencies: the caller's identity, role guards and the tenant-scoped session."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ForbiddenError, UnauthorizedError
from app.core.security import decode_access_token
from app.core.services import Services, get_services
from app.core.tenancy import MANAGER_ROLES, Principal, Role

_bearer = HTTPBearer(auto_error=False, description="Access token from POST /api/auth/login")


def services_dep() -> Services:
    return get_services()


AppServices = Annotated[Services, Depends(services_dep)]


async def get_principal(
    request: Request,
    services: AppServices,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    if credentials is None:
        raise UnauthorizedError("Sign in to continue", code="AUTH_REQUIRED")
    try:
        claims = decode_access_token(credentials.credentials, secret=services.settings.jwt_secret)
    except jwt.ExpiredSignatureError as exc:
        raise UnauthorizedError("Your session has expired", code="TOKEN_EXPIRED") from exc
    except (jwt.PyJWTError, ValueError) as exc:
        raise UnauthorizedError("Invalid access token", code="INVALID_TOKEN") from exc
    principal = claims.principal
    request.state.user_id = str(principal.user_id)
    request.state.org_id = str(principal.org_id) if principal.org_id else None
    return principal


CurrentPrincipal = Annotated[Principal, Depends(get_principal)]


def require_roles(*roles: Role) -> Callable[[Principal], Awaitable[Principal]]:
    allowed = frozenset(roles)

    async def dependency(principal: CurrentPrincipal) -> Principal:
        if principal.role not in allowed:
            raise ForbiddenError("You do not have access to this area", code="ROLE_FORBIDDEN")
        return principal

    return dependency


ManagerPrincipal = Annotated[Principal, Depends(require_roles(*MANAGER_ROLES))]
StaffPrincipal = Annotated[
    Principal,
    Depends(require_roles(Role.ORG_ADMIN, Role.PROPERTY_MANAGER, Role.TECHNICIAN, Role.SECURITY_GUARD)),
]
GuardPrincipal = Annotated[
    Principal, Depends(require_roles(Role.SECURITY_GUARD, Role.ORG_ADMIN, Role.PROPERTY_MANAGER))
]
ResidentPrincipal = Annotated[Principal, Depends(require_roles(Role.RESIDENT))]
OrgAdminPrincipal = Annotated[Principal, Depends(require_roles(Role.ORG_ADMIN))]
TechnicianPrincipal = Annotated[Principal, Depends(require_roles(Role.TECHNICIAN))]
SuperAdminPrincipal = Annotated[Principal, Depends(require_roles(Role.SUPER_ADMIN))]


async def get_tenant_db(principal: CurrentPrincipal, services: AppServices) -> AsyncIterator[AsyncSession]:
    """A session whose every transaction runs as `binaya_app` with the caller's tenant context."""
    async with services.db.tenant_session(principal) as session:
        yield session


TenantDB = Annotated[AsyncSession, Depends(get_tenant_db)]
