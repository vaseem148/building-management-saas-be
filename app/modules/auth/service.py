"""Sign-in, rotating refresh tokens with reuse detection, WebSocket tickets and invites."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utcnow
from app.core.errors import ForbiddenError, NotFoundError, UnauthorizedError
from app.core.security import (
    DUMMY_PASSWORD_HASH,
    create_access_token,
    hash_password,
    new_opaque_token,
    password_needs_rehash,
    sha256_hex,
    verify_password,
)
from app.core.services import Services
from app.core.tenancy import Principal, Role
from app.modules.auth.models import RefreshToken, User, WsTicket
from app.modules.auth.schemas import AuthSession, InviteInfo, UserOut
from app.modules.orgs.models import Organization, OrgStatus
from app.modules.property.models import Invite, Tower, Unit, UnitResident, UserTower


@dataclass(frozen=True, slots=True)
class AuthResult:
    session: AuthSession
    refresh_token: str


async def build_principal(session: AsyncSession, user: User) -> Principal:
    """Resolves the tower scope the user's tokens (and therefore RLS) will carry."""
    if user.role in (Role.SUPER_ADMIN, Role.ORG_ADMIN):
        return Principal(
            user_id=user.id, org_id=user.org_id, role=user.role, name=user.name, all_towers=user.role == Role.ORG_ADMIN
        )
    if user.role == Role.RESIDENT:
        rows = (
            await session.execute(
                select(UnitResident.unit_id, Unit.tower_id)
                .join(Unit, Unit.id == UnitResident.unit_id)
                .where(UnitResident.user_id == user.id)
                .order_by(Unit.number)
            )
        ).all()
        return Principal(
            user_id=user.id,
            org_id=user.org_id,
            role=user.role,
            name=user.name,
            tower_ids=tuple(dict.fromkeys(row.tower_id for row in rows)),
            unit_ids=tuple(row.unit_id for row in rows),
        )
    towers = (
        await session.execute(
            select(UserTower.tower_id).where(UserTower.user_id == user.id).order_by(UserTower.tower_id)
        )
    ).scalars()
    return Principal(user_id=user.id, org_id=user.org_id, role=user.role, name=user.name, tower_ids=tuple(towers))


async def _issue_refresh_token(
    session: AsyncSession, services: Services, user_id: uuid.UUID, family_id: uuid.UUID, user_agent: str | None
) -> str:
    plain = new_opaque_token()
    session.add(
        RefreshToken(
            user_id=user_id,
            family_id=family_id,
            token_hash=sha256_hex(plain),
            expires_at=utcnow() + timedelta(days=services.settings.refresh_token_ttl_days),
            user_agent=(user_agent or "")[:255] or None,
        )
    )
    return plain


def _session_for(services: Services, user: User, principal: Principal) -> AuthSession:
    token, ttl = create_access_token(
        principal, secret=services.settings.jwt_secret, ttl_seconds=services.settings.access_token_ttl_seconds
    )
    return AuthSession(access_token=token, expires_in=ttl, user=UserOut.model_validate(user))


async def _check_org_active(session: AsyncSession, user: User) -> None:
    if user.org_id is None:
        return
    org = await session.get(Organization, user.org_id)
    if org is None or org.status == OrgStatus.SUSPENDED:
        raise ForbiddenError("This organisation's account is suspended", code="ORG_SUSPENDED")


async def login(services: Services, email: str, password: str, user_agent: str | None) -> AuthResult:
    async with services.db.system_session() as session:
        user = (
            await session.execute(select(User).where(func.lower(User.email) == email.strip().lower()))
        ).scalar_one_or_none()
        # Verify against a dummy hash for unknown emails so response time does not leak accounts.
        valid = await asyncio.to_thread(verify_password, user.password_hash if user else DUMMY_PASSWORD_HASH, password)
        if user is None or not valid:
            raise UnauthorizedError("Email or password is incorrect", code="INVALID_CREDENTIALS")
        if not user.is_active:
            raise ForbiddenError("This account has been deactivated", code="ACCOUNT_DISABLED")
        await _check_org_active(session, user)
        if password_needs_rehash(user.password_hash):
            user.password_hash = await asyncio.to_thread(hash_password, password)
        user.last_login_at = utcnow()
        principal = await build_principal(session, user)
        refresh = await _issue_refresh_token(session, services, user.id, uuid.uuid4(), user_agent)
        await session.commit()
    return AuthResult(session=_session_for(services, user, principal), refresh_token=refresh)


async def refresh(services: Services, presented: str | None, user_agent: str | None) -> AuthResult:
    if not presented:
        raise UnauthorizedError("Sign in to continue", code="NO_SESSION")
    now = utcnow()
    async with services.db.system_session() as session:
        token = (
            await session.execute(
                select(RefreshToken).where(RefreshToken.token_hash == sha256_hex(presented)).with_for_update()
            )
        ).scalar_one_or_none()
        if token is None or token.revoked_at is not None or token.expires_at <= now:
            raise UnauthorizedError("Your session has ended, please sign in again", code="SESSION_ENDED")
        # For a moment a used token still works: the answer that carried its successor is lost when a
        # page is reloaded while it loads, and two tabs can refresh at the same time.
        grace = timedelta(seconds=services.settings.refresh_reuse_grace_seconds)
        if token.rotated_at is not None and now - token.rotated_at > grace:
            # An old token came back long after rotation: treat it as stolen, end the whole chain.
            await session.execute(
                update(RefreshToken)
                .where(RefreshToken.family_id == token.family_id, RefreshToken.revoked_at.is_(None))
                .values(revoked_at=now)
            )
            await session.commit()
            raise UnauthorizedError(
                "This session was ended for your security, please sign in again", code="REFRESH_REUSED"
            )
        user = await session.get(User, token.user_id)
        if user is None or not user.is_active:
            raise UnauthorizedError("Your session has ended, please sign in again", code="SESSION_ENDED")
        await _check_org_active(session, user)
        token.rotated_at = token.rotated_at or now
        plain = await _issue_refresh_token(session, services, user.id, token.family_id, user_agent)
        principal = await build_principal(session, user)
        await session.commit()
    return AuthResult(session=_session_for(services, user, principal), refresh_token=plain)


async def logout(services: Services, presented: str | None) -> None:
    if not presented:
        return
    async with services.db.system_session() as session:
        family = (
            await session.execute(
                select(RefreshToken.family_id).where(RefreshToken.token_hash == sha256_hex(presented))
            )
        ).scalar_one_or_none()
        if family is not None:
            await session.execute(
                update(RefreshToken)
                .where(RefreshToken.family_id == family, RefreshToken.revoked_at.is_(None))
                .values(revoked_at=utcnow())
            )
            await session.commit()


async def create_ws_ticket(services: Services, principal: Principal) -> str:
    plain = new_opaque_token(24)
    async with services.db.system_session() as session:
        session.add(
            WsTicket(
                token_hash=sha256_hex(plain),
                user_id=principal.user_id,
                expires_at=utcnow() + timedelta(seconds=services.settings.ws_ticket_ttl_seconds),
            )
        )
        await session.commit()
    return plain


async def consume_ws_ticket(services: Services, plain: str) -> Principal | None:
    """Atomically marks the ticket used; a second attempt (replay) finds nothing."""
    async with services.db.system_session() as session:
        user_id = (
            await session.execute(
                text(
                    "UPDATE ws_tickets SET used_at = now() WHERE token_hash = :hash AND used_at IS NULL"
                    " AND expires_at > now() RETURNING user_id"
                ),
                {"hash": sha256_hex(plain)},
            )
        ).scalar_one_or_none()
        if user_id is None:
            await session.rollback()
            return None
        user = await session.get(User, user_id)
        if user is None or not user.is_active:
            await session.rollback()
            return None
        principal = await build_principal(session, user)
        await session.commit()
    return principal


async def get_invite(services: Services, token: str) -> tuple[Invite, InviteInfo]:
    async with services.db.system_session() as session:
        row = (
            await session.execute(
                select(Invite, Unit, Tower, Organization)
                .join(Unit, Unit.id == Invite.unit_id)
                .join(Tower, Tower.id == Unit.tower_id)
                .join(Organization, Organization.id == Invite.org_id)
                .where(Invite.token_hash == sha256_hex(token))
            )
        ).first()
    if row is None:
        raise NotFoundError("This invite link is invalid or was already used", code="INVITE_NOT_FOUND")
    invite, unit, tower, org = row
    if invite.accepted_at is not None:
        raise NotFoundError("This invite link is invalid or was already used", code="INVITE_NOT_FOUND")
    info = InviteInfo(
        email=invite.email,
        name=invite.name,
        organization=org.name,
        tower_name=tower.name,
        tower_name_ar=tower.name_ar,
        unit_number=unit.number,
        relation=invite.relation.value,
        expired=invite.expires_at <= utcnow(),
    )
    return invite, info


async def accept_invite(
    services: Services, token: str, *, password: str, name: str | None, phone: str | None, user_agent: str | None
) -> AuthResult:
    password_hash = await asyncio.to_thread(hash_password, password)
    async with services.db.system_session() as session:
        invite = (
            await session.execute(select(Invite).where(Invite.token_hash == sha256_hex(token)).with_for_update())
        ).scalar_one_or_none()
        if invite is None or invite.accepted_at is not None:
            raise NotFoundError("This invite link is invalid or was already used", code="INVITE_NOT_FOUND")
        if invite.expires_at <= utcnow():
            raise ForbiddenError(
                "This invite has expired, ask your building manager for a new one", code="INVITE_EXPIRED"
            )
        existing = (
            await session.execute(select(User).where(func.lower(User.email) == invite.email.lower()))
        ).scalar_one_or_none()
        if existing is not None:
            raise ForbiddenError("An account with this email already exists, please sign in", code="EMAIL_TAKEN")
        user = User(
            org_id=invite.org_id,
            email=invite.email.lower(),
            password_hash=password_hash,
            name=name or invite.name,
            phone=phone,
            role=Role.RESIDENT,
        )
        session.add(user)
        await session.flush()
        session.add(
            UnitResident(org_id=invite.org_id, unit_id=invite.unit_id, user_id=user.id, relation=invite.relation)
        )
        invite.accepted_at = utcnow()
        await session.flush()
        principal = await build_principal(session, user)
        refresh_token = await _issue_refresh_token(session, services, user.id, uuid.uuid4(), user_agent)
        await session.commit()
    return AuthResult(session=_session_for(services, user, principal), refresh_token=refresh_token)
