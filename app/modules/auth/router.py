from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, Request, Response
from sqlalchemy import select

from app.core.deps import AppServices, CurrentPrincipal, TenantDB
from app.core.errors import RateLimitedError, UnauthorizedError
from app.core.ratelimit import client_ip
from app.core.schemas import Message
from app.core.services import Services
from app.core.tenancy import Role
from app.modules.auth import service
from app.modules.auth.models import User
from app.modules.auth.schemas import (
    AcceptInviteRequest,
    AuthSession,
    InviteInfo,
    LoginRequest,
    MeOut,
    OrgBrief,
    TowerBrief,
    UnitBrief,
    UserOut,
    WsTicketOut,
)
from app.modules.orgs.models import Organization
from app.modules.property.models import Tower, Unit, UnitResident

router = APIRouter(prefix="/api/auth", tags=["auth"])
realtime_router = APIRouter(prefix="/api/realtime", tags=["realtime"])

REFRESH_COOKIE = "binaya_rt"
COOKIE_PATH = "/api/auth"


def _auth_rate_limit(request: Request, services: AppServices) -> None:
    if not services.auth_limiter.hit(f"auth:{client_ip(request)}"):
        raise RateLimitedError("Too many sign-in attempts, please wait a minute and try again")


AuthRateLimit = Depends(_auth_rate_limit)


def _set_refresh_cookie(response: Response, services: Services, token: str) -> None:
    response.set_cookie(
        REFRESH_COOKIE,
        token,
        max_age=services.settings.refresh_token_ttl_days * 86400,
        path=COOKIE_PATH,
        httponly=True,
        secure=services.settings.secure_cookies,
        samesite="lax",
    )


def _clear_refresh_cookie(response: Response, services: Services) -> None:
    response.delete_cookie(
        REFRESH_COOKIE, path=COOKIE_PATH, httponly=True, secure=services.settings.secure_cookies, samesite="lax"
    )


RefreshCookie = Annotated[str | None, Cookie(alias=REFRESH_COOKIE, include_in_schema=False)]


@router.post("/login", response_model=AuthSession, dependencies=[AuthRateLimit])
async def login(body: LoginRequest, request: Request, response: Response, services: AppServices) -> AuthSession:
    """Signs in and sets the httpOnly refresh cookie. The access token lives 15 minutes."""
    result = await service.login(services, body.email, body.password, request.headers.get("user-agent"))
    _set_refresh_cookie(response, services, result.refresh_token)
    return result.session


@router.post("/refresh", response_model=AuthSession, dependencies=[AuthRateLimit])
async def refresh(
    request: Request, response: Response, services: AppServices, refresh_token: RefreshCookie = None
) -> AuthSession:
    """Rotates the refresh cookie and returns a new access token. Replaying an old cookie revokes
    every session in its chain."""
    result = await service.refresh(services, refresh_token, request.headers.get("user-agent"))
    _set_refresh_cookie(response, services, result.refresh_token)
    return result.session


@router.post("/logout", response_model=Message)
async def logout(response: Response, services: AppServices, refresh_token: RefreshCookie = None) -> Message:
    await service.logout(services, refresh_token)
    _clear_refresh_cookie(response, services)
    return Message(message="Signed out")


@router.get("/me", response_model=MeOut)
async def me(principal: CurrentPrincipal, db: TenantDB, services: AppServices) -> MeOut:
    """The signed-in user with the organisation, towers and units in their scope."""
    if principal.role == Role.SUPER_ADMIN:
        # The platform admin belongs to no tenant, so their row is only visible to the system role.
        async with services.db.system_session() as system:
            admin = await system.get(User, principal.user_id)
        if admin is None:
            raise UnauthorizedError("Your session has ended, please sign in again", code="SESSION_ENDED")
        return MeOut(user=UserOut.model_validate(admin), organization=None, towers=[], units=[], skills=[])
    user = await db.get(User, principal.user_id)
    if user is None:
        raise UnauthorizedError("Your session has ended, please sign in again", code="SESSION_ENDED")
    org = await db.get(Organization, user.org_id) if user.org_id else None
    towers = (await db.execute(select(Tower).order_by(Tower.name))).scalars().all()
    units = (
        await db.execute(
            select(Unit, Tower, UnitResident.relation)
            .join(Tower, Tower.id == Unit.tower_id)
            .join(UnitResident, UnitResident.unit_id == Unit.id)
            .where(UnitResident.user_id == principal.user_id)
            .order_by(Unit.number)
        )
    ).all()
    return MeOut(
        user=UserOut.model_validate(user),
        organization=OrgBrief(id=org.id, name=org.name, plan=org.plan.value) if org else None,
        towers=[TowerBrief.model_validate(tower) for tower in towers],
        units=[
            UnitBrief(
                id=unit.id,
                number=unit.number,
                floor=unit.floor,
                tower_id=tower.id,
                tower_name=tower.name,
                tower_name_ar=tower.name_ar,
                relation=relation.value,
            )
            for unit, tower, relation in units
        ],
        skills=list(user.skills or []),
    )


@router.get("/invites/{token}", response_model=InviteInfo)
async def invite_info(token: str, services: AppServices) -> InviteInfo:
    """Public: what an invite link is for, so the page can greet the resident."""
    _, info = await service.get_invite(services, token)
    return info


@router.post("/invites/{token}/accept", response_model=AuthSession, dependencies=[AuthRateLimit])
async def accept_invite(
    token: str, body: AcceptInviteRequest, request: Request, response: Response, services: AppServices
) -> AuthSession:
    result = await service.accept_invite(
        services,
        token,
        password=body.password,
        name=body.name,
        phone=body.phone,
        user_agent=request.headers.get("user-agent"),
    )
    _set_refresh_cookie(response, services, result.refresh_token)
    return result.session


@realtime_router.post("/ticket", response_model=WsTicketOut)
async def ws_ticket(principal: CurrentPrincipal, services: AppServices) -> WsTicketOut:
    """A single-use ticket (valid 30 s) for opening the WebSocket at /api/ws?ticket=...

    Browsers cannot send an Authorization header on a WebSocket, and the API's cookies are
    third-party from the web app's origin, so the authenticated REST call mints a ticket instead.
    """
    ticket = await service.create_ws_ticket(services, principal)
    return WsTicketOut(ticket=ticket, expires_in=services.settings.ws_ticket_ttl_seconds)
