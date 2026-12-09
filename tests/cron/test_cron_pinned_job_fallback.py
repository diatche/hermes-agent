"""Cron pins reject the global fallback chain but may use an explicitly matching scoped route.

Two vectors share one policy (``cron.scheduler._job_fallback_chain``):

- credential resolution: a pinned primary never borrows ``fallback_providers``, but may walk the
  exact provider/model policy named by ``fallback_routes``;
- mid-run: the same selected chain is handed to ``AIAgent(fallback_model=...)``.

An endpoint pin remains exact because scoped routes do not identify endpoints. Unpinned jobs keep
inheriting the selected scoped/global policy at both points. Drives the real ``run_job`` with
AIAgent and ``resolve_runtime_provider`` mocked.
"""

from unittest.mock import MagicMock, patch

import pytest
import yaml

from cron import scheduler
from cron.scheduler import _CronJobConfig, _resolve_job_runtime, run_job
from hermes_cli.auth import AuthError

_CONFIG = (
    "model:\n"
    "  default: gpt-5.6-sol\n"
    "  provider: openai-codex\n"
    "fallback_providers:\n"
    "  - provider: openrouter\n"
    "    model: z-ai/glm-5.2\n"
)
_CHAIN = [{"provider": "openrouter", "model": "z-ai/glm-5.2"}]
_SCOPED_CHAIN = [{"provider": "openai-api", "model": "gpt-6.2-sol"}]
_SCOPED_CONFIG = _CONFIG + (
    "fallback_routes:\n"
    "  - when:\n"
    "      provider: openai-codex\n"
    "      model: gpt-6.2-sol\n"
    "    fallback_providers:\n"
    "      - provider: openai-api\n"
    "        model: gpt-6.2-sol\n"
)
_EMPTY_PRIMARY_CONFIG = (
    "model:\n"
    "  default: gpt-6.2-sol\n"
    "  provider: openai\n"
    "fallback_providers:\n"
    "  - provider: openrouter\n"
    "    model: global-backup\n"
    "fallback_routes:\n"
    "  - when: {provider: openai, model: gpt-6.2-sol}\n"
    "    fallback_providers: []\n"
    "  - when: {provider: custom, model: gpt-6.2-sol}\n"
    "    fallback_providers:\n"
    "      - {provider: openrouter, model: wrong-backup}\n"
)


def _runtime(provider):
    return {"api_key": "k", "base_url": "https://example.invalid/v1", "provider": provider,
            "api_mode": "chat_completions"}


def _run(tmp_path, job, *, primary_error=None, config_text=None, primary_runtime_provider=None, resolver=None):
    """Run *job*; the primary resolve raises *primary_error* (if any), fallback entries succeed.
    Returns ``(success, error, requested providers, AIAgent kwargs — {} when never built)``."""
    (tmp_path / "config.yaml").write_text(_CONFIG if config_text is None else config_text, encoding="utf-8")
    requested = []

    def resolve(**kwargs):
        requested.append(kwargs.get("requested"))
        if resolver is not None:
            return resolver(**kwargs)
        if kwargs.get("requested") in {"openrouter", "openai-api"}:
            return _runtime(kwargs["requested"])
        if primary_error is not None:
            raise primary_error
        return _runtime(primary_runtime_provider or kwargs.get("requested") or "openai-codex")

    with patch("cron.scheduler._hermes_home", tmp_path), \
         patch("cron.scheduler._get_hermes_home", return_value=tmp_path), \
         patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
         patch("hermes_cli.env_loader.load_hermes_dotenv"), \
         patch("hermes_cli.env_loader.reset_secret_source_cache"), \
         patch("hermes_state_registry.acquire", return_value=MagicMock()), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve), \
         patch("tools.mcp_tool_discovery.discover_mcp_tools", return_value=[]), \
         patch("run_agent.AIAgent") as agent_cls:
        agent_cls.return_value.run_conversation.return_value = {"final_response": "ok"}
        success, _output, _final, error = run_job(dict(job))
    kwargs = agent_cls.call_args.kwargs if agent_cls.called else {}
    return success, error, requested, kwargs


def _job(**pin):
    return {"id": "pin-job", "name": "pin job", "prompt": "hi", "model": None, "provider": None,
            "base_url": None, **pin}


PINS = [
    pytest.param({"provider": "anthropic", "model": "claude-sonnet-5"}, id="provider+model"),
    pytest.param({"model": "claude-sonnet-5"}, id="model-only"),
    pytest.param({"provider": "anthropic"}, id="provider-only"),
    pytest.param({"provider": "custom", "base_url": "http://127.0.0.1:8080/v1", "model": "local"},
                 id="endpoint"),
]


@pytest.mark.parametrize("pin", PINS)
def test_pinned_job_primary_auth_failure_does_not_land_on_the_global_chain(tmp_path, pin):
    success, error, requested, agent_kwargs = _run(
        tmp_path, _job(**pin), primary_error=AuthError("No credentials stored"))
    assert success is False
    assert "No credentials stored" in (error or "")
    assert "openrouter" not in requested
    assert agent_kwargs == {}  # the job failed; nothing ran on a substituted route


def test_pinned_job_dns_blip_does_not_land_on_the_global_chain(tmp_path):
    import httpx

    success, _error, requested, agent_kwargs = _run(
        tmp_path, _job(provider="xai-oauth", model="grok-4.5"),
        primary_error=httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known"))
    assert success is False
    assert set(requested) == {"xai-oauth"}  # preflight probe + real resolve; no chain entry
    assert agent_kwargs == {}


@pytest.mark.parametrize("pin", PINS)
def test_resolve_job_runtime_does_not_walk_the_chain_for_a_pinned_job(pin):
    """The resolver itself, below preflight (which can be off: ``cron.preflight: false``)."""
    jc = _CronJobConfig(cfg={"fallback_providers": list(_CHAIN)}, model=pin.get("model") or "gpt-5.6-sol",
                        model_cfg={}, cron_default_provider="")
    resolve = MagicMock(side_effect=AuthError("No credentials stored"))
    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", resolve):
        with pytest.raises(RuntimeError, match="No credentials stored"):
            _resolve_job_runtime(_job(**pin), "pin-job", jc)
    assert resolve.call_count == 1


def test_resolve_job_runtime_walks_the_chain_for_an_unpinned_job():
    jc = _CronJobConfig(cfg={"fallback_providers": list(_CHAIN)}, model="gpt-5.6-sol",
                        model_cfg={}, cron_default_provider="")

    def resolve(**kwargs):
        if kwargs.get("requested") == "openrouter":
            return _runtime("openrouter")
        raise AuthError("No credentials stored")

    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve):
        runtime, model = _resolve_job_runtime(_job(), "free-job", jc)
    assert (runtime["provider"], model) == ("openrouter", "z-ai/glm-5.2")


@pytest.mark.parametrize("pin", PINS)
def test_pinned_job_agent_gets_no_runtime_fallback_ladder(tmp_path, pin):
    success, error, _requested, agent_kwargs = _run(tmp_path, _job(**pin))
    assert (success, error) == (True, None)
    assert agent_kwargs["fallback_model"] is None


def test_pinned_job_walks_an_explicitly_matching_scoped_route_at_resolve_time(tmp_path):
    success, error, requested, agent_kwargs = _run(
        tmp_path,
        _job(provider="openai-codex", model="gpt-6.2-sol"),
        primary_error=AuthError("Invalid refresh token"),
        config_text=_SCOPED_CONFIG,
    )
    assert (success, error) == (True, None)
    assert requested == ["openai-codex", "openai-api"]
    assert (agent_kwargs["provider"], agent_kwargs["model"]) == ("openai-api", "gpt-6.2-sol")


@pytest.mark.parametrize(
    ("pin", "config_text"),
    [
        ({"provider": "openai-codex"}, _SCOPED_CONFIG.replace("default: gpt-5.6-sol", "default: gpt-6.2-sol")),
        ({"model": "gpt-6.2-sol"}, _SCOPED_CONFIG),
    ],
)
def test_partial_pin_completes_its_identity_before_matching_a_scoped_route(tmp_path, pin, config_text):
    success, error, requested, agent_kwargs = _run(
        tmp_path,
        _job(**pin),
        primary_error=AuthError("Invalid refresh token"),
        config_text=config_text,
    )
    assert (success, error) == (True, None)
    assert requested[-1] == "openai-api"
    assert (agent_kwargs["provider"], agent_kwargs["model"]) == ("openai-api", "gpt-6.2-sol")


def test_runtime_provider_normalization_does_not_reselect_another_scoped_policy(tmp_path):
    success, error, _requested, agent_kwargs = _run(
        tmp_path,
        _job(provider="openai", model="gpt-6.2-sol"),
        config_text=_EMPTY_PRIMARY_CONFIG,
        primary_runtime_provider="custom",
    )
    assert (success, error) == (True, None)
    assert agent_kwargs["provider"] == "custom"
    assert agent_kwargs["fallback_model"] == []


def test_pinned_job_gets_an_explicitly_matching_scoped_route_mid_run(tmp_path):
    success, error, _requested, agent_kwargs = _run(
        tmp_path,
        _job(provider="openai-codex", model="gpt-6.2-sol"),
        config_text=_SCOPED_CONFIG,
    )
    assert (success, error) == (True, None)
    assert agent_kwargs["fallback_model"] == _SCOPED_CHAIN


def test_pinned_job_does_not_borrow_an_unmatched_scoped_or_global_route(tmp_path):
    success, error, requested, agent_kwargs = _run(
        tmp_path,
        _job(provider="openai-codex", model="gpt-6.1-sol"),
        primary_error=AuthError("Invalid refresh token"),
        config_text=_SCOPED_CONFIG,
    )
    assert success is False
    assert "Invalid refresh token" in (error or "")
    assert requested == ["openai-codex"]
    assert agent_kwargs == {}


def test_endpoint_pinned_job_does_not_escape_through_a_model_scoped_route():
    from cron.scheduler import _job_fallback_chain

    cfg = yaml.safe_load(_SCOPED_CONFIG)
    assert _job_fallback_chain(
        _job(provider="openai-codex", model="gpt-6.2-sol", base_url="http://127.0.0.1:8080/v1"),
        cfg,
        provider="openai-codex",
        model="gpt-6.2-sol",
    ) is None


@pytest.mark.parametrize("destination", [" Auto ", "custom:auto"])
def test_scoped_auto_destination_cannot_resolve_global_client(tmp_path, monkeypatch, destination):
    from agent import auxiliary_client
    from run_agent import AIAgent

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    primary = {"provider": "private", "model": "primary"}
    cfg = {"model": {"provider": "private", "default": "primary"},
           "fallback_routes": [{"when": primary, "fallback_providers": [{"provider": destination, "model": "backup"}]}],
           "fallback_providers": [{"provider": "remote", "model": "backup"}]}
    success, error, _, kwargs = _run(tmp_path, _job(**primary), config_text=yaml.safe_dump(cfg))
    assert (success, error) == (True, None)
    # Exercise the real activation and auxiliary router. Only the unavailable main client
    # and the final global client construction are stubbed; no inference request is sent.
    with patch("model_tools.get_tool_definitions", return_value=[]), \
         patch("model_tools.check_toolset_requirements", return_value={}), \
         patch.object(auxiliary_client, "_try_main_provider_route", return_value=None), \
         patch.object(auxiliary_client, "_resolve_fallback_entry", return_value=(None, None)) as remote:
        agent = AIAgent(**kwargs)
        try:
            assert not agent._try_activate_fallback()
            remote.assert_not_called()
        finally:
            agent.close()


@pytest.mark.parametrize("primary_available", [False, True])
def test_environment_primary_keeps_scoped_policy(tmp_path, monkeypatch, primary_available):
    from hermes_cli.runtime_provider import resolve_runtime_provider

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_INFERENCE_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key" if primary_available else "")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    cfg = {"model": {"default": "primary"}, "fallback_providers": [{"provider": "wrong", "model": "global"}],
           "fallback_routes": [{"when": {"provider": "deepseek", "model": "primary"}, "fallback_providers": _CHAIN}]}
    success, error, requested, kwargs = _run(tmp_path, _job(model="primary"), config_text=yaml.safe_dump(cfg),
                                             resolver=resolve_runtime_provider)
    assert (success, error) == (True, None)
    assert kwargs["provider"] == ("deepseek" if primary_available else "openrouter")
    assert kwargs["fallback_model"] == _CHAIN
    assert "wrong" not in requested


def test_detected_primary_keeps_empty_policy(tmp_path, monkeypatch):
    from hermes_cli.runtime_provider import resolve_runtime_provider

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    cfg = {"model": {"provider": "auto", "default": "primary"}, "fallback_providers": _CHAIN,
           "fallback_routes": [{"when": {"provider": "openrouter", "model": "primary"}, "fallback_providers": []}]}
    success, error, _, kwargs = _run(tmp_path, _job(), config_text=yaml.safe_dump(cfg), resolver=resolve_runtime_provider)
    assert (success, error) == (True, None)
    assert kwargs["provider"] == "openrouter"
    assert kwargs["fallback_model"] == []


def test_detected_auth_error_admits_only_matching_pin(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cfg = {"model": {"provider": "auto", "default": "primary"}, "fallback_providers": _CHAIN,
           "fallback_routes": [{"when": {"provider": "deepseek", "model": "primary"}, "fallback_providers": _SCOPED_CHAIN}]}
    success, error, requested, kwargs = _run(tmp_path, _job(model="primary"), config_text=yaml.safe_dump(cfg),
                                             primary_error=AuthError("missing key", provider="deepseek"))
    assert (success, error) == (True, None)
    assert requested[-1] == "openai-api" and "openrouter" not in requested
    assert kwargs["fallback_model"] == _SCOPED_CHAIN


def test_unpinned_job_still_walks_the_global_chain_at_resolve_time(tmp_path):
    success, error, requested, agent_kwargs = _run(
        tmp_path, _job(), primary_error=AuthError("No Codex credentials stored"))
    assert (success, error) == (True, None)
    assert requested == [None, "openrouter"]
    assert (agent_kwargs["provider"], agent_kwargs["model"]) == ("openrouter", "z-ai/glm-5.2")


def test_unpinned_job_agent_inherits_the_global_chain_mid_run(tmp_path):
    success, error, _requested, agent_kwargs = _run(tmp_path, _job())
    assert (success, error) == (True, None)
    assert agent_kwargs["fallback_model"] == _CHAIN


def test_legacy_snapshot_keys_are_not_a_pin(tmp_path):
    """Records written before jobs followed the main model carry *_snapshot keys; they follow the
    main model now, so they keep the chain too."""
    job = _job(provider_snapshot="openai-codex", model_snapshot="gpt-5.6-sol")
    success, error, _requested, agent_kwargs = _run(tmp_path, job)
    assert (success, error) == (True, None)
    assert agent_kwargs["fallback_model"] == _CHAIN


def test_pinned_job_same_provider_credential_pool_still_loads(tmp_path):
    """Credential-pool rotation stays on the pinned provider; it is not the fallback chain."""
    pool = MagicMock()
    pool.has_credentials.return_value = True
    with patch("agent.credential_pool.load_pool", return_value=pool) as load_pool:
        success, error, _requested, agent_kwargs = _run(
            tmp_path, _job(provider="anthropic", model="claude-sonnet-5"))
    assert (success, error) == (True, None)
    load_pool.assert_called_once_with("anthropic")
    assert agent_kwargs["credential_pool"] is pool
    assert agent_kwargs["fallback_model"] is None


def test_pinned_job_failure_notice_does_not_promise_a_backup(monkeypatch):
    monkeypatch.setattr(scheduler, "load_config", lambda: {"fallback_providers": list(_CHAIN)})
    phrase = scheduler._fallback_chain_phrase(_job(provider="anthropic", model="claude-sonnet-5"))
    assert "pinned" in phrase and "--unpin" in phrase
    assert "succeeded" not in phrase
    assert scheduler._fallback_chain_phrase(_job()) == "No backup provider succeeded either."


def test_pinned_job_failure_notice_reports_an_exhausted_matching_route(monkeypatch):
    monkeypatch.setattr(scheduler, "load_config", lambda: yaml.safe_load(_SCOPED_CONFIG))
    assert scheduler._fallback_chain_phrase(
        _job(provider="openai-codex", model="gpt-6.2-sol")
    ) == "No backup provider succeeded either."
