"""The Authentik client re-checks the server's ``attributes`` filter itself.

Authentik 2026.11 removed the ``attributes`` query filter from ``/core/groups/`` and
``/core/users/``. A server that does not know a query parameter drops it and answers with every
object, so a bot trusting the filter turned every Authentik group into a Matrix room.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest

from onbot.clients.authentik import ApiClientAuthentik, attributes_match


def _page(results: list[dict[str, Any]]) -> dict[str, Any]:
    return {"pagination": {"next": 0, "count": len(results)}, "results": results}


GROUPS = [
    {"pk": "g1", "name": "room", "attributes": {"is_chatroom": True}},
    {"pk": "g2", "name": "plain", "attributes": {}},
    {"pk": "g3", "name": "off", "attributes": {"is_chatroom": False}},
    {"pk": "g4", "name": "string", "attributes": {"is_chatroom": "true"}},
    {"pk": "g5", "name": "one", "attributes": {"is_chatroom": 1}},
    {"pk": "g6", "name": "no attributes key"},
]

USERS = [
    {"pk": 1, "username": "chat", "attributes": {"chat": {"enabled": True}}, "is_active": True},
    {"pk": 2, "username": "other", "attributes": {"chat": {"enabled": False}}, "is_active": True},
]


def _client(seen: list[httpx.Request]) -> ApiClientAuthentik:
    """An Authentik that ignores the ``attributes`` filter, like 2026.11 does."""

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/core/groups/"):
            return httpx.Response(200, json=_page(GROUPS))
        if request.url.path.endswith("/core/users/"):
            return httpx.Response(200, json=_page(USERS))
        return httpx.Response(404)

    return ApiClientAuthentik(
        "https://auth.test/",
        "key",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )


async def test_list_groups_rechecks_ignored_attribute_filter(caplog: pytest.LogCaptureFixture) -> None:
    seen: list[httpx.Request] = []
    client = _client(seen)
    with caplog.at_level(logging.WARNING):
        groups = await client.list_groups(filter_by_attribute={"is_chatroom": True}, include_users=False)
        again = await client.list_groups(filter_by_attribute={"is_chatroom": True}, include_users=False)
    assert [g["pk"] for g in groups] == ["g1"]
    assert [g["pk"] for g in again] == ["g1"]
    # The filter is still sent, for an Authentik that knows it.
    assert json.loads(seen[0].url.params["attributes"]) == {"is_chatroom": True}
    warnings = [r for r in caplog.records if "attributes" in r.getMessage()]
    assert len(warnings) == 1, "logged once per process, not on every poll"


async def test_list_groups_without_attribute_filter_keeps_everything() -> None:
    seen: list[httpx.Request] = []
    groups = await _client(seen).list_groups(include_users=False)
    assert len(groups) == len(GROUPS)
    assert "attributes" not in seen[0].url.params


@pytest.mark.parametrize("wanted", [{"chat__enabled": True}, json.dumps({"chat__enabled": True})])
async def test_list_users_rechecks_ignored_attribute_filter(wanted: Any) -> None:
    users = await _client([]).list_users(filter_by_attribute=wanted)
    assert [u["username"] for u in users] == ["chat"]


@pytest.mark.parametrize(
    ("attributes", "wanted", "expected"),
    [
        ({"a": True}, {"a": True}, True),
        ({"a": 1}, {"a": True}, False),
        ({"a": True}, {"a": 1}, False),
        ({"a": "true"}, {"a": True}, False),
        ({"a": 1}, {"a": 1.0}, True),
        ({"a": {"b": "x"}}, {"a__b": "x"}, True),
        ({"a": {"b": "x"}}, {"a__c": "x"}, False),
        ({"a": [1, 2]}, {"a": [1, 2]}, True),
        ({"a": True, "b": 2}, {"a": True, "b": 3}, False),
        (None, {"a": True}, False),
        ({}, {}, True),
    ],
)
def test_attributes_match(attributes: Any, wanted: dict[str, Any], expected: bool) -> None:
    assert attributes_match(attributes, wanted) is expected
