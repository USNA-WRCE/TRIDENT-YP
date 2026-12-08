"""Authentication and authorization module for TRIDENT YP Ground Station.

Provides JWT-based token authentication, user management, and permission checking
via SQLite backend.
"""
import hashlib
import hmac
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Set

import jwt
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine, Column, String, Boolean, DateTime, Integer, ForeignKey, UniqueConstraint
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, relationship, selectinload, Session

# Configuration
DB_PATH = Path(os.getenv("AUTH_DB_PATH", "/data/auth.db"))
JWT_SECRET = os.getenv("JWT_SECRET", "yp-dev-secret-change-me")
JWT_ALGORITHM = "HS256"
JWT_EXPIRATION_MINUTES = int(os.getenv("JWT_EXPIRATION_MINUTES", "1440"))  # 24 hours

# Permission definitions: hierarchy and what each level includes
# Each successive level includes the permissions granted to the previous one.
_PERMISSION_ADDITIONS = {
    "view_only": ["read_telemetry", "read_vehicle_status"],
    "waypoint_command": ["send_waypoint", "send_rtb", "set_vehicle_mode", "cancel_sar", "arm_disarm"],
    "mission_planning": ["create_mission", "upload_mission", "search_grid"],
    "man_overboard": ["trigger_mob"],
    "admin": ["manage_sitl", "manage_users", "manage_settings", "manage_video_streams", "control_cameras", "rc_override"],
}
PERMISSION_LEVELS: dict[str, list[str]] = {}
_granted_permissions: list[str] = []
for _level, _permissions in _PERMISSION_ADDITIONS.items():
    _granted_permissions.extend(_permissions)
    PERMISSION_LEVELS[_level] = _granted_permissions.copy()
VALID_PERMISSIONS = frozenset(permission for level in PERMISSION_LEVELS.values() for permission in level)

# Database setup
Base = declarative_base()
engine = create_engine(f"sqlite:///{DB_PATH}", echo=False)
SessionLocal = sessionmaker(bind=engine)


class User(Base):
    """User account with authentication credentials."""
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True)
    username = Column(String(50), unique=True, nullable=False, index=True)
    password_hash = Column(String(256), nullable=False)
    active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    last_login = Column(DateTime(timezone=True), nullable=True)
    
    # Relationships
    permissions = relationship("UserPermission", cascade="all, delete-orphan", back_populates="user")
    
    def has_permission(self, permission: str) -> bool:
        """Check if user has a specific permission."""
        if not self.active:
            return False
        return any(p.permission == permission for p in self.permissions)
    
    def has_any_permission(self, permissions: Set[str]) -> bool:
        """Check if user has any of the given permissions."""
        if not self.active:
            return False
        user_perms = {p.permission for p in self.permissions}
        return bool(user_perms & permissions)
    
    def get_permissions(self) -> Set[str]:
        """Return set of all user permissions."""
        if not self.active:
            return set()
        return {p.permission for p in self.permissions}


class UserPermission(Base):
    """Permission assignment to a user."""
    __tablename__ = "user_permissions"
    __table_args__ = (UniqueConstraint("user_id", "permission", name="uq_user_permission"),)
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    permission = Column(String(50), nullable=False)
    
    # Relationships
    user = relationship("User", back_populates="permissions")


class ServiceToken(Base):
    """Long-lived API token bound to a service-account user; revocable by jti."""
    __tablename__ = "service_tokens"

    id = Column(Integer, primary_key=True)
    name = Column(String(40), unique=True, nullable=False, index=True)
    username = Column(String(50), nullable=False)
    jti = Column(String(64), unique=True, nullable=False, index=True)
    created_by = Column(String(50), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked = Column(Boolean, default=False, nullable=False)


def init_database() -> None:
    """Initialize the SQLite database with schema. Creates default admin if needed."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(engine)
    
    # Create default admin user if no users exist
    session = SessionLocal()
    try:
        if session.query(User).count() == 0:
            admin_user = User(
                username="admin",
                password_hash=hash_password("admin"),
                active=True
            )
            session.add(admin_user)
            session.flush()
            
            # Assign all admin permissions
            for permission in PERMISSION_LEVELS["admin"]:
                perm = UserPermission(user_id=admin_user.id, permission=permission)
                session.add(perm)
            
            session.commit()
            print("[AUTH] Created default admin user (username=admin, password=admin). CHANGE THIS IMMEDIATELY!")

        # Backfill: users provisioned before `arm_disarm` existed already have
        # waypoint_command-tier access (send_waypoint) but are missing the new
        # permission since it was never granted retroactively.
        for user in session.query(User).options(selectinload(User.permissions)).all():
            granted = {p.permission for p in user.permissions}
            if "send_waypoint" in granted and "arm_disarm" not in granted:
                session.add(UserPermission(user_id=user.id, permission="arm_disarm"))
                print(f"[AUTH] Backfilled 'arm_disarm' permission for existing user '{user.username}'")
            if "manage_users" in granted and "rc_override" not in granted:
                session.add(UserPermission(user_id=user.id, permission="rc_override"))
                print(f"[AUTH] Backfilled 'rc_override' permission for existing user '{user.username}'")
            if "manage_video_streams" in granted and "control_cameras" not in granted:
                session.add(UserPermission(user_id=user.id, permission="control_cameras"))
                print(f"[AUTH] Backfilled 'control_cameras' permission for existing user '{user.username}'")
        session.commit()
    finally:
        session.close()


def get_db_session() -> Session:
    """Get a new database session."""
    return SessionLocal()


def hash_password(password: str) -> str:
    """Hash a password using SHA256."""
    salt = secrets.token_hex(16)
    pwd_hash = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100000)
    return f"{salt}${pwd_hash.hex()}"


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a password against its hash."""
    try:
        salt, pwd_hash = password_hash.split("$")
        computed_hash = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100000)
        return hmac.compare_digest(computed_hash.hex(), pwd_hash)
    except (ValueError, AttributeError):
        return False


def create_access_token(username: str) -> str:
    """Create a JWT access token for a user."""
    now = datetime.now(timezone.utc)
    expiration = now + timedelta(minutes=JWT_EXPIRATION_MINUTES)
    
    payload = {
        "sub": username,
        "iat": now,
        "exp": expiration,
        "jti": secrets.token_urlsafe(16),  # JWT ID for revocation support
    }
    
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> Optional[dict]:
    """Decode and validate a JWT token. Returns token payload or None if invalid."""
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.InvalidTokenError:
        return None


def get_current_user(token: Optional[str]) -> Optional[User]:
    """Get the current user from a JWT token."""
    if not token:
        return None
    
    payload = decode_token(token)
    if not payload:
        return None
    
    username = payload.get("sub")
    if not username:
        return None

    service_token_name = None
    session = get_db_session()
    try:
        if payload.get("typ") == "service":
            record = session.query(ServiceToken).filter_by(jti=str(payload.get("jti") or "")).first()
            if not record or record.revoked or record.username != username:
                return None
            service_token_name = record.name
        user = (
            session.query(User)
            .options(selectinload(User.permissions))
            .filter_by(username=username)
            .first()
        )
        if user:
            # WebSocket handlers retain this instance after the session closes.
            # Materialize the relationship so permission checks cannot lazy-load.
            list(user.permissions)
            user.service_token_name = service_token_name
        return user
    finally:
        session.close()


SERVICE_TOKEN_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
SERVICE_USER_PREFIX = "svc-"
MAX_SERVICE_TOKEN_DAYS = 3650


def create_service_token(
    name: str,
    created_by: Optional[str],
    permissions: Optional[Set[str]] = None,
    expires_days: int = 365,
    owner_username: Optional[str] = None,
) -> tuple[bool, str, Optional[str], Optional[datetime], Optional[str], list[str]]:
    """Create a revocable long-lived token (either tied to an existing user or a new svc-<name> account).
    Returns (ok, message, token, expires_at, username, permissions_list).
    """
    if not SERVICE_TOKEN_NAME_PATTERN.match(name):
        return False, "name must be 1-40 characters of letters, digits, '_' or '-'", None, None, None, []
    if not 1 <= expires_days <= MAX_SERVICE_TOKEN_DAYS:
        return False, f"expires_days must be between 1 and {MAX_SERVICE_TOKEN_DAYS}", None, None, None, []

    session = get_db_session()
    try:
        stale = session.query(ServiceToken).filter_by(name=name, revoked=True).first()
        if stale:
            session.delete(stale)
            session.flush()
        if session.query(ServiceToken).filter_by(name=name).first():
            return False, f"Service account '{name}' already exists", None, None, None, []

        if owner_username:
            user = (
                session.query(User)
                .options(selectinload(User.permissions))
                .filter_by(username=owner_username)
                .first()
            )
            if not user:
                return False, f"User '{owner_username}' not found", None, None, None, []
            username = user.username
            granted_list = sorted(p.permission for p in user.permissions)
        else:
            granted = permissions or set()
            invalid = granted - VALID_PERMISSIONS
            if invalid:
                return False, f"Invalid permissions: {', '.join(sorted(invalid))}", None, None, None, []
            username = f"{SERVICE_USER_PREFIX}{name}"
            if session.query(User).filter_by(username=username).first():
                return False, f"Service account '{name}' already exists", None, None, None, []
            user = User(username=username, password_hash=hash_password(secrets.token_urlsafe(48)), active=True)
            session.add(user)
            session.flush()
            for permission in sorted(granted):
                session.add(UserPermission(user_id=user.id, permission=permission))
            granted_list = sorted(granted)

        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(days=expires_days)
        jti = secrets.token_urlsafe(24)
        session.add(ServiceToken(name=name, username=username, jti=jti, created_by=created_by, expires_at=expires_at))
        session.commit()
        token = jwt.encode(
            {"sub": username, "typ": "service", "iat": now, "exp": expires_at, "jti": jti},
            JWT_SECRET, algorithm=JWT_ALGORITHM,
        )
        return True, f"Service account '{username}' created", token, expires_at, username, granted_list
    except Exception as error:
        session.rollback()
        return False, f"Error creating service token: {error}", None, None, None, []
    finally:
        session.close()


def _encode_service_token(record: ServiceToken) -> str:
    """Deterministically reconstruct the JWT string for a stored ServiceToken."""
    iat = record.created_at
    if iat and iat.tzinfo is None:
        iat = iat.replace(tzinfo=timezone.utc)
    exp = record.expires_at
    if exp and exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return jwt.encode(
        {"sub": record.username, "typ": "service", "iat": iat, "exp": exp, "jti": record.jti},
        JWT_SECRET, algorithm=JWT_ALGORITHM,
    )


def list_service_tokens(for_username: Optional[str] = None, include_token: bool = False) -> list[dict]:
    """List service tokens. Optionally filter to a single owner and/or include reconstructed token values."""
    session = get_db_session()
    try:
        query = session.query(ServiceToken)
        if for_username:
            query = query.filter(
                (ServiceToken.username == for_username) | (ServiceToken.created_by == for_username)
            )
        records = query.order_by(ServiceToken.created_at).all()
        items = []
        for record in records:
            entry = {
                "name": record.name,
                "username": record.username,
                "created_by": record.created_by,
                "created_at": record.created_at.isoformat() if record.created_at else None,
                "expires_at": record.expires_at.isoformat() if record.expires_at else None,
                "revoked": record.revoked,
            }
            if include_token and not record.revoked:
                entry["token"] = _encode_service_token(record)
            items.append(entry)
        return items
    finally:
        session.close()


def update_service_token(
    name: str,
    expires_days: int,
    caller_username: str,
    is_admin: bool,
) -> tuple[bool, str, Optional[dict]]:
    """Update a service token's expiration and rotate its JWT so the new expiry takes effect."""
    if not 1 <= expires_days <= MAX_SERVICE_TOKEN_DAYS:
        return False, f"expires_days must be between 1 and {MAX_SERVICE_TOKEN_DAYS}", None

    session = get_db_session()
    try:
        record = session.query(ServiceToken).filter_by(name=name, revoked=False).first()
        if not record:
            return False, f"Service token '{name}' not found", None
        if not is_admin and record.username != caller_username and record.created_by != caller_username:
            return False, "insufficient permissions", None

        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(days=expires_days)
        record.created_at = now
        record.expires_at = expires_at
        record.jti = secrets.token_urlsafe(24)
        session.commit()
        token = _encode_service_token(record)
        return True, f"Service token '{name}' updated", {
            "name": record.name,
            "username": record.username,
            "created_by": record.created_by,
            "created_at": record.created_at.isoformat() if record.created_at else None,
            "expires_at": record.expires_at.isoformat() if record.expires_at else None,
            "revoked": record.revoked,
            "token": token,
        }
    except Exception as error:
        session.rollback()
        return False, f"Error updating service token: {error}", None
    finally:
        session.close()


def revoke_service_token(
    name: str,
    caller_username: Optional[str] = None,
    is_admin: bool = True,
) -> tuple[bool, str]:
    """Revoke a service token and remove its standalone service-account user if applicable."""
    session = get_db_session()
    try:
        record = session.query(ServiceToken).filter_by(name=name, revoked=False).first()
        if not record:
            return False, f"Service token '{name}' not found"
        if not is_admin and record.username != caller_username and record.created_by != caller_username:
            return False, "insufficient permissions"
        record.revoked = True
        if record.username == f"{SERVICE_USER_PREFIX}{record.name}":
            user = session.query(User).filter_by(username=record.username).first()
            if user:
                session.delete(user)
        session.commit()
        return True, f"Service token '{name}' revoked"
    except Exception as error:
        session.rollback()
        return False, f"Error revoking service token: {error}"
    finally:
        session.close()


def create_user(username: str, password: str, permission_level: str = "view_only") -> tuple[bool, str]:
    """Create a new user with specified permission level. Returns (success, message)."""
    if permission_level not in PERMISSION_LEVELS:
        return False, f"Invalid permission level: {permission_level}"
    
    session = get_db_session()
    try:
        # Check if user exists
        if session.query(User).filter_by(username=username).first():
            return False, f"User '{username}' already exists"
        
        # Create user
        user = User(
            username=username,
            password_hash=hash_password(password),
            active=True
        )
        session.add(user)
        session.flush()
        
        # Assign permissions
        for permission in PERMISSION_LEVELS[permission_level]:
            perm = UserPermission(user_id=user.id, permission=permission)
            session.add(perm)
        
        session.commit()
        return True, f"User '{username}' created with '{permission_level}' permissions"
    except Exception as e:
        session.rollback()
        return False, f"Error creating user: {str(e)}"
    finally:
        session.close()


def delete_user(username: str) -> tuple[bool, str]:
    """Delete a user account. Returns (success, message)."""
    session = get_db_session()
    try:
        user = session.query(User).filter_by(username=username).first()
        if not user:
            return False, f"User '{username}' not found"
        
        for record in session.query(ServiceToken).filter_by(username=username, revoked=False).all():
            record.revoked = True
        session.delete(user)
        session.commit()
        return True, f"User '{username}' deleted"
    except Exception as e:
        session.rollback()
        return False, f"Error deleting user: {str(e)}"
    finally:
        session.close()


def update_user_password(username: str, new_password: str) -> tuple[bool, str]:
    """Update a user's password. Returns (success, message)."""
    session = get_db_session()
    try:
        user = session.query(User).filter_by(username=username).first()
        if not user:
            return False, f"User '{username}' not found"
        
        user.password_hash = hash_password(new_password)
        session.commit()
        return True, f"Password updated for '{username}'"
    except Exception as e:
        session.rollback()
        return False, f"Error updating password: {str(e)}"
    finally:
        session.close()


def update_user_permissions(username: str, permission_level: str) -> tuple[bool, str]:
    """Update a user's permission level. Returns (success, message)."""
    if permission_level not in PERMISSION_LEVELS:
        return False, f"Invalid permission level: {permission_level}"
    
    success, message = set_user_permissions(username, set(PERMISSION_LEVELS[permission_level]))
    if success:
        message = f"Permissions updated for '{username}' to '{permission_level}'"
    return success, message


def set_user_permissions(username: str, permissions: Set[str]) -> tuple[bool, str]:
    """Replace a user's permissions with a validated custom set."""
    invalid_permissions = permissions - VALID_PERMISSIONS
    if invalid_permissions:
        return False, f"Invalid permissions: {', '.join(sorted(invalid_permissions))}"

    session = get_db_session()
    try:
        user = session.query(User).filter_by(username=username).first()
        if not user:
            return False, f"User '{username}' not found"

        session.query(UserPermission).filter_by(user_id=user.id).delete()
        for permission in sorted(permissions):
            session.add(UserPermission(user_id=user.id, permission=permission))

        session.commit()
        return True, f"Permissions updated for '{username}'"
    except Exception as error:
        session.rollback()
        return False, f"Error updating permissions: {error}"
    finally:
        session.close()


def list_users() -> list[dict]:
    """List all users with their permissions."""
    session = get_db_session()
    try:
        users = session.query(User).options(selectinload(User.permissions)).all()
        result = []
        for user in users:
            permissions = sorted([p.permission for p in user.permissions])
            result.append({
                "username": user.username,
                "active": user.active,
                "permissions": permissions,
                "created_at": user.created_at.isoformat() if user.created_at else None,
                "last_login": user.last_login.isoformat() if user.last_login else None,
            })
        return result
    finally:
        session.close()


def record_login(username: str) -> None:
    """Record the last login time for a user."""
    session = get_db_session()
    try:
        user = session.query(User).filter_by(username=username).first()
        if user:
            user.last_login = datetime.now(timezone.utc)
            session.commit()
    except Exception:
        pass  # Non-critical, don't fail login on this
    finally:
        session.close()


def require_permission(authorization: Optional[str], permission: str) -> Optional[JSONResponse]:
    """Return an authorization error response, or None when permission is granted."""
    if not authorization or not authorization.startswith("Bearer "):
        return JSONResponse({"error": "missing or invalid authorization header"}, status_code=401)

    user = get_current_user(authorization[7:])
    if not user:
        return JSONResponse({"error": "invalid or expired token"}, status_code=401)
    if not user.has_permission(permission):
        return JSONResponse({"error": "insufficient permissions"}, status_code=403)
    return None
