"""Authentik API client (async, paginated).

Ported from legacy ``onbot/api_client_authentik.py`` onto the async :class:`BaseApiClient`.
Fixes carried over from BATTLE_PLAN §3: full pagination (legacy read only page 1), no stray
``print`` debugging, and typed errors via the base client.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from onbot.clients.base import BaseApiClient
from onbot.logging import get_logger
from onbot.utils import dict_has_nested_attr

log = get_logger(__name__)

_DEFAULT_PAGE_SIZE = 100


def _total(page: Any) -> int | None:
    """The entry count Authentik reports for the whole listing (``pagination.count``)."""
    count = ((page or {}).get("pagination") or {}).get("count")
    return count if isinstance(count, int) else None


def _same_json_value(have: Any, want: Any) -> bool:
    """Equality as JSON sees it: ``true`` is not ``1``, and ``"true"`` is not ``true``."""
    if isinstance(want, bool) or isinstance(have, bool):
        return type(have) is type(want) and have == want
    if isinstance(want, int | float) and isinstance(have, int | float):
        return have == want
    if isinstance(want, dict) and isinstance(have, dict):
        return want.keys() == have.keys() and all(_same_json_value(have[k], want[k]) for k in want)
    if isinstance(want, list) and isinstance(have, list):
        return len(want) == len(have) and all(_same_json_value(h, w) for h, w in zip(have, want, strict=True))
    return type(have) is type(want) and have == want


def attributes_match(attributes: Any, wanted: dict[str, Any]) -> bool:
    """Whether an Authentik object's ``attributes`` carry every key of ``wanted`` with exactly its value.

    The client-side twin of Authentik's ``attributes`` query filter (``attributes__<key>=<value>``,
    where ``__`` in a key descends into nested attributes). Every listing that asks the server for
    that filter re-checks its answer with this: Authentik 2026.11 removed the filter from
    ``/core/groups/`` and ``/core/users/``, and a server that does not know a query parameter drops it
    silently and answers with every object instead of the matching ones.
    """
    if not isinstance(attributes, dict):
        return False
    for key, want in wanted.items():
        current: Any = attributes
        for part in str(key).split("__"):
            if not isinstance(current, dict) or part not in current:
                return False
            current = current[part]
        if not _same_json_value(current, want):
            return False
    return True


def _next_page_params(page: Any, current: dict[str, Any]) -> dict[str, Any] | None:
    """Authentik paginates with ``pagination.next`` holding the next page number (0 = end)."""
    pagination = (page or {}).get("pagination", {})
    next_page = pagination.get("next")
    if not next_page:
        return None
    return {**current, "page": next_page}


class ApiClientAuthentik(BaseApiClient):
    def __init__(self, url: str, api_key: str, **kwargs: Any) -> None:
        super().__init__(base_url=f"{url.rstrip('/')}/api/v3", auth_token=api_key, **kwargs)
        # Listing kinds ("users", "groups") whose server-side attribute filter was seen ignored.
        self._attribute_filter_ignored: set[str] = set()

    async def list_users(
        self,
        *,
        filter_groups_by_name: str | Sequence[str] | None = None,
        filter_groups_by_pk: str | Sequence[str] | None = None,
        filter_by_path: str | None = None,
        filter_by_username: str | None = None,
        filter_by_attribute: str | dict[str, Any] | None = None,
        filter_is_superuser: bool | None = None,
        filter_is_active: bool | None = True,
    ) -> list[dict[str, Any]]:
        """List users (https://<authentik>/api/v3/#get-/core/users/), following all pages.

        ``filter_by_username`` is an exact match, and is only ever a *narrowing* hint: an Authentik
        that does not recognise the parameter drops it and answers with every user instead of none.
        Callers who act on the result (see :mod:`onbot.reconciler.global_admins`) must therefore
        re-check ``username`` themselves rather than trusting the server to have filtered.
        """
        wanted_attributes = (
            json.loads(filter_by_attribute) if isinstance(filter_by_attribute, str) else filter_by_attribute
        )
        params = {
            "groups_by_name": filter_groups_by_name,
            "groups_by_pk": filter_groups_by_pk,
            "attributes": json.dumps(wanted_attributes) if wanted_attributes else None,
            "is_superuser": filter_is_superuser,
            "is_active": filter_is_active,
            "path": filter_by_path,
            "username": filter_by_username,
            "page_size": _DEFAULT_PAGE_SIZE,
        }
        users: list[dict[str, Any]] = await self.paginate_collect(
            "core/users/",
            params=params,
            extract_items=lambda page: page["results"],
            next_params=_next_page_params,
            total=_total,
            item_key=lambda user: user["pk"],
        )
        if wanted_attributes:
            users = self._recheck_attributes(users, wanted_attributes, "users")
        return users

    def _recheck_attributes(
        self, items: list[dict[str, Any]], wanted: dict[str, Any], kind: str
    ) -> list[dict[str, Any]]:
        """Keep the objects whose own ``attributes`` match ``wanted``; the server filter is only a hint.

        Logged once per listing kind and process while the server answers with non-matching objects,
        so an Authentik that dropped the filter is visible without flooding every 15s poll.
        """
        kept = [item for item in items if attributes_match(item.get("attributes"), wanted)]
        dropped = len(items) - len(kept)
        if dropped and kind not in self._attribute_filter_ignored:
            self._attribute_filter_ignored.add(kind)
            log.warning(
                "Authentik answered the %s query filtered by attributes %s with %d %s that do not "
                "carry them (it no longer applies the `attributes` filter, as since Authentik "
                "2026.11). They are left out; onbot filters by the attributes itself.",
                kind,
                json.dumps(wanted),
                dropped,
                kind,
            )
        return kept

    async def list_groups(
        self,
        *,
        filter_members_by_username: str | Sequence[str] | None = None,
        filter_members_by_pk: str | Sequence[str] | None = None,
        filter_by_attribute: dict[str, Any] | None = None,
        filter_is_superuser: bool | None = None,
        filter_has_attributes: Sequence[str] | None = None,
        filter_has_non_empty_attributes: Sequence[str] | None = None,
        include_inactive_users_obj: bool = False,
        include_users: bool = True,
    ) -> list[dict[str, Any]]:
        """List groups (https://<authentik>/api/v3/#get-/core/groups/), following all pages.

        ``filter_has_attributes`` / ``filter_has_non_empty_attributes`` are client-side filters on
        dotted attribute paths (Authentik's query API can't express them). Inactive users are
        stripped from each group's ``users_obj`` unless ``include_inactive_users_obj``.

        ``include_users=False`` asks Authentik to leave out ``users_obj`` (the embedded user objects of
        every member); ``users``, the members' pks, stays. A caller that only needs the pks saves most
        of the payload with it (W8R-05). An Authentik that does not know the parameter sends
        ``users_obj`` anyway, which is harmless.
        """
        params = {
            "members_by_username": filter_members_by_username,
            "members_by_pk": filter_members_by_pk,
            "attributes": (json.dumps(filter_by_attribute) if filter_by_attribute else None),
            "is_superuser": filter_is_superuser,
            "include_users": None if include_users else "false",
            "page_size": _DEFAULT_PAGE_SIZE,
        }
        groups: list[dict[str, Any]] = await self.paginate_collect(
            "core/groups/",
            params=params,
            extract_items=lambda page: page["results"],
            next_params=_next_page_params,
            total=_total,
            item_key=lambda group: group["pk"],
        )

        if filter_by_attribute:
            groups = self._recheck_attributes(groups, filter_by_attribute, "groups")

        if not include_inactive_users_obj:
            for group in groups:
                self._remove_inactive_users_from_group(group)

        if filter_has_attributes:
            groups = [
                g
                for g in groups
                if any(
                    dict_has_nested_attr(g.get("attributes", {}), attr.split("."))
                    for attr in filter_has_attributes
                )
            ]
        if filter_has_non_empty_attributes:
            groups = [
                g
                for g in groups
                if any(
                    dict_has_nested_attr(g.get("attributes", {}), attr.split("."), must_have_val=True)
                    for attr in filter_has_non_empty_attributes
                )
            ]
        return groups

    @staticmethod
    def _remove_inactive_users_from_group(group: dict[str, Any]) -> None:
        # `users_obj` is null when the listing asked for no user objects (`include_users=false`).
        if group.get("users_obj") is not None:
            group["users_obj"] = [u for u in group["users_obj"] if u.get("is_active") is True]
