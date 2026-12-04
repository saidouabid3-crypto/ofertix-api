"""Public legal pages for the Alvenook store listing."""

from __future__ import annotations

import os

from fastapi.testclient import TestClient

os.environ.setdefault("FIREBASE_REQUIRED", "false")

from main import app

CONTACT = "ofertix.app.help@gmail.com"


def test_privacy_terms_and_delete_account_are_public_html():
    with TestClient(app) as client:
        pages = {
            "/privacy": client.get("/privacy"),
            "/terms": client.get("/terms"),
            "/delete-account": client.get("/delete-account"),
        }

    for path, response in pages.items():
        assert response.status_code == 200, path
        assert "text/html" in response.headers["content-type"]
        text = response.text
        assert "Alvenook" in text
        assert CONTACT in text
        assert 'lang="en"' in text
        assert "impact.com" in text or path == "/delete-account"
        lowered = text.lower()
        assert "calle " not in lowered
        assert "@gmail.com" in text

    privacy = pages["/privacy"].text
    assert "Firebase" in privacy
    assert "Firestore" in privacy
    assert "favorit" in privacy.lower()
    assert "alerta" in privacy.lower()
    assert "token" in privacy.lower()

    delete = pages["/delete-account"].text
    assert "Eliminar cuenta" in delete
    assert "Delete account" in delete
