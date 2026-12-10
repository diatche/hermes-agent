"""Helpers for reading the effective fallback provider chain from config."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent.error_classifier import FailoverReason

logger = logging.getLogger(__name__)


def _normalized_base_url(value: Any) -> str:
    return value.strip().rstrip("/") if isinstance(value, str) else ""


def resolve_entry_api_key(entry: dict[str, Any] | None) -> str | None:
    """API key for one fallback entry: inline ``api_key``, else ``key_env``.

    Mirrors the custom-provider convention (``api_key_env`` accepted as alias); None when neither
    yields a value so ``resolve_runtime_provider`` falls through to standard credential resolution.
    ``key_env`` goes through ``agent.secret_scope.get_secret``, not raw ``os.getenv``: in a
    multiplexed gateway a bare env read ignores the active profile's scope and can return another
    profile's credential.
    """
    if not isinstance(entry, dict):
        return None
    if inline := str(entry.get("api_key") or "").strip():
        return inline
    if key_env := str(entry.get("key_env") or entry.get("api_key_env") or "").strip():
        from agent.secret_scope import get_secret
        return (get_secret(key_env) or "").strip() or None
    return None


def effective_runtime_provider(
    entry: dict[str, Any] | None, runtime: dict[str, Any] | None
) -> str:
    """Provider identity to persist/display for a resolved fallback entry.

    ``resolve_runtime_provider`` returns the bare billing class ``"custom"``
    for every named ``providers:`` / ``custom_providers:`` entry; the entry's
    configured id only survives in ``requested_provider``. Fallback resolvers
    that persist ``runtime["provider"]`` as the agent identity therefore label
    sessions/billing rows ``custom`` instead of the configured provider name —
    while the manual ``/model`` switch path correctly persists the named id
    (#98739). Same class as the delegation fix in ``tools/delegate_tool.py``.

    Returns the entry's requested identity when the resolved provider is the
    bare ``custom`` class; a genuinely ad-hoc endpoint (requested provider IS
    ``custom``) keeps the bare class unchanged.
    """
    runtime = runtime or {}
    resolved = str(runtime.get("provider") or "").strip()
    if resolved.lower() != "custom":
        return resolved
    requested = str(
        runtime.get("requested_provider")
        or (entry or {}).get("provider")
        or ""
    ).strip()
    if requested and requested.lower() != "custom":
        return requested
    return resolved


def pre_agent_fallback_notice(
    primary_provider: Any, primary_model: Any, fallback_provider: Any, fallback_model: Any
) -> str:
    """User-visible one-shot line for a provider switch made during credential resolution, before
    any AIAgent exists (#74349). Shared by the messaging gateway, the TUI/Desktop gateway and cron
    so the three pre-agent fallback paths cannot drift in wording."""
    primary_desc = "/".join(str(p).strip() for p in (primary_provider, primary_model) if p) or "primary"
    fallback_desc = "/".join(str(p).strip() for p in (fallback_provider, fallback_model) if p) or "fallback"
    return f"⚠️ Provider fallback: {primary_desc} unavailable; using {fallback_desc} for this response."



def _iter_fallback_entries(raw: Any) -> list[dict[str, Any]]:
    candidates = [raw] if isinstance(raw, dict) else raw if isinstance(raw, list) else []
    entries: list[dict[str, Any]] = []
    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        provider = str(entry.get("provider") or "").strip()
        model = str(entry.get("model") or "").strip()
        if not provider or not model:
            continue
        normalized = {**entry, "provider": provider, "model": model}
        base_url = _normalized_base_url(entry.get("base_url"))
        if base_url:
            normalized["base_url"] = base_url
        entries.append(normalized)
    return entries


def _entry_identity(entry: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(entry.get("provider") or "").strip().lower(),
        str(entry.get("model") or "").strip().lower(),
        _normalized_base_url(entry.get("base_url")).lower(),
    )


def get_fallback_chain(config: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return the effective fallback chain merged across old and new config keys.

    ``fallback_providers`` remains the primary source of truth and keeps its order. Legacy
    ``fallback_model`` entries are appended afterwards unless they target the same
    provider/model/base_url route as an earlier entry. The returned list always contains fresh dict
    copies.
    """
    config = config or {}
    chain: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for key in ("fallback_providers", "fallback_model"):
        for entry in _iter_fallback_entries(config.get(key)):
            identity = _entry_identity(entry)
            if identity not in seen:
                seen.add(identity)
                chain.append(entry)
    return chain


def _apply_reason_policy(chain: list[dict[str, Any]], policy: dict[str, Any]) -> list[dict[str, Any]]:
    if "fallback_on" not in policy:
        return chain
    from agent.error_classifier import FailoverReason

    reasons = policy["fallback_on"]
    valid = {reason.value for reason in FailoverReason}
    if not isinstance(reasons, list) or any(not isinstance(r, str) or r not in valid for r in reasons):
        logger.warning("fallback_on must be a list of known failure reasons; disabling the selected fallback chain")
        return []
    if not reasons:
        return []
    allowed = tuple(dict.fromkeys(reasons))
    # Carry the original policy through cached agents, cron admission and inherited delegation.
    return [{**entry, "_fallback_on": allowed} for entry in chain]


def fallback_reason_allowed(entry: dict[str, Any], reason: FailoverReason | None) -> bool:
    """An unrestricted chain retains legacy behavior, including unclassified failures."""
    return "_fallback_on" not in entry or (reason is not None and reason.value in entry["_fallback_on"])


def select_global_fallback_chain(config: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Effective global policy, separate from raw chain reads used by fallback editors."""
    return _apply_reason_policy(get_fallback_chain(config), config or {})


def runtime_failure_reason(error: Exception) -> FailoverReason | None:
    """Map credential resolution failures without treating configuration bugs as network errors."""
    import socket
    import ssl

    import httpx
    from openai import APIConnectionError, APIStatusError

    from agent.error_classifier import FailoverReason, classify_api_error
    from hermes_cli.auth import is_rate_limited_auth_error
    from hermes_cli.auth_constants import AuthError

    if is_rate_limited_auth_error(error):
        return FailoverReason.rate_limit
    if isinstance(error, AuthError) and (error.relogin_required or error.code in {
        "invalid_grant", "invalid_token", "invalid_refresh_token", "refresh_token_reused",
    }):
        return FailoverReason.auth_permanent
    if isinstance(error, AuthError) and error.status_code is not None:
        # A token endpoint's 404/400 is not evidence that the *model* is unavailable.
        if error.status_code in (402, 429) or 500 <= error.status_code < 600:
            return classify_api_error(error, provider=error.provider).reason

    if isinstance(error, (APIStatusError, APIConnectionError)):
        return classify_api_error(error).reason

    # Auth adapters can wrap transport errors. Look through explicit causes only; an unrelated
    # exception in an exception handler must not turn a terminal credential failure into timeout.
    cur: BaseException | None = error
    seen: set[int] = set()
    reason = None
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return FailoverReason.ssl_cert_verification
        if isinstance(cur, (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError,
                            socket.gaierror, ConnectionError, TimeoutError)):
            classified = classify_api_error(cur).reason
            if classified is FailoverReason.ssl_cert_verification:
                return classified
            reason = FailoverReason.timeout
        elif isinstance(cur, httpx.HTTPStatusError) and reason is None:
            status = cur.response.status_code
            if status in (402, 429) or 500 <= status < 600:
                reason = classify_api_error(AuthError(str(cur), status_code=status)).reason
        cur = cur.__cause__
    if reason is None and isinstance(error, AuthError):
        return FailoverReason.auth
    return reason


def runtime_fallback_candidates(
    chain: list[dict[str, Any]], error: Exception, *, legacy_allowed: bool,
) -> list[dict[str, Any]]:
    """Filter providers before resolving any backup credentials; keep caller-specific legacy behavior."""
    reason = runtime_failure_reason(error) if any("_fallback_on" in entry for entry in chain) else None
    return [entry for entry in chain if (fallback_reason_allowed(entry, reason)
            if "_fallback_on" in entry else legacy_allowed)]


def auxiliary_reason_policy(config, provider, model, *, main_route=None, follows_main=False):
    """Selected reason policy for an auxiliary route, or None for an independent task."""
    if "fallback_on" not in config and not config.get("fallback_routes"):
        return None
    failed = primary_identity(provider, model, config)
    route = _matching_route(config, failed)
    if route is not None and "fallback_on" in route:
        return route
    if "fallback_on" not in config:
        return None
    saved = config.get("model")
    saved = saved if isinstance(saved, dict) else {}
    main_provider, main_model = main_route or (None, None)
    main = primary_identity(main_provider or saved.get("provider"),
                            main_model or saved.get("default") or saved.get("model"), config)
    return config if route is not None or follows_main or (all(failed) and failed == main) else None


def auxiliary_fallback_candidates(config, provider, model, reason, *, task_chain=None,
                                  main_route=None, follows_main=False):
    """Gate the task chain against the live main route, not the saved default."""
    if task_chain is None:
        route = _matching_route(config, primary_identity(provider, model, config))
        chain = (select_fallback_chain(config, provider, model) if route is not None and "fallback_on" in route
                 else select_global_fallback_chain(config))
    else:
        policy = auxiliary_reason_policy(config, provider, model, main_route=main_route, follows_main=follows_main)
        if policy is None:
            return task_chain
        chain = _apply_reason_policy([entry for entry in task_chain if isinstance(entry, dict)], policy)
    return [entry for entry in chain if fallback_reason_allowed(entry, reason)]


def current_cli_fallback_chain(primary, last_selected):
    """A successful read (including rule removal) supersedes the shell's last selection."""
    from hermes_cli.config_effective import load_user_config_effective
    try:
        config = load_user_config_effective(fail_closed=True)
    except Exception:
        return get_fallback_chain({"fallback_providers": last_selected})
    return select_fallback_chain(config, *primary)


def select_fallback_chain(
    config: dict[str, Any] | None, provider: str | None = None, model: str | None = None,
    *, default_chain: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Select one exact primary's policy; never recursively follow destination policies.

    Omitted identity fields use the configured primary. Both must be known to match. The first
    matching route replaces (rather than extends) the global/legacy chain, including an empty
    list. A malformed matching chain fails closed instead of accidentally enabling cloud fallback.
    ``default_chain`` preserves a caller's legacy chain source when scoped routes are absent.
    """
    config = config or {}
    routes = config.get("fallback_routes")
    if not isinstance(routes, list) or not routes:
        if default_chain is not None:
            return _apply_reason_policy(get_fallback_chain({"fallback_providers": default_chain}), config)
        return select_global_fallback_chain(config)
    primary = config.get("model") or {}
    if isinstance(primary, str):
        primary = {"default": primary}
    if isinstance(primary, dict):
        provider = provider or primary.get("provider")
        model = model or primary.get("default") or primary.get("model")
    identity = primary_identity(provider, model, config)
    route = _matching_route(config, identity)
    if route is not None:
        declared = route.get("fallback_providers")
        if not isinstance(declared, list):
            logger.warning("Matching fallback route %s/%s requires a fallback_providers list; disabling fallback",
                           *identity)
            return []
        policy = route if "fallback_on" in route else config
        return _apply_reason_policy(get_fallback_chain({"fallback_providers": declared}), policy)
    return select_global_fallback_chain(config)


def primary_identity(provider: Any, model: Any, config: dict | None = None) -> tuple[str, str]:
    # Same normalization on both sides, including provider-specific wire model spelling.
    from hermes_cli.models import normalize_provider
    from hermes_cli.model_normalize import normalize_model_for_provider
    provider = provider.strip().lower() if isinstance(provider, str) else ""
    # Resolve aliases against the SAME profile snapshot used for policy selection. Canonical
    # built-ins win over bare custom names, exactly as in runtime provider resolution.
    from hermes_cli.runtime_provider_custom import (
        _shadowed_by_builtin, _match_new_style_provider, _match_legacy_custom_provider,
    )
    from hermes_cli.config_providers import get_compatible_custom_providers
    from hermes_cli.providers import custom_provider_slug
    cfg = config or {}
    entry = None
    if provider and not _shadowed_by_builtin(provider):
        providers = cfg.get("providers")
        if isinstance(providers, dict):
            entry = _match_new_style_provider(provider, providers)
        if not entry:
            entry = _match_legacy_custom_provider(provider, get_compatible_custom_providers(cfg))
    provider = (custom_provider_slug(entry["name"], entry.get("provider_key", "")) if entry
                else normalize_provider(provider) if provider else "")
    model = model.strip().lower() if isinstance(model, str) else ""
    return provider, normalize_model_for_provider(model, provider) if model and provider else model


def _matching_route(config: dict, identity: tuple[str, str]) -> dict | None:
    routes = config.get("fallback_routes")
    if not all(identity) or not isinstance(routes, list):
        return None
    return next((route for route in routes if isinstance(route, dict) and isinstance(route.get("when"), dict)
                 and primary_identity(route["when"].get("provider"), route["when"].get("model"), config) == identity), None)


def matching_fallback_route(config: dict, provider: Any, model: Any) -> bool:
    """Distinguish an explicit (possibly empty) policy from the legacy no-match path."""
    return _matching_route(config, primary_identity(provider, model, config)) is not None


def agent_primary_route(agent: Any) -> tuple[str | None, str | None]:
    """Use the restoration snapshot while a cached agent is on a fallback destination."""
    primary = getattr(agent, "_primary_runtime", None)
    if not isinstance(primary, dict):
        primary = {}
    if route := primary.get("fallback_primary_route"):
        return tuple(route)
    provider = primary.get("provider") or getattr(agent, "provider", None)
    requested = primary.get("requested_provider") or getattr(agent, "requested_provider", None)
    if provider == "custom" and requested and requested != "auto":
        provider = requested
    return provider, primary.get("model") or getattr(agent, "model", None)


def bind_fallback_primary_route(agent: Any, route: tuple | None) -> None:
    """Retain startup policy in the restoration snapshot; an explicit model switch replaces it.

    Credential-resolution fallback precedes AIAgent construction, so its actual runtime snapshot
    names a destination. Keep the original policy identity without altering that runtime's existing
    restoration/cooldown behavior or recursively following the destination's scoped policy.
    """
    primary = getattr(agent, "_primary_runtime", None)
    if route is None:
        if isinstance(primary, dict):
            primary.pop("fallback_primary_route", None)
        return
    agent._primary_runtime = {**(primary if isinstance(primary, dict) else {}), "fallback_primary_route": route}


def scoped_fallback_chain(
    inherited: list[dict[str, Any]] | None, declared: Any, *, pinned: bool, owner: str,
) -> list[dict[str, Any]] | None:
    """Fallback chain for a route owner that can pin its own primary (delegated child, cron job).

    A pinned owner (explicit provider, endpoint or model) never borrows the *inherited* chain: the
    operator chose that route, and a chain entry is a different provider and usually a different
    model. Predictability beats liveness for an explicit pin. An unpinned owner inherits the chain
    when *declared* is absent/None. An explicit ``[]`` disables fallback either way; any other
    *declared* value is the owner's own chain, normalized by :func:`get_fallback_chain` (malformed
    entries are dropped; nothing usable left falls back to the pinned/inherited default).
    """
    default = None if pinned else (inherited or None)
    if declared is None:
        return default
    if declared == []:
        return None
    normalized = get_fallback_chain({"fallback_providers": declared})
    if not normalized:
        logger.warning("%s fallback_providers has no usable routes; using the %s default",
                       owner, "pinned" if pinned else "inherited")
    return normalized or default
