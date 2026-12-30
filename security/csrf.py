"""Session-bound CSRF synchronizer token generation and constant-time verification."""

from __future__ import annotations

import hmac
import secrets

from fastapi import HTTPException, Request, status


def get_or_create_csrf_token(request: Request) -> str:
    token = request.session.get("csrf_token")
    if not token or not isinstance(token, str) or len(token) < 20:
        token = secrets.token_urlsafe(32)
        request.session["csrf_token"] = token
    return token


def verify_csrf_token(request: Request, submitted_token: str | None) -> None:
    """Validate CSRF token using constant-time comparison; raises HTTP 403 on mismatch."""
    expected = request.session.get("csrf_token")
    candidate = (submitted_token or request.headers.get("x-csrf-token") or "").strip()
    if not expected or not candidate or not hmac.compare_digest(str(expected), str(candidate)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token. Please refresh the page and try again.",
        )
