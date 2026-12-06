"""6 Dec: two-step by emailed code, "you were added" emails, deleting a project, no researcher role."""

from __future__ import annotations

import json
import re
import uuid

import psycopg
import pytest
from psycopg import errors
from psycopg.rows import dict_row

from app import mailer as mail
from app.main import app
from app.routes import account

from .conftest import as_user
from .test_hierarchy import assign, member
from .test_ingestion import H


@pytest.fixture()
def box(api, monkeypatch):
    monkeypatch.setenv("TWO_STEP_SECRET", "test-secret-for-two-step-codes")
    monkeypatch.setenv("WEB_APP_URL", "https://eaas.example.test")
    m = mail.MemoryMailer()
    app.dependency_overrides[mail.get_mailer] = lambda: m
    return m


def pw(uid: str, session: str, key: str | None = None) -> dict:
    """A password-only sign-in (no authenticator app) for one session."""
    return {**H(uid, key), "X-Test-Aal": "aal1", "X-Test-Session": session}


def code_in(m: mail.MemoryMailer) -> str:
    return re.search(r"\b(\d{6})\b", m.sent[-1]["text"]).group(1)


def test_password_only_session_needs_an_email_code(api, world, box):
    uid, sid = world.a.users["viewer"], str(uuid.uuid4())
    live = f"/projects/{world.a.rows['projects']}/live"
    assert api.get(live, headers=pw(uid, sid)).status_code == 401
    assert api.get("/two-step/status", headers=pw(uid, sid)).json() == {
        "verified": False, "method": None, "email_codes": True}  # fmt: skip

    sent = api.post("/two-step/email-code", headers=pw(uid, sid))
    assert sent.status_code == 200 and sent.json()["sent_to"].endswith("@example.test")
    assert "***" in sent.json()["sent_to"] and box.sent[-1]["subject"] == "Your EaaS sign-in code"
    code = code_in(box)
    wrong = "000000" if code != "000000" else "111111"
    bad = api.post("/two-step/email-code/verify", json={"code": wrong}, headers=pw(uid, sid))
    assert bad.status_code == 400 and "4 tries left" in bad.json()["message"]
    ok = api.post("/two-step/email-code/verify", json={"code": code}, headers=pw(uid, sid))
    assert ok.status_code == 200 and ok.json()["method"] == "email"

    assert api.get(live, headers=pw(uid, sid)).status_code == 200
    assert api.get(live, headers=pw(uid, str(uuid.uuid4()))).status_code == 401, "only that sign-in session"
    again = api.post("/two-step/email-code/verify", json={"code": code}, headers=pw(uid, sid))
    assert again.status_code == 400, "a code works once"


def test_resend_gap_and_wrong_tries(api, world, box):
    uid, sid = world.a.users["analyst"], str(uuid.uuid4())
    assert api.post("/two-step/email-code", headers=pw(uid, sid)).status_code == 200
    assert api.post("/two-step/email-code", headers=pw(uid, sid)).status_code == 429
    code = code_in(box)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        api.post("/two-step/email-code/verify", json={"code": wrong}, headers=pw(uid, sid))
    r = api.post("/two-step/email-code/verify", json={"code": code}, headers=pw(uid, sid))
    assert r.status_code == 429, "five wrong tries end the code"


def test_codes_need_email_set_up(api, world, monkeypatch):
    monkeypatch.setenv("TWO_STEP_SECRET", "test-secret-for-two-step-codes")
    app.dependency_overrides[mail.get_mailer] = lambda: None
    uid, sid = world.a.users["viewer"], str(uuid.uuid4())
    assert api.post("/two-step/email-code", headers=pw(uid, sid)).status_code == 503
    assert api.get("/two-step/status", headers=pw(uid, sid)).json()["email_codes"] is False


def test_database_accepts_a_verified_session(api, world, box, conn):
    uid, sid = world.a.users["viewer"], str(uuid.uuid4())

    def rows() -> int:
        with conn.transaction(force_rollback=True):
            conn.execute("SET LOCAL ROLE authenticated")
            claims = {"sub": uid, "role": "authenticated", "aal": "aal1", "session_id": sid}
            conn.execute("SELECT set_config('request.jwt.claims', %s, true)", (json.dumps(claims),))
            return conn.execute("SELECT count(*) AS n FROM public.projects").fetchone()["n"]

    assert rows() == 0
    api.post("/two-step/email-code", headers=pw(uid, sid))
    api.post("/two-step/email-code/verify", json={"code": code_in(box)}, headers=pw(uid, sid))
    assert rows() >= 1
    with pytest.raises(errors.InsufficientPrivilege), as_user(conn, uid) as c:
        c.execute("SELECT count(*) FROM app.two_step_codes")


def test_admin_emails_a_new_member_with_their_area(api, world, box):
    agent = member(world, "field_agent")
    assign(world, agent, "polling_unit", "Plateau", "Jos North", "Ali Kazaure", "08-05-03-012")
    with psycopg.connect(world.dsn, row_factory=dict_row) as c:
        aid = str(c.execute("SELECT id FROM public.area_assignments WHERE user_id = %s", (agent,)).fetchone()["id"])
    body = {"org_id": world.a.id, "user_id": agent, "assignment_id": aid}
    r = api.post("/members/notify", json=body, headers=H(world.a.users["admin"], str(uuid.uuid4())))
    assert r.json() == {"sent": True, "reason": None}
    text = box.sent[-1]["text"]
    assert "as a field agent" in text and "polling unit 08-05-03-012" in text
    assert "https://eaas.example.test" in text and box.sent[-1]["to"].startswith("field_agent.")

    plain = api.post("/members/notify", json={"org_id": world.a.id, "user_id": world.a.users["viewer"]},
                     headers=H(world.a.users["admin"], str(uuid.uuid4())))  # fmt: skip
    assert plain.json()["sent"] is True and box.sent[-1]["subject"].startswith("You were added to")
    other = {"org_id": world.a.id, "user_id": world.b.users["viewer"]}
    assert api.post("/members/notify", json=other, headers=H(world.a.users["admin"])).status_code == 404
    assert api.post("/members/notify", json=body, headers=H(world.a.users["analyst"])).status_code == 403


def test_notice_without_email_set_up_does_not_fail(api, world):
    app.dependency_overrides[mail.get_mailer] = lambda: None
    r = api.post("/members/notify", json={"org_id": world.a.id, "user_id": world.a.users["viewer"]},
                 headers=H(world.a.users["admin"]))  # fmt: skip
    assert r.status_code == 200 and r.json() == {"sent": False, "reason": "not_configured"}


def _new_project(world, name: str) -> str:
    with psycopg.connect(world.dsn, row_factory=dict_row, autocommit=True) as c:
        with as_user(c, world.a.users["admin"], commit=True) as u:
            return str(u.execute(
                """INSERT INTO public.projects (org_id, election_name, election_year, country, election_level,
                   created_by) VALUES (%s, %s, 2027, 'Synthetica', 'other', %s) RETURNING id""",
                (world.a.id, name, world.a.users["admin"])).fetchone()["id"])  # fmt: skip


def test_admin_deletes_a_project_by_typing_its_name(api, world):
    pid = _new_project(world, "Practice run")
    with psycopg.connect(world.dsn, row_factory=dict_row, autocommit=True) as c:
        with pytest.raises(errors.InsufficientPrivilege):
            with as_user(c, world.a.users["analyst"]) as u:
                u.execute("SELECT public.delete_project(%s, 'Practice run')", (pid,))
        with pytest.raises(errors.CheckViolation, match="confirm_mismatch"):
            with as_user(c, world.a.users["admin"]) as u:
                u.execute("SELECT public.delete_project(%s, 'Practice')", (pid,))
        with as_user(c, world.a.users["admin"], commit=True) as u:
            u.execute("SELECT public.delete_project(%s, ' Practice run ')", (pid,))
        with as_user(c, world.a.users["admin"]) as u:
            assert u.execute("SELECT count(*) AS n FROM public.projects WHERE id = %s", (pid,)).fetchone()["n"] == 0
        kept = c.execute("SELECT deleted_at, deleted_by FROM public.projects WHERE id = %s", (pid,)).fetchone()
        assert kept["deleted_at"] is not None and str(kept["deleted_by"]) == world.a.users["admin"]
        audited = c.execute("SELECT count(*) AS n FROM public.audit_events WHERE entity_id = %s", (pid,)).fetchone()
        assert audited["n"] >= 2, "creation and deletion are both on the audit trail"
    assert api.get(f"/projects/{pid}/live", headers=H(world.a.users["admin"])).status_code == 404


def test_researcher_role_is_gone(world):
    with psycopg.connect(world.dsn, row_factory=dict_row, autocommit=True) as c:
        with pytest.raises(errors.CheckViolation):
            with as_user(c, world.a.users["admin"]) as u:
                u.execute(
                    "SELECT public.change_member_role(%s, %s, 'researcher')", (world.a.id, world.a.users["viewer"])
                )
    assert account.ROLE_LABEL.keys() == {"admin", "analyst", "viewer", "coordinator", "field_agent"}
