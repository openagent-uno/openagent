"""/api/providers — LLM provider rows (v0.12 schema).

The ``providers`` SQLite table holds one row per ``(name, framework)``
pair. Provider edits hot-reload on the next message via
``Agent.refresh_registries`` → ``_hydrate_providers_from_db``.

Endpoints:

  GET    /api/providers             — list (masked keys)
  GET    /api/providers/{id}        — fetch one (masked key)
  POST   /api/providers             — create/upsert {name, framework, api_key?, base_url?}
  PUT    /api/providers/{id}        — update
  DELETE /api/providers/{id}        — delete; FK cascade wipes its models
  POST   /api/providers/{id}/enable   — flip enabled=1
  POST   /api/providers/{id}/disable  — flip enabled=0
  POST   /api/providers/{id}/test   — smoke-test a round-trip
"""

from __future__ import annotations
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aiohttp import web

from openagent_server.gateway.api._common import gateway_db as _db
from openagent_server.provider_management import MEMBER_PROVIDER


def _mask_key(key: str | None) -> str:
    """Show only last 4 chars of an API key."""
    if not key or len(key) <= 4:
        return "****"
    return "****" + key[-4:]


def _shape_metadata(metadata: Any) -> dict[str, Any]:
    """Provider metadata without credentials.

    ``metadata.accounts`` is Core's credential pool: every entry's ``api_key``
    is write-only like the provider's own key and is shown as
    ``api_key_display`` (the same rule as Core's management API).
    """
    if not isinstance(metadata, dict):
        return {}
    accounts = metadata.get("accounts")
    if not isinstance(accounts, list):
        return metadata
    shaped = []
    for account in accounts:
        if isinstance(account, dict):
            key = account.get("api_key")
            account = {k: v for k, v in account.items() if k != "api_key"}
            account["api_key_display"] = "—" if key is None else (key if isinstance(key, str) and key.startswith("${") else _mask_key(key))
        shaped.append(account)
    return {**metadata, "accounts": shaped}


def _shape_provider(row: dict[str, Any], *, member: bool = False) -> dict[str, Any]:
    """Project connection settings visible to this operator."""
    from openagent_core.administration import public_provider

    provider = public_provider({**row, "metadata": row.get("metadata") or {}})
    if member:
        budget_group = provider["metadata"].get("budget_group")
        provider.update(
            api_key_display="—",
            base_url=None,
            metadata={"budget_group": budget_group} if isinstance(budget_group, str) else {},
        )
    return provider


def _parse_provider_id(request: "web.Request") -> int | None:
    raw = request.match_info.get("id")
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


async def handle_list(request: web.Request) -> web.Response:
    from aiohttp import web as _web
    db = _db(request)
    if db is None:
        return _web.json_response({"providers": []})
    rows = await db.list_providers()
    member = bool(request.get(MEMBER_PROVIDER))
    return _web.json_response({
        "providers": [_shape_provider(row, member=member) for row in rows],
        "can_manage_connections": not member,
    })


async def handle_get(request: web.Request) -> web.Response:
    from aiohttp import web as _web
    db = _db(request)
    pid = _parse_provider_id(request)
    if db is None:
        return _web.json_response({"error": "DB not available"}, status=500)
    if pid is None:
        return _web.json_response({"error": "invalid provider id"}, status=400)
    row = await db.get_provider(pid)
    if row is None:
        return _web.json_response({"error": f"Provider id={pid} not found"}, status=404)
    return _web.json_response({"provider": _shape_provider(row, member=bool(request.get(MEMBER_PROVIDER)))})


async def handle_create(request: web.Request) -> web.Response:
    """POST body: {name, framework, kind?, api_key?, base_url?, enabled?, metadata?}.

    ``kind`` defaults to ``'llm'``. For audio providers (e.g. ElevenLabs)
    pass ``kind='tts'`` and any framework string the schema accepts —
    ``upsert_provider`` enforces the LLM whitelist only when ``kind='llm'``.
    """
    from aiohttp import web as _web
    from openagent_core.core.logging import elog
    from openagent_core.memory.db import VALID_FRAMEWORKS
    from openagent_core.models.catalog import LLM_FRAMEWORKS

    db = _db(request)
    if db is None:
        return _web.json_response({"error": "DB not available"}, status=500)
    body = await request.json() if request.can_read_body else {}
    name = str(body.get("name") or "").strip()
    framework = str(body.get("framework") or "").strip()
    kind = str(body.get("kind") or "llm").strip()
    if not name:
        return _web.json_response({"error": "name is required"}, status=400)
    if kind not in ("llm", "tts", "stt"):
        return _web.json_response(
            {"error": "kind must be one of llm/tts/stt"},
            status=400,
        )
    # LLM-kind rows are still gated by the historical whitelist; audio
    # rows can use any framework the schema accepts.
    if kind == "llm" and framework not in LLM_FRAMEWORKS:
        return _web.json_response(
            {"error": f"framework must be one of {list(LLM_FRAMEWORKS)} for kind='llm'"},
            status=400,
        )
    if kind != "llm" and framework not in VALID_FRAMEWORKS:
        return _web.json_response(
            {"error": f"framework must be one of {list(VALID_FRAMEWORKS)}"},
            status=400,
        )
    try:
        from openagent_server.provider_management import for_request
        admin,context=await for_request(request)
        created=await admin.create_provider(context,dict(name=name,framework=framework,
            api_key=(body.get("api_key") or None),base_url=(body.get("base_url") or None),
            enabled=bool(body.get("enabled",True)),metadata=body.get("metadata") or {},kind=kind))
        pid=created['id']
    except ValueError as e:
        return _web.json_response({"error": str(e)}, status=400)
    elog("provider.created", provider_id=pid, name=name, framework=framework, kind=kind)
    row = await db.get_provider(pid)
    return _web.json_response({"ok": True, "provider": _shape_provider(row)}, status=201)


async def handle_update(request: web.Request) -> web.Response:
    """PUT body merges into the existing row — omitted fields stay.

    ``framework`` is immutable; attempts to change it return 400.
    """
    from aiohttp import web as _web

    db = _db(request)
    pid = _parse_provider_id(request)
    if db is None:
        return _web.json_response({"error": "DB not available"}, status=500)
    if pid is None:
        return _web.json_response({"error": "invalid provider id"}, status=400)
    existing = await db.get_provider(pid)
    if existing is None:
        return _web.json_response({"error": f"Provider id={pid} not found"}, status=404)
    body = await request.json() if request.can_read_body else {}
    # Framework is immutable — change requires delete + recreate.
    if "framework" in body and body["framework"] != existing["framework"]:
        return _web.json_response(
            {"error": "framework is immutable; delete + recreate the provider instead"},
            status=400,
        )
    # ``kind`` is also immutable — flipping a TTS row into LLM (or
    # vice-versa) would make it visible to the wrong dispatcher.
    if "kind" in body and body["kind"] != existing.get("kind", "llm"):
        return _web.json_response(
            {"error": "kind is immutable; delete + recreate the provider instead"},
            status=400,
        )
    try:
        from openagent_server.provider_management import for_request
        admin,context=await for_request(request)
        await admin.update_provider(context,pid,{key:value for key,value in body.items()
            if key not in {"framework","kind"}})
        if existing.get("kind", "llm") == "llm" and {"api_key", "base_url", "metadata"} & set(body):
            # A new endpoint, key or account (a sign-in) can change what the
            # provider declares about its models.
            await admin.refresh_capabilities(context, pid)
    except PermissionError:
        raise _web.HTTPForbidden(text="Model administration is not authorized") from None
    except ValueError as e:
        return _web.json_response({"error": str(e)}, status=400)
    row = await db.get_provider(pid)
    return _web.json_response({
        "ok": True, "provider": _shape_provider(row, member=bool(request.get(MEMBER_PROVIDER))),
    })


async def handle_refresh_capabilities(request: web.Request) -> web.Response:
    """POST /api/providers/{id}/refresh-capabilities — re-read model media support.

    Applies the provider's current ``input_modalities`` declaration to every
    language model of this provider that nobody set by hand.
    """
    from aiohttp import web as _web

    pid = _parse_provider_id(request)
    if pid is None:
        return _web.json_response({"error": "invalid provider id"}, status=400)
    try:
        from openagent_server.provider_management import for_request
        admin, context = await for_request(request)
        result = await admin.refresh_capabilities(context, pid)
    except LookupError:
        return _web.json_response({"error": f"Provider id={pid} not found"}, status=404)
    except ValueError as e:
        return _web.json_response({"error": str(e)}, status=400)
    return _web.json_response({"ok": True, **result})


async def handle_delete(request: web.Request) -> web.Response:
    """Delete provider row. FK cascade wipes every model that referenced it."""
    from aiohttp import web as _web
    from openagent_core.core.logging import elog

    db = _db(request)
    pid = _parse_provider_id(request)
    if db is None:
        return _web.json_response({"error": "DB not available"}, status=500)
    if pid is None:
        return _web.json_response({"error": "invalid provider id"}, status=400)
    existing = await db.get_provider(pid)
    if existing is None:
        return _web.json_response({"error": f"Provider id={pid} not found"}, status=404)
    # Count how many models are about to be cascade-deleted so the caller
    # can surface the side effect.
    models = await db.list_models(provider_id=pid)
    from openagent_server.provider_management import for_request
    admin,context=await for_request(request)
    await admin.delete_provider(context,pid)
    elog(
        "provider.deleted", provider_id=pid, name=existing["name"],
        framework=existing["framework"], models_purged=len(models),
    )
    return _web.json_response({"ok": True, "models_purged": len(models)})


async def _handle_toggle(request: web.Request, enabled: bool) -> web.Response:
    from aiohttp import web as _web
    db = _db(request)
    pid = _parse_provider_id(request)
    if db is None or pid is None:
        return _web.json_response({"error": "invalid provider id"}, status=400)
    if await db.get_provider(pid) is None:
        return _web.json_response({"error": f"Provider id={pid} not found"}, status=404)
    from openagent_server.provider_management import for_request
    admin,context=await for_request(request)
    await admin.update_provider(context,pid,{"enabled":enabled})
    row = await db.get_provider(pid)
    return _web.json_response({"ok": True, "provider": _shape_provider(row)})


async def handle_enable(request: web.Request) -> web.Response:
    return await _handle_toggle(request, True)


async def handle_disable(request: web.Request) -> web.Response:
    return await _handle_toggle(request, False)


async def handle_test(request: web.Request) -> web.Response:
    """Round-trip a short prompt through the configured provider.

    The provider row is looked up by the URL's ``{id}`` — unambiguous
    when the same vendor is registered under both frameworks. Body is
    optional ``{model: <runtime_id or bare>}``.
    """
    from aiohttp import web as _web
    from openagent_core.models.runtime import run_provider_smoke_test

    body = await request.json() if request.can_read_body else {}
    db = _db(request)
    pid = _parse_provider_id(request)
    if db is None or pid is None:
        return _web.json_response({"error": "invalid provider id"}, status=400)
    provider_row = await db.get_provider(pid)
    if provider_row is None:
        return _web.json_response({"error": f"Provider id={pid} not found"}, status=404)

    # Build a fresh providers_config snapshot from the DB so freshly-added
    # keys are usable without waiting for the next message's hot-reload.
    providers_config = await db.materialise_providers_config()

    try:
        runtime_model, resp = await run_provider_smoke_test(
            provider_row["name"],
            providers_config,
            model_id=body.get("model") or body.get("model_id"),
            framework=provider_row["framework"],
            session_id="provider-test",
            db=db,
        )
        return _web.json_response({"ok": True, "model": runtime_model, "response": resp.content})
    except Exception as e:  # noqa: BLE001 — surfaced to caller
        return _web.json_response({"ok": False, "error": str(e)}, status=400)


async def handle_contract(request: "web.Request") -> "web.Response":
    """Advertise the installed Core connection contract for staged client upgrades."""
    from aiohttp import web
    from openagent_core.models.connections import ACCESS_TYPES, MODEL_KINDS, ACCOUNT_CONNECTION_FIELDS, PROVIDER_UPDATE_FIELDS
    return web.json_response({"version": 1, "access_types": sorted(ACCESS_TYPES),
                              "model_kinds": list(MODEL_KINDS),
                              "account_policy_fields": list(ACCOUNT_CONNECTION_FIELDS),
                              "provider_update_fields": list(PROVIDER_UPDATE_FIELDS),
                              "builtin_subscriptions": ["anthropic", "openai"]})
