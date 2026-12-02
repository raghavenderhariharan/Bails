"""With partner sign-in switched off (the default), sign-in goes straight to the password."""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/a.db")
    monkeypatch.setenv("PARTNER_LOGIN", "")
    for module in ("config", "models", "finance", "exporter", "backup", "mailer", "app"):
        sys.modules.pop(module, None)
    import app as app_module
    app_module._login_attempts.clear()
    app_module._global_failures.clear()
    app_module.app.config.update(TESTING=True)
    return app_module.app


def _csrf(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def test_login_page_is_the_password_form(app):
    body = app.test_client().get("/login").get_data(as_text=True)
    assert 'name="password"' in body and "Sign in as Admin" in body
    assert "Partner" not in body and "login/partner" not in body and "&larr; Back" not in body


def test_admin_signs_in_directly(app):
    c = app.test_client()
    page = c.get("/login").get_data(as_text=True)
    r = c.post("/login", data={"csrf_token": _csrf(page), "password": "Admin123"})
    assert r.status_code in (302, 303)
    assert c.get("/").status_code == 200


def test_partner_door_is_closed(app):
    c = app.test_client()
    page = c.get("/login").get_data(as_text=True)
    r = c.post("/login/partner", data={"csrf_token": _csrf(page)}, follow_redirects=True)
    assert "Partner sign-in is turned off" in r.get_data(as_text=True)
    assert c.get("/").status_code in (301, 302, 303, 308)  # still signed out


def test_an_open_partner_session_is_signed_out(app):
    c = app.test_client()
    with c.session_transaction() as s:
        s["authed"] = True
        s["role"] = "partner"
    assert c.get("/").status_code in (301, 302, 303, 308)
