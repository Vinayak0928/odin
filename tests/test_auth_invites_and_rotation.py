"""Tests for employee onboarding invites and forced password rotation."""
import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core.auth import AuthManager
from routes import auth_routes


def _route(router, path: str, method: str):
    for r in router.routes:
        if getattr(r, "path", "") == path and method in getattr(r, "methods", set()):
            return r.endpoint
    raise AssertionError(f"Route {method} {path} not found")


def test_invite_lifecycle_and_consumption(tmp_path):
    auth = AuthManager(auth_path=str(tmp_path / "auth.json"))
    assert auth.setup("admin", "AdminSecret123!")

    invite = auth.create_invite(
        "admin",
        department="HSE_SAFETY",
        clearance="RESTRICTED_ENGINEERING",
        expires_hours=24,
        max_uses=1,
        note="Safety onboarding",
    )
    token = invite["token"]
    assert token.startswith("odyinv_")

    # list_invites must never expose the raw token
    listed = auth.list_invites()
    assert len(listed) == 1
    assert listed[0]["active"] is True
    assert "token" not in listed[0]

    # Validate succeeds before consumption
    info = auth.validate_invite(token)
    assert info is not None
    assert info["department"] == "HSE_SAFETY"
    assert info["clearance"] == "RESTRICTED_ENGINEERING"

    # Consume creates non-admin user with assigned department and clearance
    ok, dept = auth.consume_invite(token, "safety_emp", "EmpSecret123!")
    assert ok is True
    assert dept == "HSE_SAFETY"
    assert auth.is_admin("safety_emp") is False
    assert auth.get_user_department("safety_emp") == "HSE_SAFETY"
    assert auth.get_user_clearance("safety_emp") == "RESTRICTED_ENGINEERING"

    # Second use of single-use invite is rejected
    ok2, err2 = auth.consume_invite(token, "other_emp", "EmpSecret123!")
    assert ok2 is False
    assert "used" in err2.lower()
    assert auth.validate_invite(token) is None


def test_invite_revoke_and_expiry(tmp_path):
    auth = AuthManager(auth_path=str(tmp_path / "auth.json"))
    auth.setup("admin", "AdminSecret123!")

    inv = auth.create_invite("admin", expires_hours=1, max_uses=5)
    assert auth.revoke_invite(inv["id"]) is True
    assert auth.validate_invite(inv["token"]) is None

    inv2 = auth.create_invite("admin", expires_hours=1, max_uses=1)
    # Force expiry in stored config
    for rec in auth._config["invites"].values():
        if rec["id"] == inv2["id"]:
            rec["expires_at"] = time.time() - 10
    assert auth.validate_invite(inv2["token"]) is None


def test_forced_password_change_on_first_login(tmp_path):
    auth = AuthManager(auth_path=str(tmp_path / "auth.json"))
    auth.setup("admin", "AdminSecret123!")
    assert auth.create_user(
        "temp_emp",
        "TempPass123!",
        is_admin=False,
        department="OPERATIONS_TAR",
        clearance="CONFIDENTIAL_INTERNAL",
        must_change_password=True,
    )
    assert auth.must_change_password("temp_emp") is True

    tok = auth.create_session("temp_emp", "TempPass123!")
    assert tok is not None
    st = auth.status(tok)
    assert st["must_change_password"] is True

    assert auth.change_password("temp_emp", "TempPass123!", "NewStrongPass123!") is True
    assert auth.must_change_password("temp_emp") is False
    assert auth.status(tok)["must_change_password"] is False


def test_invite_routes_end_to_end(tmp_path):
    auth = AuthManager(auth_path=str(tmp_path / "auth.json"))
    auth.setup("admin", "AdminSecret123!")
    admin_tok = auth.create_session("admin", "AdminSecret123!")

    router = auth_routes.setup_auth_routes(auth)
    create_ep = _route(router, "/api/auth/invites", "POST")
    check_ep = _route(router, "/api/auth/invite/{token}", "GET")
    accept_ep = _route(router, "/api/auth/accept-invite", "POST")

    admin_req = SimpleNamespace(
        cookies={auth_routes.SESSION_COOKIE: admin_tok},
        state=SimpleNamespace(current_user="admin"),
        client=SimpleNamespace(host="127.0.0.1"),
    )
    created = asyncio.run(
        create_ep(
            auth_routes.CreateInviteRequest(
                department="PROCESS_ENGINEERING",
                clearance="RESTRICTED_ENGINEERING",
                expires_hours=12,
                max_uses=1,
            ),
            admin_req,
        )
    )
    raw_token = created["invite"]["token"]

    pub_req = SimpleNamespace(
        cookies={},
        state=SimpleNamespace(current_user=None),
        client=SimpleNamespace(host="127.0.0.1"),
    )
    checked = asyncio.run(check_ep(raw_token, pub_req))
    assert checked["valid"] is True
    assert checked["department"] == "PROCESS_ENGINEERING"

    accepted = asyncio.run(
        accept_ep(
            auth_routes.AcceptInviteRequest(
                token=raw_token,
                username="proc_new",
                password="StrongPassword123!",
            ),
            pub_req,
        )
    )
    assert accepted["ok"] is True
    assert auth.get_user_department("proc_new") == "PROCESS_ENGINEERING"

    with pytest.raises(HTTPException) as exc:
        asyncio.run(check_ep(raw_token, pub_req))
    assert exc.value.status_code == 404
