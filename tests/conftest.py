"""Test isolation.

config.py loads a local .env so the operator's ADMIN_PASSWORD and
DRIVE_EXPORT_DIR are honoured when running the app. python-dotenv does not
overwrite variables that are already set, so pinning them here — before any test
module imports config — keeps a developer's real .env out of the test run.
"""
import os

_PINNED = {
    "ADMIN_PASSWORD": "Admin123",
    "SECRET_KEY": "test-secret",
    "PARTNER_PASSCODE": "",
    # The role tests exercise the Partner door; test_sign_in_admin_only.py turns it off.
    "PARTNER_LOGIN": "1",
    "DRIVE_EXPORT_DIR": "",
    "DRIVE_EXPORT_FILENAME": "BailsLedgerBook.xlsx",
    "TRUSTED_PROXY_COUNT": "0",
    "CURRENCY_SYMBOL": "₹",
    "FORCE_HTTPS": "",
    "FLASK_DEBUG": "",
    # Never let a developer's real mail credentials send anything from a test.
    "GMAIL_CLIENT_ID": "",
    "GMAIL_CLIENT_SECRET": "",
    "GMAIL_REFRESH_TOKEN": "",
    "SMTP_USER": "",
    "SMTP_PASSWORD": "",
    "MAIL_FROM": "",
    # Nor push a test's calendar to the real website.
    "BAILS_SITE_URL": "",
    "BAILS_SITE_USER": "",
    "BAILS_SITE_PASSWORD": "",
}

for _key, _value in _PINNED.items():
    os.environ[_key] = _value
