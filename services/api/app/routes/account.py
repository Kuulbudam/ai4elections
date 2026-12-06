"""Two-step verification by emailed code, and the email sent when someone is added to a team.

GET  /two-step/status              has this sign-in session done two-step, and can email codes be sent
POST /two-step/email-code          email a 6-digit code to the signed-in user
POST /two-step/email-code/verify   check the code; on success this session counts as verified for 12 hours
POST /members/notify               admin: email a member that they were added (and their area, if any)

The two-step endpoints accept a password-only token, because they are how a session becomes verified.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from typing import Any

import psycopg
from fastapi import APIRouter, Depends, Header, HTTPException

from app import idempotency
from app.auth import CurrentUser, member_role
from app.contracts.models import MemberNotice, NoticeResult, TwoStepCodeSent, TwoStepStatus, TwoStepVerify
from app.deps import authorize, email_code_verified, get_db, password_user, rate_limited_user
from app.mailer import Mailer, MailError, get_mailer, mask, web_url

router = APIRouter()

CODE_TTL_SECONDS = 600
SESSION_HOURS = 12
MAX_ATTEMPTS = 5
RESEND_GAP_SECONDS = 60
MAX_CODES_PER_HOUR = 5
ROLE_LABEL = {"admin": "an admin", "analyst": "an analyst", "viewer": "a viewer", "coordinator": "a coordinator",
              "field_agent": "a field agent"}  # fmt: skip


def _secret() -> bytes:
    key = os.environ.get("TWO_STEP_SECRET") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    if len(key) < 16:
        raise HTTPException(status_code=503, detail="Email codes are not set up on this server.")
    return key.encode()


def _hash(session_id: str, code: str) -> str:
    return hmac.new(_secret(), f"two-step:{session_id}:{code}".encode(), hashlib.sha256).hexdigest()


def _session(user: CurrentUser) -> str:
    if not user.session_id:
        raise HTTPException(status_code=400, detail="Sign in again, then ask for a new code.")
    return user.session_id


def _email(db: psycopg.Connection, user_id: str) -> str | None:
    row = db.execute("SELECT email FROM auth.users WHERE id = %s", (user_id,)).fetchone()
    return row["email"] if row and row["email"] else None


@router.get("/two-step/status", response_model=TwoStepStatus)
def status(
    user: CurrentUser = Depends(password_user),
    db: psycopg.Connection = Depends(get_db),
    mailer: Mailer | None = Depends(get_mailer),
) -> Any:
    if user.two_step:
        return {"verified": True, "method": "app", "email_codes": mailer is not None}
    verified = email_code_verified(db, user)
    return {"verified": verified, "method": "email" if verified else None, "email_codes": mailer is not None}


@router.post("/two-step/email-code", response_model=TwoStepCodeSent)
def send_code(
    user: CurrentUser = Depends(password_user),
    db: psycopg.Connection = Depends(get_db),
    mailer: Mailer | None = Depends(get_mailer),
) -> Any:
    session_id = _session(user)
    if mailer is None:
        raise HTTPException(status_code=503, detail="Email codes are not set up on this server.")
    email = _email(db, user.id)
    if email is None:
        raise HTTPException(status_code=400, detail="This account has no email address.")
    recent = db.execute(
        """SELECT count(*) FILTER (WHERE created_at > now() - interval '1 hour') AS hour,
                  count(*) FILTER (WHERE session_id = %s
                                     AND created_at > now() - make_interval(secs => %s)) AS just_now
             FROM app.two_step_codes WHERE user_id = %s""",
        (session_id, RESEND_GAP_SECONDS, user.id),
    ).fetchone()
    if recent["just_now"]:
        raise HTTPException(status_code=429, detail="A code was just sent. Wait a minute before asking again.")
    if recent["hour"] >= MAX_CODES_PER_HOUR:
        raise HTTPException(status_code=429, detail="Too many codes this hour. Try again later.")
    code = f"{secrets.randbelow(1_000_000):06d}"
    row = db.execute(
        """INSERT INTO app.two_step_codes (user_id, session_id, code_hash, expires_at)
           VALUES (%s, %s, %s, now() + make_interval(secs => %s)) RETURNING id""",
        (user.id, session_id, _hash(session_id, code), CODE_TTL_SECONDS),
    ).fetchone()
    text = (
        f"Your EaaS sign-in code is {code}\n\n"
        f"It works for {CODE_TTL_SECONDS // 60} minutes. Type it on the sign-in page to finish signing in.\n\n"
        "If you did not try to sign in, someone may know your password. Change it from the sign-in page.\n"
    )
    try:
        mailer.send(email, "Your EaaS sign-in code", text)
    except MailError as exc:
        db.execute("DELETE FROM app.two_step_codes WHERE id = %s", (row["id"],))
        raise HTTPException(status_code=502, detail="We could not send the email. Try again in a minute.") from exc
    return {"sent_to": mask(email), "expires_in_seconds": CODE_TTL_SECONDS}


@router.post("/two-step/email-code/verify", response_model=TwoStepStatus)
def verify_code(
    body: TwoStepVerify,
    user: CurrentUser = Depends(password_user),
    db: psycopg.Connection = Depends(get_db),
    mailer: Mailer | None = Depends(get_mailer),
) -> Any:
    session_id = _session(user)
    problem: tuple[int, str] | None = None
    with db.transaction():  # a wrong code still counts: the error is raised after this commits
        row = db.execute(
            """SELECT id, code_hash, attempts FROM app.two_step_codes
                WHERE user_id = %s AND session_id = %s AND used_at IS NULL AND expires_at > now()
                ORDER BY created_at DESC LIMIT 1 FOR UPDATE""",
            (user.id, session_id),
        ).fetchone()
        if row is None:
            problem = (400, "That code has expired. Ask for a new one.")
        elif row["attempts"] >= MAX_ATTEMPTS:
            problem = (429, "Too many wrong codes. Ask for a new one.")
        elif not hmac.compare_digest(row["code_hash"], _hash(session_id, body.code)):
            db.execute("UPDATE app.two_step_codes SET attempts = attempts + 1 WHERE id = %s", (row["id"],))
            left = MAX_ATTEMPTS - row["attempts"] - 1
            problem = (400, "That code is not correct." + (f" {left} tries left." if left else " Ask for a new one."))
        else:
            db.execute("UPDATE app.two_step_codes SET used_at = now() WHERE id = %s", (row["id"],))
            db.execute(
                """INSERT INTO app.two_step_sessions (session_id, user_id, expires_at)
                   VALUES (%s, %s, now() + make_interval(hours => %s))
                   ON CONFLICT (session_id) DO UPDATE SET verified_at = now(), expires_at = EXCLUDED.expires_at
                   WHERE app.two_step_sessions.user_id = EXCLUDED.user_id""",
                (session_id, user.id, SESSION_HOURS),
            )
    if problem:
        raise HTTPException(status_code=problem[0], detail=problem[1])
    return {"verified": True, "method": "email", "email_codes": mailer is not None}


def _area_line(a: dict[str, Any]) -> str:
    where = f"{a['state']} State"
    if a["lga"]:
        where = f"{a['lga']} LGA, {where}"
    if a["ward"]:
        where = f"{a['ward']} ward, {where}"
    if a["pu_code"]:
        where = f"polling unit {a['pu_code']} in {where}"
    return f"Your area: {where}.\n"


@router.post("/members/notify", response_model=NoticeResult)
def notify_member(
    body: MemberNotice,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    user: CurrentUser = Depends(rate_limited_user),
    db: psycopg.Connection = Depends(get_db),
    mailer: Mailer | None = Depends(get_mailer),
) -> Any:
    path = "POST /members/notify"
    if (cached := idempotency.replay(db, user.id, idempotency_key, path, body)) is not None:
        return cached
    org_id, target = str(body.org_id), str(body.user_id)
    authorize(db, org_id, user, {"admin"})
    role = member_role(db, org_id, target)
    if role is None:
        raise HTTPException(status_code=404, detail="Not found")
    area = None
    if body.assignment_id is not None:
        area = db.execute(
            """SELECT level, state, lga, ward, pu_code FROM public.area_assignments
                WHERE id = %s AND org_id = %s AND user_id = %s""",
            (str(body.assignment_id), org_id, target),
        ).fetchone()
        if area is None:
            raise HTTPException(status_code=404, detail="Not found")

    def done(result: dict[str, Any]) -> dict[str, Any]:
        idempotency.remember(db, user.id, idempotency_key, path, body, 200, result)
        return result

    if mailer is None:
        return done({"sent": False, "reason": "not_configured"})
    ok = db.execute("SELECT app.rate_limit_hit(%s, 5, 600) AS ok", (f"notify:{org_id}:{target}",)).fetchone()["ok"]
    if not ok:
        return done({"sent": False, "reason": "rate_limited"})
    email = _email(db, target)
    if email is None:
        return done({"sent": False, "reason": "no_email"})
    names = db.execute(
        """SELECT o.name AS org, coalesce(nullif(btrim(p.display_name), ''), 'An admin') AS who
             FROM public.organisations o LEFT JOIN public.profiles p ON p.id = %s WHERE o.id = %s""",
        (user.id, org_id),
    ).fetchone()
    url = web_url()
    text = (
        "Hello,\n\n"
        f"{names['who']} added you to {names['org']} on EaaS (Election as a System) as {ROLE_LABEL[role]}.\n"
        + (_area_line(area) if area else "")
        + "\n"
        + (f"Sign in here: {url}\n" if url else "Sign in to EaaS to get started.\n")
        + "Use the email address this message was sent to.\n\n"
        "If you did not expect this, you can ignore this email.\n"
    )
    subject = f"You were added to {names['org']} on EaaS" if area is None else "Your EaaS area assignment"
    try:
        mailer.send(email, subject, text)
    except MailError:
        return done({"sent": False, "reason": "send_failed"})
    return done({"sent": True, "reason": None})
