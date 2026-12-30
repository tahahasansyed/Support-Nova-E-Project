"""Password hashing, CSPRNG session secrets, expiration, rate limiting, and 5-role RBAC helpers."""

from __future__ import annotations

import logging
import os
import secrets
import time
from collections import defaultdict, deque
from typing import Deque, Dict, List, Optional, Tuple

import bcrypt
from fastapi import HTTPException, Request, status

logger = logging.getLogger("supportnova.security")

# Session timeouts (configurable via .env)
SESSION_MAX_AGE_SECONDS = int(os.getenv("SESSION_MAX_AGE_SECONDS", str(8 * 3600)))       # 8 hours absolute
SESSION_IDLE_TIMEOUT_SECONDS = int(os.getenv("SESSION_IDLE_TIMEOUT_SECONDS", str(30 * 60)))  # 30 min idle

# Login brute-force protection (sliding window)
LOGIN_MAX_ATTEMPTS = int(os.getenv("LOGIN_MAX_ATTEMPTS", "8"))
LOGIN_WINDOW_SECONDS = int(os.getenv("LOGIN_WINDOW_SECONDS", "300"))  # 5 minutes

_failed_logins: Dict[str, Deque[float]] = defaultdict(deque)
_ephemeral_secret: Optional[str] = None

ROLE_HIERARCHY: Dict[str, int] = {
    "customer": 1,
    "agent": 2,
    "reviewer": 3,
    "manager": 4,
    "admin": 5,
}

ROLE_PERMISSIONS: Dict[str, List[str]] = {
    "customer": ["submit_complaint", "view_own_complaints"],
    "agent": ["view_complaints", "submit_complaint", "update_status", "add_comment", "use_assistant"],
    "reviewer": [
        "view_complaints",
        "submit_complaint",
        "manual_review",
        "override_decision",
        "escalate",
        "use_assistant",
        "view_ai_analysis",
    ],
    "manager": [
        "view_complaints",
        "submit_complaint",
        "manual_review",
        "override_decision",
        "escalate",
        "use_assistant",
        "view_ai_analysis",
        "view_reports",
        "export_reports",
        "view_resolution_center",
    ],
    "admin": ["*"],
}


def get_secret_key() -> str:
    """Return configured APP_SECRET_KEY or generate a CSPRNG ephemeral key (never a static hardcoded secret)."""
    global _ephemeral_secret
    env_key = os.getenv("APP_SECRET_KEY", "").strip()
    weak_defaults = {"", "change-this-to-a-long-random-string", "secret", "dev"}
    if env_key and env_key.lower() not in weak_defaults and len(env_key) >= 24:
        return env_key
    if _ephemeral_secret is None:
        _ephemeral_secret = secrets.token_urlsafe(48)
        logger.warning(
            "APP_SECRET_KEY is unset or too weak; using an ephemeral CSPRNG secret for this process. "
            "Set a strong APP_SECRET_KEY (>=24 chars) in .env for persistent sessions."
        )
    return _ephemeral_secret


def hash_password(plain: str) -> str:
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(plain.encode("utf-8"), salt).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    if not plain or not hashed:
        return False
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:
        return False


def has_permission(role: str, permission: str) -> bool:
    perms = ROLE_PERMISSIONS.get(role, [])
    return "*" in perms or permission in perms


def _rate_key(client_ip: str, username: str) -> str:
    return f"{client_ip}|{(username or '').strip().lower()}"


def check_login_rate_limit(client_ip: str, username: str) -> Tuple[bool, int]:
    """Return (allowed, retry_after_seconds)."""
    now = time.time()
    key = _rate_key(client_ip, username)
    bucket = _failed_logins[key]
    while bucket and now - bucket[0] > LOGIN_WINDOW_SECONDS:
        bucket.popleft()
    if len(bucket) >= LOGIN_MAX_ATTEMPTS:
        retry_after = max(1, int(LOGIN_WINDOW_SECONDS - (now - bucket[0])))
        return False, retry_after
    return True, 0


def record_failed_login(client_ip: str, username: str) -> None:
    _failed_logins[_rate_key(client_ip, username)].append(time.time())


def clear_failed_logins(client_ip: str, username: str) -> None:
    _failed_logins.pop(_rate_key(client_ip, username), None)


def get_session_user(request: Request) -> Optional[Dict[str, str]]:
    """Return authenticated user dict or None if missing/expired (absolute + idle timeout)."""
    user = request.session.get("user")
    if not (isinstance(user, dict) and user.get("id") and user.get("role")):
        return None

    now = time.time()
    login_at = float(request.session.get("login_at") or 0)
    last_seen = float(request.session.get("last_seen") or 0)

    if login_at and (now - login_at) > SESSION_MAX_AGE_SECONDS:
        request.session.clear()
        return None
    if last_seen and (now - last_seen) > SESSION_IDLE_TIMEOUT_SECONDS:
        request.session.clear()
        return None

    # Refresh sliding idle timestamp
    request.session["last_seen"] = now
    return user


def start_authenticated_session(request: Request, user_payload: Dict[str, str]) -> None:
    """Rotate session completely on login to mitigate session fixation."""
    request.session.clear()
    now = time.time()
    request.session["user"] = user_payload
    request.session["login_at"] = now
    request.session["last_seen"] = now
    request.session["csrf_token"] = secrets.token_urlsafe(32)


def require_user(request: Request) -> Dict[str, str]:
    user = get_session_user(request)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    return user


def require_role(request: Request, allowed_roles: List[str]) -> Dict[str, str]:
    user = require_user(request)
    if user.get("role") not in allowed_roles and user.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions for this action",
        )
    return user


def user_owns_complaint(user: Dict[str, str], complaint) -> bool:
    """Object-level authorization check preventing cross-customer IDOR."""
    if user.get("role") != "customer":
        return True
    try:
        uid = int(user.get("id", -1))
    except (TypeError, ValueError):
        uid = -1
    if complaint.customer_user_id is not None and complaint.customer_user_id == uid:
        return True
    user_email = (user.get("email") or "").strip().lower()
    comp_email = (complaint.customer_email or "").strip().lower()
    if user_email and comp_email and user_email == comp_email:
        return True
    return False
