"""OAuth exchange, state ownership, one-use claims and credential storage regressions."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select

from app.api import admin as admin_api
from app.db import utcnow
from app.models import Account, Admin, AdminSession, Channel, OAuthState
from app.plugins.transport import UpstreamTransport


@pytest.fixture()
async def oauth_channel(admin, container):
    response = await admin.post("/admin/api/channels", {
        "name": "OAuth provider",
        "plugin_id": "openai-relay",
        "config": {
            "base_url": "https://provider.example",
            "oauth_authorize_url": "https://provider.example/authorize",
            "oauth_token_url": "https://provider.example/token",
            "oauth_client_id": "client-id",
        },
    })
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def begin(admin, channel_id, name="OAuth account"):
    response = await admin.post(f"/admin/api/channels/{channel_id}/oauth/begin", {"account_name": name})
    assert response.status_code == 200, response.text
    return parse_qs(urlsplit(response.json()["authorize_url"]).query)


async def callback(admin, state):
    return await admin.get(f"/admin/api/auth/oauth/callback?code=one-use-code&state={state}")


def mock_provider(monkeypatch, handler):
    monkeypatch.setattr(UpstreamTransport, "_client", lambda self, timeout: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False, trust_env=False,
    ))


@pytest.mark.asyncio
async def test_exchange_posts_one_form_and_stores_only_in_vault(admin, container, oauth_channel, monkeypatch):
    params = await begin(admin, oauth_channel)
    with container.session_factory() as db:
        row = db.scalar(select(OAuthState))
        version, verifier, account_id = json.loads(row.code_verifier)
        assert version == 1 and account_id is None
        assert db.get(AdminSession, row.admin_session_id) is not None
        assert len(row.code_verifier) <= 160
    calls = []

    def provider(request):
        calls.append(request)
        assert request.method == "POST"
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        assert parse_qs(request.content.decode()) == {
            "grant_type": ["authorization_code"], "code": ["one-use-code"],
            "redirect_uri": params["redirect_uri"], "client_id": ["client-id"], "code_verifier": [verifier],
        }
        with container.session_factory() as db:
            assert db.scalar(select(OAuthState)).consumed_at is not None
        return httpx.Response(200, json={"access_token": "secret-access", "refresh_token": "secret-refresh", "expires_in": 3600})

    mock_provider(monkeypatch, provider)
    response = await callback(admin, params["state"][0])
    assert response.status_code == 200, response.text
    assert (await callback(admin, params["state"][0])).status_code == 400
    assert len(calls) == 1
    with container.session_factory() as db:
        account = db.get(Account, response.json()["account_id"])
        assert container.vault.get(account.credential_ref)["access_token"] == "secret-access"
        assert account.credential_expires_at > utcnow()
        assert "secret-access" not in json.dumps(db.get(Channel, oauth_channel).config)
        assert "secret-refresh" not in json.dumps(db.get(Channel, oauth_channel).config)
    assert "secret-access" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 404, 405, 415, 307])
async def test_exchange_failure_consumes_state_without_retry(admin, container, oauth_channel, monkeypatch, status):
    params = await begin(admin, oauth_channel)
    calls = []

    def provider(request):
        calls.append(request)
        return httpx.Response(status, headers={"location": "https://provider.example/redirect"}, json={"error": "denied"})

    mock_provider(monkeypatch, provider)
    response = await callback(admin, params["state"][0])
    assert response.status_code == 502, response.text
    assert (await callback(admin, params["state"][0])).status_code == 400
    assert len(calls) == 1
    with container.session_factory() as db:
        assert db.scalar(select(OAuthState)).consumed_at is not None
        assert db.scalar(select(Account)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["revoked", "expired", "inactive", "missing", "other_session"])
async def test_callback_requires_live_owning_admin_session(admin, container, oauth_channel, monkeypatch, invalid):
    params = await begin(admin, oauth_channel)
    with container.session_factory() as db:
        session = db.scalar(select(AdminSession))
        if invalid == "revoked":
            session.revoked_at = utcnow()
        elif invalid == "expired":
            session.expires_at = utcnow() - timedelta(seconds=1)
        elif invalid == "inactive":
            db.get(Admin, session.admin_id).active = False
        db.commit()
    if invalid == "missing":
        admin.client.cookies.clear()
    elif invalid == "other_session":
        await admin.login()

    def provider(request):
        raise AssertionError("invalid administrator session reached provider")

    mock_provider(monkeypatch, provider)
    response = await callback(admin, params["state"][0])
    assert response.status_code == (403 if invalid == "other_session" else 401), response.text
    with container.session_factory() as db:
        assert db.scalar(select(OAuthState)).consumed_at is None


@pytest.mark.asyncio
async def test_reauth_updates_exact_account_after_rename(admin, container, oauth_channel, monkeypatch):
    with container.session_factory() as db:
        first = Account(channel_id=oauth_channel, name="shared-name", auth_type="oauth", credential_ref="old-credential")
        second = Account(channel_id=oauth_channel, name="shared-name", auth_type="oauth", credential_ref="untouched")
        db.add_all([first, second])
        db.commit()
        first_id, second_id = first.id, second.id
    container.vault.put("old-credential", {"access_token": "old"})
    container.vault.put("untouched", {"access_token": "other"})
    response = await admin.post(f"/admin/api/accounts/{first_id}/reauth")
    assert response.status_code == 200, response.text
    state = parse_qs(urlsplit(response.json()["authorize_url"]).query)["state"][0]
    with container.session_factory() as db:
        db.get(Account, first_id).name = "renamed-account"
        db.commit()
    mock_provider(monkeypatch, lambda request: httpx.Response(200, json={"access_token": "replacement"}))
    response = await callback(admin, state)
    assert response.status_code == 200, response.text
    assert response.json()["account_id"] == first_id
    with container.session_factory() as db:
        assert db.get(Account, first_id).name == "renamed-account"
        assert container.vault.get(db.get(Account, first_id).credential_ref)["access_token"] == "replacement"
        assert db.get(Account, second_id).credential_ref == "untouched"
        assert container.vault.get("untouched")["access_token"] == "other"


@pytest.mark.asyncio
async def test_new_authorization_does_not_replace_same_named_account(admin, container, oauth_channel, monkeypatch):
    with container.session_factory() as db:
        existing = Account(channel_id=oauth_channel, name="OAuth account", credential_ref="untouched")
        db.add(existing)
        db.commit()
        existing_id = existing.id
    params = await begin(admin, oauth_channel)
    mock_provider(monkeypatch, lambda request: httpx.Response(200, json={"access_token": "new"}))
    response = await callback(admin, params["state"][0])
    assert response.status_code == 200, response.text
    assert response.json()["account_id"] != existing_id
    with container.session_factory() as db:
        assert db.get(Account, existing_id).credential_ref == "untouched"


@pytest.mark.asyncio
async def test_concurrent_callback_claims_state_before_exchange(admin, container, oauth_channel, monkeypatch):
    params = await begin(admin, oauth_channel)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def provider(request):
        calls.append(request)
        started.set()
        await release.wait()
        return httpx.Response(200, json={"access_token": "new"})

    mock_provider(monkeypatch, provider)
    first = asyncio.create_task(callback(admin, params["state"][0]))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        second = await callback(admin, params["state"][0])
        assert second.status_code == 400, second.text
    finally:
        release.set()
        response = await first
    assert response.status_code == 200, response.text
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["expired", "legacy"])
async def test_invalid_state_never_reaches_provider(admin, container, oauth_channel, monkeypatch, invalid):
    params = await begin(admin, oauth_channel)
    with container.session_factory() as db:
        row = db.scalar(select(OAuthState))
        if invalid == "expired":
            row.expires_at = utcnow() - timedelta(seconds=1)
        else:
            row.code_verifier = "legacy-unbound-verifier"
        db.commit()

    def provider(request):
        raise AssertionError("invalid state reached provider")

    mock_provider(monkeypatch, provider)
    assert (await callback(admin, params["state"][0])).status_code == 400


@pytest.mark.asyncio
async def test_deleted_reauth_target_is_not_recreated(admin, container, oauth_channel, monkeypatch):
    with container.session_factory() as db:
        account = Account(channel_id=oauth_channel, name="deleted", auth_type="oauth")
        db.add(account)
        db.commit()
        account_id = account.id
    response = await admin.post(f"/admin/api/accounts/{account_id}/reauth")
    state = parse_qs(urlsplit(response.json()["authorize_url"]).query)["state"][0]

    def provider(request):
        with container.session_factory() as db:
            db.delete(db.get(Account, account_id))
            db.commit()
        return httpx.Response(200, json={"access_token": "new"})

    mock_provider(monkeypatch, provider)
    response = await callback(admin, state)
    assert response.status_code == 404, response.text
    with container.session_factory() as db:
        assert db.scalar(select(Account)) is None
        assert db.scalar(select(OAuthState)).consumed_at is not None
    assert list(container.vault.root.glob("*.cred")) == []


@pytest.mark.asyncio
async def test_failed_account_commit_preserves_old_vault_credential(admin, container, oauth_channel, monkeypatch):
    with container.session_factory() as db:
        account = Account(channel_id=oauth_channel, name="existing", auth_type="oauth", credential_ref="original")
        db.add(account)
        db.commit()
        account_id = account.id
    container.vault.put("original", {"access_token": "old"})
    response = await admin.post(f"/admin/api/accounts/{account_id}/reauth")
    state = parse_qs(urlsplit(response.json()["authorize_url"]).query)["state"][0]
    mock_provider(monkeypatch, lambda request: httpx.Response(200, json={"access_token": "new"}))
    original_audit = admin_api.audit

    def fail_complete(db, actor, action, *args, **kwargs):
        if action == "oauth.complete":
            raise RuntimeError("database failure")
        return original_audit(db, actor, action, *args, **kwargs)

    monkeypatch.setattr(admin_api, "audit", fail_complete)
    with pytest.raises(RuntimeError, match="database failure"):
        await callback(admin, state)
    with container.session_factory() as db:
        assert db.get(Account, account_id).credential_ref == "original"
        assert db.scalar(select(OAuthState)).consumed_at is not None
    assert container.vault.get("original")["access_token"] == "old"
    assert [path.stem for path in container.vault.root.glob("*.cred")] == ["original"]


@pytest.mark.asyncio
async def test_session_cookie_allows_oauth_top_level_redirect(admin):
    response = await admin.client.post("/admin/api/auth/login", json={"username": "admin", "password": "test-admin-password"})
    assert response.status_code == 200, response.text
    cookies = response.headers.get_list("set-cookie")
    assert any(cookie.startswith("neorouter_session=") and "SameSite=lax" in cookie for cookie in cookies)
    assert any(cookie.startswith("neorouter_csrf=") and "SameSite=strict" in cookie for cookie in cookies)
