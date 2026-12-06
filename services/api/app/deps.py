"""Request-scoped dependencies: database, storage, dispatch, rate limiting, tenancy checks."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterator
from typing import Any

import httpx
import psycopg
from fastapi import Depends, HTTPException, Request
from psycopg.rows import dict_row

from app.auth import CurrentUser, current_user, member_role
from app.storage import Storage, SupabaseStorage

log = logging.getLogger("ai4e.api")

USER_LIMIT_PER_MIN = int(os.environ.get("RATE_LIMIT_USER_PER_MIN", "60"))
IP_LIMIT_PER_MIN = int(os.environ.get("RATE_LIMIT_IP_PER_MIN", "120"))


def get_db() -> Iterator[psycopg.Connection]:
    # prepare_threshold=None: safe behind the Supabase transaction pooler (port 6543)
    conn = psycopg.connect(
        os.environ["DATABASE_URL"],
        autocommit=True,
        row_factory=dict_row,
        prepare_threshold=None,
        connect_timeout=10,
    )
    try:
        yield conn
    finally:
        conn.close()


_storage: Storage | None = None


def get_storage() -> Storage:
    global _storage
    if _storage is None:
        _storage = SupabaseStorage()
    return _storage


def classify_dispatch_error(r: httpx.Response) -> str:
    """Map GitHub's error to a short code. GitHub error messages never echo the token."""
    try:
        message = str(r.json().get("message", "")).lower()
    except ValueError:
        message = ""
    if r.status_code == 401:
        return "http_401_bad_credentials"
    if r.status_code == 403 and "personal access token" in message:
        return "http_403_token_permission"
    if r.status_code == 403 and "rate limit" in message:
        return "http_403_rate_limited"
    if r.status_code == 403 and ("blocked" in message or "disabled" in message):
        return "http_403_blocked"
    if r.status_code == 404:
        return "http_404_repo_not_visible"
    return f"http_{r.status_code}"


_REPO_RE = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_]{20,255}$")


class Dispatcher:
    """Wakes the GitHub Actions worker with a repository_dispatch event (ADR-0002).

    Returns a short, secret-free result code that is stored on the job row so failures are
    visible: ok | not_configured | invalid_config | http_<status> | network_error.
    """

    url_base = "https://api.github.com"

    def __call__(self, job_id: str) -> str:
        token = (os.environ.get("GITHUB_DISPATCH_TOKEN") or "").strip()
        repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip().strip("/")
        if not token or not repo:
            log.warning("dispatch skipped: GITHUB_DISPATCH_TOKEN or GITHUB_REPOSITORY not set")
            return "not_configured"
        if not _REPO_RE.match(repo) or not _TOKEN_RE.match(token):
            log.warning("dispatch skipped: GITHUB_REPOSITORY or token has an unexpected format")
            return "invalid_config"
        result = "network_error"
        for attempt in range(2):  # one retry for transient errors
            try:
                r = httpx.post(
                    f"{self.url_base}/repos/{repo}/dispatches",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                        "User-Agent": "ai4elections-api",
                    },
                    json={"event_type": "ai4e-job", "client_payload": {"job_id": job_id}},
                    timeout=10,
                )
            except httpx.HTTPError as exc:
                log.warning("dispatch attempt %d failed: %s", attempt + 1, type(exc).__name__)
                result = "network_error"
                continue
            if r.status_code == 204 or r.status_code < 300:
                return "ok"
            result = classify_dispatch_error(r)
            log.warning("dispatch attempt %d failed: %s", attempt + 1, result)
            if r.status_code < 500:
                break  # 4xx will not fix itself on retry
        return result


def get_dispatcher() -> Dispatcher:
    return Dispatcher()


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown")


def email_code_verified(db: psycopg.Connection, user: CurrentUser) -> bool:
    """Has this sign-in session passed an emailed two-step code that has not expired?"""
    if not user.session_id:
        return False
    row = db.execute(
        """SELECT 1 FROM app.two_step_sessions
            WHERE session_id::text = %s AND user_id = %s AND expires_at > now()""",
        (user.session_id, user.id),
    ).fetchone()
    return row is not None


def _rate_limit(request: Request, db: psycopg.Connection, user: CurrentUser) -> None:
    for key, limit in (
        (f"user:{user.id}", USER_LIMIT_PER_MIN),
        (f"ip:{client_ip(request)}", IP_LIMIT_PER_MIN),
    ):
        ok = db.execute("SELECT app.rate_limit_hit(%s, %s, 60) AS ok", (key, limit)).fetchone()["ok"]
        if not ok:
            raise HTTPException(status_code=429, detail="Too many requests. Wait a minute and try again.")


def rate_limited_user(
    request: Request,
    user: CurrentUser = Depends(current_user),
    db: psycopg.Connection = Depends(get_db),
) -> CurrentUser:
    """Signed-in user who has completed two-step, after per-user and per-IP rate limits (shared via Postgres)."""
    if not user.two_step and not email_code_verified(db, user):
        raise HTTPException(status_code=401, detail="Complete two-step verification to continue")
    _rate_limit(request, db, user)
    return user


def password_user(
    request: Request,
    user: CurrentUser = Depends(current_user),
    db: psycopg.Connection = Depends(get_db),
) -> CurrentUser:
    """Signed in, two-step not needed yet. Only for the endpoints that carry out two-step itself."""
    _rate_limit(request, db, user)
    return user


def authorize(db: psycopg.Connection, org_id: str, user: CurrentUser, allowed: set[str]) -> str:
    """Non-members get 404 (existence is not revealed); members without the role get 403."""
    role = member_role(db, org_id, user.id)
    if role is None:
        raise HTTPException(status_code=404, detail="Not found")
    if role not in allowed:
        raise HTTPException(status_code=403, detail="You do not have permission for this action")
    return role


def act_as(db: psycopg.Connection, user: CurrentUser) -> None:
    """Record the acting user for audit triggers inside the current transaction."""
    db.execute("SELECT set_config('app.actor_id', %s, true)", (user.id,))


def row_or_404(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        raise HTTPException(status_code=404, detail="Not found")
    return row
