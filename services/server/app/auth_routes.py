"""Authentication and user administration HTTP endpoints."""
from __future__ import annotations

import os
from typing import Any, Optional

from fastapi import APIRouter, Body, Header, Request
from fastapi.responses import JSONResponse

from app.auth import (
    MAX_SERVICE_TOKEN_DAYS, PERMISSION_LEVELS, User, create_service_token, list_service_tokens,
    revoke_service_token, update_service_token, create_access_token, create_user, delete_user, get_current_user,
    get_db_session, list_users, record_login, require_permission,
    set_user_permissions, update_user_password, update_user_permissions,
    verify_password,
)

AUTH_COOKIE_SECURE = os.getenv("AUTH_COOKIE_SECURE", "false").lower() == "true"
router = APIRouter()


@router.post("/api/auth/login")
async def login(request: Request, payload: dict[str, Any] = Body(default={})) -> JSONResponse:
    """Authenticate a user and return a JWT token."""
    username: str = str(payload.get("username") or "").strip()
    password: str = str(payload.get("password") or "").strip()

    if not username or not password:
        return JSONResponse({"error": "username and password are required"}, status_code=400)

    session = get_db_session()
    try:
        user = session.query(User).filter_by(username=username).first()
        if not user or not verify_password(password, user.password_hash):
            return JSONResponse({"error": "invalid credentials"}, status_code=401)

        if not user.active:
            return JSONResponse({"error": "account is disabled"}, status_code=401)

        # Record login time
        record_login(username)

        # Create the token only in an HttpOnly cookie; it must not be exposed to JavaScript or URLs.
        token = create_access_token(username)
        response = JSONResponse({
            "ok": True,
            "token_type": "bearer",
            "user": {
                "username": user.username,
                "permissions": sorted([p.permission for p in user.permissions])
            }
        })
        forwarded_scheme = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
        secure_cookie = AUTH_COOKIE_SECURE or forwarded_scheme == "https"
        response.set_cookie("auth_token", token, httponly=True, secure=secure_cookie, samesite="lax", max_age=60 * 60 * 24)
        return response
    finally:
        session.close()


@router.post("/api/auth/logout")
async def logout() -> JSONResponse:
    response = JSONResponse({"ok": True})
    response.delete_cookie("auth_token", httponly=True, samesite="lax")
    return response


@router.get("/api/auth/me")
async def get_current_user_info(authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Return the current authenticated user's information."""
    if not authorization:
        return JSONResponse({"error": "missing authorization header"}, status_code=401)

    # Extract token from "Bearer <token>"
    token = None
    if authorization.startswith("Bearer "):
        token = authorization[7:]

    user = get_current_user(token)
    if not user:
        return JSONResponse({"error": "invalid or expired token"}, status_code=401)

    return JSONResponse({
        "username": user.username,
        "active": user.active,
        "permissions": sorted([p.permission for p in user.permissions]),
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "last_login": user.last_login.isoformat() if user.last_login else None,
    })


@router.post("/api/auth/users")
async def create_new_user(payload: dict[str, Any] = Body(default={}), authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Create a new user account (admin only)."""
    authorization_error = require_permission(authorization, "manage_users")
    if authorization_error:
        return authorization_error

    username: str = str(payload.get("username") or "").strip()
    password: str = str(payload.get("password") or "").strip()
    permission_level: str = str(payload.get("permission_level") or "view_only").strip()

    if not username or not password:
        return JSONResponse({"error": "username and password are required"}, status_code=400)

    success, message = create_user(username, password, permission_level)
    if not success:
        return JSONResponse({"error": message}, status_code=400)

    return JSONResponse({"ok": True, "message": message})


@router.get("/api/auth/users")
async def list_all_users(authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """List all users (admin only)."""
    authorization_error = require_permission(authorization, "manage_users")
    if authorization_error:
        return authorization_error

    users_list = list_users()
    return JSONResponse({"users": users_list})


@router.delete("/api/auth/users/{username}")
async def delete_user_endpoint(username: str, authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Delete a user account (admin only)."""
    authorization_error = require_permission(authorization, "manage_users")
    if authorization_error:
        return authorization_error

    success, message = delete_user(username)
    if not success:
        return JSONResponse({"error": message}, status_code=400)

    return JSONResponse({"ok": True, "message": message})


@router.put("/api/auth/users/{username}/permissions")
async def update_permissions_endpoint(
    username: str,
    payload: dict[str, Any] = Body(default={}),
    authorization: Optional[str] = Header(default=None)
) -> JSONResponse:
    """Update a user's permission level (admin only)."""
    authorization_error = require_permission(authorization, "manage_users")
    if authorization_error:
        return authorization_error

    permissions = payload.get("permissions")
    if isinstance(permissions, list):
        if not all(isinstance(permission, str) for permission in permissions):
            return JSONResponse({"error": "permissions must be a list of strings"}, status_code=400)
        success, message = set_user_permissions(username, set(permissions))
    else:
        permission_level: str = str(payload.get("permission_level") or "").strip()
        if not permission_level:
            return JSONResponse({"error": "permission_level or permissions is required"}, status_code=400)
        success, message = update_user_permissions(username, permission_level)
    if not success:
        return JSONResponse({"error": message}, status_code=400)

    return JSONResponse({"ok": True, "message": message})


@router.put("/api/auth/users/{username}/password")
async def update_password_endpoint(
    username: str,
    payload: dict[str, Any] = Body(default={}),
    authorization: Optional[str] = Header(default=None)
) -> JSONResponse:
    """Update a user's password (admin only or self)."""
    if not authorization:
        return JSONResponse({"error": "missing authorization header"}, status_code=401)

    token = authorization[7:] if authorization.startswith("Bearer ") else None
    user = get_current_user(token)
    if not user:
        return JSONResponse({"error": "invalid or expired token"}, status_code=401)

    # Allow user to change their own password, or admin to change any password
    if user.username != username and not user.has_permission("manage_users"):
        return JSONResponse({"error": "insufficient permissions"}, status_code=403)

    new_password: str = str(payload.get("password") or "").strip()
    if not new_password:
        return JSONResponse({"error": "password is required"}, status_code=400)

    success, message = update_user_password(username, new_password)
    if not success:
        return JSONResponse({"error": message}, status_code=400)

    return JSONResponse({"ok": True, "message": message})


@router.post("/api/auth/service-tokens")
async def create_service_token_endpoint(
    payload: dict[str, Any] = Body(default={}),
    authorization: Optional[str] = Header(default=None),
) -> JSONResponse:
    """Create a service token (admin for any user/standalone account, or regular user for themselves)."""
    if not authorization or not authorization.startswith("Bearer "):
        return JSONResponse({"error": "missing or invalid authorization header"}, status_code=401)
    caller = get_current_user(authorization[7:])
    if not caller:
        return JSONResponse({"error": "invalid or expired token"}, status_code=401)
    if getattr(caller, "service_token_name", None):
        return JSONResponse({"error": "insufficient permissions"}, status_code=403)

    is_admin = caller.has_permission("manage_users")
    name = str(payload.get("name") or "").strip()
    owner_username_raw = payload.get("username")
    owner_username = str(owner_username_raw).strip() if owner_username_raw is not None else ""

    if not is_admin:
        if owner_username and owner_username != caller.username:
            return JSONResponse({"error": "insufficient permissions"}, status_code=403)
        owner_username = caller.username

    granted: Optional[set[str]] = None
    if not owner_username:
        permissions = payload.get("permissions")
        if isinstance(permissions, list):
            if not all(isinstance(permission, str) for permission in permissions):
                return JSONResponse({"error": "permissions must be a list of strings"}, status_code=400)
            granted = set(permissions)
        else:
            level = str(payload.get("permission_level") or "waypoint_command").strip()
            if level not in PERMISSION_LEVELS:
                return JSONResponse({"error": f"Invalid permission level: {level}"}, status_code=400)
            granted = set(PERMISSION_LEVELS[level])

    try:
        expires_days = int(payload.get("expires_days") or 365)
    except (TypeError, ValueError):
        return JSONResponse({"error": f"expires_days must be an integer up to {MAX_SERVICE_TOKEN_DAYS}"}, status_code=400)

    success, message, token, expires_at, bound_username, granted_list = create_service_token(
        name,
        caller.username,
        granted,
        expires_days,
        owner_username=owner_username or None,
    )
    if not success:
        return JSONResponse({"error": message}, status_code=400)
    return JSONResponse({
        "ok": True,
        "message": message,
        "token": token,
        "username": bound_username,
        "permissions": granted_list,
        "expires_at": expires_at.isoformat() if expires_at else None,
    })


@router.get("/api/auth/service-tokens")
async def list_service_tokens_endpoint(
    include_token: bool = False,
    authorization: Optional[str] = Header(default=None),
) -> JSONResponse:
    """List service tokens. Admins see all; non-admin users see tokens tied to their account."""
    if not authorization or not authorization.startswith("Bearer "):
        return JSONResponse({"error": "missing or invalid authorization header"}, status_code=401)
    caller = get_current_user(authorization[7:])
    if not caller:
        return JSONResponse({"error": "invalid or expired token"}, status_code=401)
    if getattr(caller, "service_token_name", None):
        return JSONResponse({"error": "insufficient permissions"}, status_code=403)

    is_admin = caller.has_permission("manage_users")
    tokens = list_service_tokens(
        for_username=None if is_admin else caller.username,
        include_token=include_token,
    )
    return JSONResponse({"tokens": tokens})


@router.put("/api/auth/service-tokens/{name}")
async def update_service_token_endpoint(
    name: str,
    payload: dict[str, Any] = Body(default={}),
    authorization: Optional[str] = Header(default=None),
) -> JSONResponse:
    """Update a service token's expiry (admin or token owner)."""
    if not authorization or not authorization.startswith("Bearer "):
        return JSONResponse({"error": "missing or invalid authorization header"}, status_code=401)
    caller = get_current_user(authorization[7:])
    if not caller:
        return JSONResponse({"error": "invalid or expired token"}, status_code=401)
    if getattr(caller, "service_token_name", None):
        return JSONResponse({"error": "insufficient permissions"}, status_code=403)

    try:
        expires_days = int(payload.get("expires_days"))
    except (TypeError, ValueError):
        return JSONResponse({"error": f"expires_days must be an integer up to {MAX_SERVICE_TOKEN_DAYS}"}, status_code=400)

    is_admin = caller.has_permission("manage_users")
    success, message, updated = update_service_token(name, expires_days, caller.username, is_admin)
    if not success:
        status_code = 403 if message == "insufficient permissions" else (404 if "not found" in message else 400)
        return JSONResponse({"error": message}, status_code=status_code)
    return JSONResponse({"ok": True, "message": message, **(updated or {})})


@router.delete("/api/auth/service-tokens/{name}")
async def revoke_service_token_endpoint(name: str, authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    """Revoke a service token (admin or token owner)."""
    if not authorization or not authorization.startswith("Bearer "):
        return JSONResponse({"error": "missing or invalid authorization header"}, status_code=401)
    caller = get_current_user(authorization[7:])
    if not caller:
        return JSONResponse({"error": "invalid or expired token"}, status_code=401)
    if getattr(caller, "service_token_name", None):
        return JSONResponse({"error": "insufficient permissions"}, status_code=403)

    is_admin = caller.has_permission("manage_users")
    success, message = revoke_service_token(name, caller_username=caller.username, is_admin=is_admin)
    if not success:
        status_code = 403 if message == "insufficient permissions" else 404
        return JSONResponse({"error": message}, status_code=status_code)
    return JSONResponse({"ok": True, "message": message})
