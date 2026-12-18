from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from logto_management_skill import LogtoAPIError
from logto_management_skill.cli import main


USER = {"id": "user-id", "primaryEmail": "alice@example.com", "name": "Alice"}


def session(uid: str, client_id: str = "app-a") -> dict:
    return {
        "payload": {
            "uid": uid,
            "jti": f"jti-{uid}",
            "kind": "Session",
            "loginTs": 1796708717,
            "exp": 1797918317,
            "iat": 1796708715,
            "accountId": "user-id",
            "authorizations": {client_id: {"sid": f"sid-{uid}"}},
        },
        "lastSubmission": None,
        "clientId": client_id,
        "accountId": "user-id",
        "expiresAt": 1797918317475,
    }


def grant(grant_id: str, client_id: str = "app-a") -> dict:
    return {
        "id": grant_id,
        "payload": {"jti": grant_id, "kind": "Grant", "clientId": client_id, "iat": 1790000000, "exp": 1805000000},
        "expiresAt": 1805000000000,
    }


def routed(client, responses: dict):
    """Route mocked requests by (method, path); list values are consumed in order."""
    calls = []

    def handler(method, path, **kwargs):
        calls.append((method, path, kwargs.get("params")))
        value = responses[(method, path)]
        if isinstance(value, Seq):
            value = value.next()
        if isinstance(value, Exception):
            raise value
        return value

    client.request.side_effect = handler
    return calls


class Seq:
    def __init__(self, items):
        self.items = list(items)

    def next(self):
        return self.items.pop(0)


def seq(*items):
    return Seq(items)


def test_list_resolves_email_and_summarizes(client):
    routed(
        client,
        {
            ("GET", "/api/users"): [USER],
            ("GET", "/api/users/user-id/sessions"): {"sessions": [session("s1"), session("s2", "app-b")]},
            ("GET", "/api/users/user-id/grants"): {"grants": [grant("g1")]},
        },
    )
    result = client.user_sessions.list("alice@example.com")
    assert result["user"] == {"id": "user-id", "primaryEmail": "alice@example.com", "name": "Alice"}
    assert result["session_count"] == 2
    assert result["sessions"][1] == {
        "id": "s2",
        "login_at": "2026-12-08T05:45:17+00:00",
        "expires_at": "2026-12-22T05:45:17.475000+00:00",
        "client_ids": ["app-b"],
    }
    assert result["grants"][0]["client_id"] == "app-a"


def test_list_accepts_user_id_without_email_lookup(client):
    calls = routed(
        client,
        {
            ("GET", "/api/users/user-id"): USER,
            ("GET", "/api/users/user-id/sessions"): {"sessions": []},
            ("GET", "/api/users/user-id/grants"): {"grants": []},
        },
    )
    assert client.user_sessions.list("user-id")["session_count"] == 0
    assert not any(path == "/api/users" for _, path, _ in calls)


def test_unknown_email_is_404(client):
    routed(client, {("GET", "/api/users"): []})
    with pytest.raises(LogtoAPIError) as error:
        client.user_sessions.list("nobody@example.com")
    assert error.value.status_code == 404


def test_revoke_all_is_dry_run_by_default(client):
    calls = routed(
        client,
        {
            ("GET", "/api/users"): [USER],
            ("GET", "/api/users/user-id/sessions"): {"sessions": [session("s1")]},
            ("GET", "/api/users/user-id/grants"): {"grants": [grant("g1")]},
        },
    )
    result = client.user_sessions.revoke_all("alice@example.com")
    assert result["dry_run"] is True
    assert result["session_count"] == 1 and result["grant_count"] == 1
    assert result["execute_command"].endswith("--execute")
    assert all(method == "GET" for method, _, _ in calls)


def test_revoke_all_revokes_sessions_then_leftover_grants_and_verifies(client):
    calls = routed(
        client,
        {
            ("GET", "/api/users"): [USER],
            ("GET", "/api/users/user-id/sessions"): seq(
                {"sessions": [session("s1"), session("s2")]}, {"sessions": []}
            ),
            ("GET", "/api/users/user-id/grants"): seq(
                {"grants": [grant("g1"), grant("g2", "app-b")]},
                {"grants": [grant("g2", "app-b")]},
                {"grants": []},
            ),
            ("DELETE", "/api/users/user-id/sessions/s1"): None,
            ("DELETE", "/api/users/user-id/sessions/s2"): None,
            ("DELETE", "/api/users/user-id/grants/g2"): None,
        },
    )
    result = client.user_sessions.revoke_all("alice@example.com", execute=True)
    assert result["verified"] is True
    assert result["revoked_session_ids"] == ["s1", "s2"]
    assert result["revoked_grant_ids"] == ["g2"]
    deletes = [(path, params) for method, path, params in calls if method == "DELETE"]
    assert deletes == [
        ("/api/users/user-id/sessions/s1", {"revokeGrantsTarget": "all"}),
        ("/api/users/user-id/sessions/s2", {"revokeGrantsTarget": "all"}),
        ("/api/users/user-id/grants/g2", None),
    ]


def test_revoke_all_tolerates_already_revoked_items(client):
    gone = LogtoAPIError(404, {"message": "not found"}, "https://example.com/api")
    routed(
        client,
        {
            ("GET", "/api/users"): [USER],
            ("GET", "/api/users/user-id/sessions"): seq({"sessions": [session("s1")]}, {"sessions": []}),
            ("GET", "/api/users/user-id/grants"): seq({"grants": []}, {"grants": []}, {"grants": []}),
            ("DELETE", "/api/users/user-id/sessions/s1"): gone,
        },
    )
    result = client.user_sessions.revoke_all("alice@example.com", execute=True)
    assert result["verified"] is True
    assert result["revoked_session_ids"] == []


def test_revoke_all_propagates_non_404_errors(client):
    denied = LogtoAPIError(403, {"message": "forbidden"}, "https://example.com/api")
    routed(
        client,
        {
            ("GET", "/api/users"): [USER],
            ("GET", "/api/users/user-id/sessions"): {"sessions": [session("s1")]},
            ("GET", "/api/users/user-id/grants"): {"grants": []},
            ("DELETE", "/api/users/user-id/sessions/s1"): denied,
        },
    )
    with pytest.raises(LogtoAPIError) as error:
        client.user_sessions.revoke_all("alice@example.com", execute=True)
    assert error.value.status_code == 403


def test_revoke_all_fails_when_items_remain(client):
    routed(
        client,
        {
            ("GET", "/api/users"): [USER],
            ("GET", "/api/users/user-id/sessions"): seq(
                {"sessions": [session("s1")]}, {"sessions": [session("s9")]}
            ),
            ("GET", "/api/users/user-id/grants"): seq({"grants": []}, {"grants": []}, {"grants": []}),
            ("DELETE", "/api/users/user-id/sessions/s1"): None,
        },
    )
    with pytest.raises(RuntimeError, match="remain after revocation"):
        client.user_sessions.revoke_all("alice@example.com", execute=True)


@patch("logto_management_skill.cli.LogtoClient.from_env")
def test_cli_routes_user_sessions(from_env, capsys):
    client = MagicMock()
    client.user_sessions.list.return_value = {"session_count": 0}
    client.user_sessions.revoke_all.return_value = {"dry_run": True}
    from_env.return_value = client

    assert main(["user-sessions", "list", "alice@example.com"]) == 0
    assert json.loads(capsys.readouterr().out) == {"session_count": 0}
    client.user_sessions.list.assert_called_once_with("alice@example.com")

    assert main(["user-sessions", "revoke-all", "user-id"]) == 0
    client.user_sessions.revoke_all.assert_called_with("user-id", execute=False)
    assert main(["user-sessions", "revoke-all", "user-id", "--execute"]) == 0
    client.user_sessions.revoke_all.assert_called_with("user-id", execute=True)


def test_unknown_user_id_is_404(client):
    routed(client, {("GET", "/api/users/missing"): {}})
    with pytest.raises(LogtoAPIError) as error:
        client.user_sessions.list("missing")
    assert error.value.status_code == 404


def test_grant_summary_uses_jti_fallback_and_converts_times(client):
    bare = grant("g1")
    del bare["id"]
    routed(
        client,
        {
            ("GET", "/api/users/user-id"): USER,
            ("GET", "/api/users/user-id/sessions"): {"sessions": []},
            ("GET", "/api/users/user-id/grants"): {"grants": [bare]},
        },
    )
    assert client.user_sessions.list("user-id")["grants"] == [
        {
            "id": "g1",
            "client_id": "app-a",
            "issued_at": "2026-09-21T14:13:20+00:00",
            "expires_at": "2027-03-14T04:53:20+00:00",
        }
    ]


def test_revoke_all_tolerates_missing_grant_and_fails_on_remaining_grant(client):
    gone = LogtoAPIError(404, {"message": "not found"}, "https://example.com/api")
    routed(
        client,
        {
            ("GET", "/api/users/user-id"): USER,
            ("GET", "/api/users/user-id/sessions"): seq({"sessions": []}, {"sessions": []}),
            ("GET", "/api/users/user-id/grants"): seq(
                {"grants": []}, {"grants": [grant("g1")]}, {"grants": [grant("g1")]}
            ),
            ("DELETE", "/api/users/user-id/grants/g1"): gone,
        },
    )
    with pytest.raises(RuntimeError, match="remain after revocation"):
        client.user_sessions.revoke_all("user-id", execute=True)
