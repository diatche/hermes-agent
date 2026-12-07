"""Composition regressions for scoped startup policy; run via scripts/run_tests.sh.

Credentials and agent execution are isolated; no provider requests are dispatched.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from hermes_cli.auth import AuthError

BACKUPS = [{"provider": "gemini", "model": "backup"}, {"provider": "deepseek", "model": "last"}]


def policy(provider="openai-codex", model="primary", chain=BACKUPS):
    return {"model": {"provider": "nous", "default": "saved"},
            "fallback_providers": [{"provider": "openrouter", "model": "global"}],
            "fallback_routes": [{"when": {"provider": provider, "model": model}, "fallback_providers": chain},
                                {"when": {"provider": "gemini", "model": "backup"}, "fallback_providers": []}]}


@pytest.mark.parametrize("saved_fails,primary_fails,locked", [(True, False, False), (False, True, False), (True, True, True)])
def test_api_request_precedence_and_original_policy(monkeypatch, saved_fails, primary_fails, locked):
    from gateway.platforms.api_server import APIServerAdapter, _ProviderAuthResolutionError
    from gateway.config import PlatformConfig
    from hermes_cli.fallback_config import agent_primary_route
    cfg = policy()
    calls = []

    def resolve(**kwargs):
        provider = kwargs.get("requested") or "nous"
        calls.append(provider)
        if (provider == "nous" and saved_fails) or (provider == "openai-codex" and primary_fails):
            raise AuthError("unavailable", provider=provider)
        return {"provider": provider, "requested_provider": provider, "api_key": "fixture"}

    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    monkeypatch.setattr(adapter, "_ensure_session_db", lambda: None)
    with patch("gateway.run._load_gateway_config", return_value=cfg), \
         patch("gateway.run._resolve_gateway_model", return_value="saved"), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve), \
         patch("gateway.run._resolve_runtime_agent_kwargs", side_effect=lambda: resolve()), \
         patch("run_agent.AIAgent", side_effect=lambda **kw: SimpleNamespace(**kw)):
        if locked:
            with pytest.raises(_ProviderAuthResolutionError):
                adapter._create_agent(requested_provider="openai-codex", requested_model="primary", confirmed_runtime_lock=True)
            assert calls == ["openai-codex"]
        else:
            agent = adapter._create_agent(requested_provider="openai-codex", requested_model="primary")
            assert calls == (["openai-codex", "gemini"] if primary_fails else ["openai-codex"])
            assert agent.provider == ("gemini" if primary_fails else "openai-codex")
            assert agent.fallback_model == BACKUPS
            assert agent_primary_route(agent) == ("openai-codex", "primary")


def test_api_custom_switch_replaces_requested_identity(monkeypatch):
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.config import PlatformConfig
    cfg = policy("lan", "private", [])
    cfg["providers"] = {"lan": {"base_url": "http://lan.invalid/v1"}}
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    monkeypatch.setattr(adapter, "_ensure_session_db", lambda: None)
    with patch("gateway.run._load_gateway_config", return_value=cfg), \
         patch("gateway.run._resolve_gateway_model", return_value="saved"), \
         patch("gateway.run._resolve_runtime_agent_kwargs", return_value={"provider": "nous", "requested_provider": "nous"}), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", return_value={"provider": "custom", "api_key": "fixture"}), \
         patch("run_agent.AIAgent", side_effect=lambda **kw: SimpleNamespace(**kw)):
        agent = adapter._create_agent(requested_provider="lan", requested_model="private")
    assert not agent.fallback_model
    assert agent.requested_provider in ("lan", "custom:lan")


def runner_with_override(override=None):
    from tests.gateway.test_session_model_override_routing import _make_runner
    runner = _make_runner()
    runner._rehydrate_session_model_override = lambda key: None
    runner._resolve_session_key_or_none = lambda *a: "session"
    runner._session_state("session").conversation.model_override = override
    return runner


@pytest.mark.parametrize("matched", [False, True])
@pytest.mark.parametrize("fails", [False, True])
def test_messaging_override_recovery_and_fields(monkeypatch, matched, fails):
    cfg = policy("openai-codex" if matched else "unrelated", "primary", [])
    override = {"provider": "openai-codex", "model": "primary", "api_mode": "codex_responses",
                "max_tokens": 123, "request_overrides": {"temperature": 0.2}}
    runner = runner_with_override(override)

    def resolve(**kwargs):
        if fails:
            raise AuthError("unavailable", provider="openai-codex")
        return {"provider": "openai-codex", "api_key": "fixture"}

    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve), \
         patch("gateway.run._resolve_runtime_agent_kwargs_for_provider", side_effect=lambda *a, **kw: resolve()), \
         patch("gateway.run._resolve_runtime_agent_kwargs", return_value={"provider": "nous", "api_key": "fixture"}):
        if matched and fails:
            with pytest.raises(Exception) as err:
                runner._resolve_session_agent_runtime(user_config=cfg)
            assert isinstance(err.value, AuthError) or isinstance(err.value.__cause__, AuthError)
        else:
            model, runtime = runner._resolve_session_agent_runtime(user_config=cfg)
            if fails:
                assert (model, runtime["provider"]) == ("saved", "nous")
                assert runner._pre_agent_fallback_notice
            else:
                assert (model, runtime["provider"]) == ("primary", "openai-codex")
                for field in ("api_mode", "max_tokens", "request_overrides"):
                    assert runtime[field] == override[field]


def test_catalog_model_is_resolved_before_policy():
    cfg = policy("openai-codex", "catalog", [])
    cfg["model"] = {"provider": "openai-codex"}
    runner = runner_with_override()
    with patch("hermes_cli.models.get_default_model_for_provider", return_value="catalog"), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=AuthError("unavailable", provider="openai-codex")) as resolve:
        with pytest.raises(Exception):
            runner._resolve_session_agent_runtime(user_config=cfg)
    assert resolve.call_count == 1


def test_named_custom_alias_policy_and_builtin_precedence():
    from hermes_cli.fallback_config import select_fallback_chain
    cfg = policy("lan", "private", [])
    cfg["providers"] = {"lan": {"base_url": "http://lan.invalid/v1"},
                        "openai-codex": {"base_url": "http://other.invalid/v1"}}
    assert select_fallback_chain(cfg, "custom:lan", "private") == []
    cfg["fallback_routes"][0]["when"]["provider"] = "custom:openai-codex"
    assert select_fallback_chain(cfg, "openai-codex", "private") == cfg["fallback_providers"]


def test_cli_credential_retry_retains_original_policy(tmp_path, monkeypatch):
    from hermes_cli.cli_agent_setup_mixin import CLIAgentSetupMixin
    cfg = policy()
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    shell = SimpleNamespace(requested_provider="gemini", model="backup", _fallback_model=BACKUPS,
                            _fallback_primary_route=("openai-codex", "primary"))
    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", return_value={"provider": "gemini"}) as resolve:
        runtime = CLIAgentSetupMixin._resolve_fallback_runtime(shell, AuthError("unavailable", provider="gemini"))
    assert runtime is not None
    assert resolve.call_args.kwargs["requested"] == "gemini"
    assert shell._fallback_primary_route == ("openai-codex", "primary")


def test_cron_auto_auth_failure_uses_concrete_policy():
    from cron.scheduler import _CronJobConfig, _resolve_job_runtime
    cfg = policy("openai-codex", "primary", [])
    cfg["model"] = {"default": "primary"}
    jc = _CronJobConfig(cfg, "primary", cfg["model"], None)
    with patch("hermes_cli.runtime_provider.resolve_requested_provider", return_value="auto"), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=AuthError("unavailable", provider="openai-codex")) as resolve:
        with pytest.raises(RuntimeError):
            _resolve_job_runtime({}, "auto", jc)
    assert resolve.call_count == 1


def test_torn_config_preserves_policy_at_messaging_admission(tmp_path, monkeypatch):
    import gateway.run as gateway_run
    cfg = policy("openai-codex", "primary", [])
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr(gateway_run, "_gateway_config_home", lambda: tmp_path)
    runner = runner_with_override({"provider": "openai-codex", "model": "primary"})
    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", return_value={"provider": "openai-codex", "api_key": "fixture"}), \
         patch("gateway.run._resolve_runtime_agent_kwargs_for_provider", return_value={"provider": "openai-codex", "api_key": "fixture"}):
        runner._resolve_session_agent_runtime(user_config=gateway_run._load_gateway_config())
    path.write_text("fallback_routes: [")
    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=AuthError("unavailable", provider="openai-codex")), \
         patch("gateway.run._resolve_runtime_agent_kwargs_for_provider", side_effect=AuthError("unavailable", provider="openai-codex")), \
         patch("gateway.run._resolve_runtime_agent_kwargs", return_value={"provider": "nous", "api_key": "fixture"}):
        with pytest.raises((AuthError, RuntimeError)) as err:
            runner._resolve_session_agent_runtime(user_config={})
        assert isinstance(err.value, AuthError) or isinstance(err.value.__cause__, AuthError)


def test_cli_reasoning_rebuild_and_intentional_switch(tmp_path, monkeypatch):
    import cli as cli_mod
    from hermes_cli.fallback_config import agent_primary_route
    cfg = policy()
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    shell = cli_mod.HermesCLI(compact=True)
    shell._session_db = object()
    shell._resumed = False
    shell._install_tool_callbacks = lambda: None
    shell._ensure_tirith_security = lambda: None
    shell._ensure_runtime_credentials = lambda: True
    shell.requested_provider = shell.provider = "gemini"
    shell.model = "backup"
    shell._fallback_primary_route = ("openai-codex", "primary")
    runtime = {"provider": "gemini", "requested_provider": "gemini", "api_key": "fixture"}
    with patch("cli._prepare_deferred_agent_startup"), \
         patch("hermes_cli.mcp_startup.ensure_mcp_discovery_before_agent_build"), \
         patch("run_agent.AIAgent", side_effect=lambda **kw: SimpleNamespace(**kw)):
        assert shell._init_agent(runtime_override=runtime)
        assert shell.agent.fallback_model == BACKUPS
        shell._handle_reasoning_command("/reasoning high")
        assert shell.agent is None
        assert shell._init_agent(runtime_override=runtime)
        assert shell.agent.fallback_model == BACKUPS
        assert agent_primary_route(shell.agent) == ("openai-codex", "primary")
        # A deliberate switch, unlike /reasoning, replaces the policy. A failed switch does not.
        result = SimpleNamespace(new_model="next", target_provider="deepseek", api_key="fixture",
                                 base_url="https://next.invalid", api_mode="chat_completions")
        shell.agent.switch_model = lambda **kw: (_ for _ in ()).throw(RuntimeError("fixture"))
        assert not shell._stage_and_swap_model(result, "backup")
        assert shell._fallback_primary_route == ("openai-codex", "primary")
        shell.agent.switch_model = lambda **kw: None
        assert shell._stage_and_swap_model(result, "backup")
        assert shell._fallback_primary_route is None


def test_alias_cache_and_admission_are_profile_local(tmp_path, monkeypatch):
    import gateway.run as gateway_run
    from hermes_constants import hermes_home_key
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    cfg = policy("lan", "private", BACKUPS)
    cfg["providers"] = {"lan": {"base_url": "http://lan.invalid/v1"}}
    (a / "config.yaml").write_text(yaml.safe_dump(cfg))
    (b / "config.yaml").write_text("{}")
    home = [a]
    monkeypatch.setattr(gateway_run, "_gateway_config_home", lambda: home[0])
    runner = runner_with_override({"provider": "custom:lan", "model": "private"})
    assert runner._refresh_fallback_model(provider="lan", model="private") == BACKUPS
    (a / "config.yaml").write_text("fallback_routes: [")
    assert runner._refresh_fallback_model(provider="custom:lan", model="private") == BACKUPS
    # Same normalized identity indexes one cached route, rather than one slot per alias.
    assert len(runner._fallback_model_by_home) == 1
    assert hermes_home_key(a) in runner._fallback_admission_by_home
    from gateway.run_config_loaders import fallback_admission_config
    assert fallback_admission_config(runner, {})["fallback_routes"] == cfg["fallback_routes"]
    home[0] = b
    assert fallback_admission_config(runner, {}) == {}
    home[0] = a
    (a / "config.yaml").write_text("{}")
    assert fallback_admission_config(runner, {}) == {}
    (a / "config.yaml").write_text("fallback_routes: [")
    assert fallback_admission_config(runner, {}) == {}


def test_messaging_fallback_does_not_inherit_primary_request_fields():
    cfg = policy()
    runner = runner_with_override({"provider": "openai-codex", "model": "primary",
                                  "api_mode": "codex_responses", "max_tokens": 123,
                                  "request_overrides": {"temperature": 0.2}})

    def resolve(**kwargs):
        if kwargs["requested"] == "openai-codex":
            raise AuthError("unavailable", provider="openai-codex")
        return {"provider": "gemini", "api_key": "fixture", "api_mode": "chat_completions"}

    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve):
        model, runtime = runner._resolve_session_agent_runtime(user_config=cfg)
    assert (model, runtime["provider"]) == ("backup", "gemini")
    assert runtime["api_mode"] == "chat_completions"
    assert runtime.get("max_tokens") != 123
    assert runtime.get("request_overrides") != {"temperature": 0.2}


@pytest.mark.parametrize("kind", ["saved", "alias", "session_override", "session_model", "lock"])
def test_api_scoped_precedence_matrix(monkeypatch, kind):
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.config import PlatformConfig
    cfg = policy()
    cfg["model"] = {"provider": "openai-codex", "default": "primary"}
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    monkeypatch.setattr(adapter, "_ensure_session_db", lambda: None)
    selected = {"requested_provider": "nous", "requested_model": "ignored"}
    if kind == "saved":
        selected = {}
    elif kind == "alias":
        selected = {"route": {"provider": "openai-codex", "model": "primary"}, "requested_model": "alias"}
    elif kind == "session_override":
        monkeypatch.setattr(adapter, "_session_model_override_for", lambda key: {"provider": "openai-codex", "model": "primary"})
    elif kind == "session_model":
        selected["session_model"] = "primary"
    elif kind == "lock":
        monkeypatch.setattr(adapter, "_session_model_override_for", lambda key: {"provider": "nous", "model": "ignored"})
        selected = {"requested_provider": "openai-codex", "requested_model": "primary", "confirmed_runtime_lock": True}

    def resolve(**kwargs):
        if kwargs["requested"] == "openai-codex" and kind != "lock":
            raise AuthError("unavailable", provider="openai-codex")
        return {"provider": kwargs["requested"], "api_key": "fixture"}

    with patch("gateway.run._load_gateway_config", return_value=cfg), \
         patch("gateway.run._resolve_gateway_model", return_value="primary"), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve) as resolver, \
         patch("run_agent.AIAgent", side_effect=lambda **kw: SimpleNamespace(**kw)):
        agent = adapter._create_agent(**selected)
    assert [c.kwargs["requested"] for c in resolver.call_args_list] == (["openai-codex"] if kind == "lock" else ["openai-codex", "gemini"])
    assert (agent.model, agent.provider) == (("primary", "openai-codex") if kind == "lock" else ("backup", "gemini"))
    assert (agent.fallback_model or []) == ([] if kind == "lock" else BACKUPS)


def test_messaging_last_good_model_and_quota_cause():
    from hermes_cli.auth import is_rate_limited_auth_error, CODEX_RATE_LIMITED_CODE
    cfg = policy("openai-codex", "recovered", [])
    cfg["model"] = {"provider": "openai-codex"}
    runner = runner_with_override()
    runner._session_state("session").conversation.last_resolved_model = "recovered"
    failure = AuthError("usage limit reached", provider="openai-codex", code=CODEX_RATE_LIMITED_CODE)
    with patch("hermes_cli.models.get_default_model_for_provider", return_value=""), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=failure) as resolve:
        with pytest.raises(RuntimeError) as err:
            runner._resolve_session_agent_runtime(user_config=cfg)
    assert resolve.call_count == 1
    assert resolve.call_args.kwargs["target_model"] == "recovered"
    assert err.value.__cause__ is failure
    assert is_rate_limited_auth_error(err.value.__cause__)


def test_api_auto_primary_uses_resolved_concrete_identity(monkeypatch):
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.config import PlatformConfig
    cfg = policy()
    cfg["model"] = {"provider": "auto", "default": "primary"}
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    monkeypatch.setattr(adapter, "_ensure_session_db", lambda: None)
    with patch("gateway.run._load_gateway_config", return_value=cfg), \
         patch("gateway.run._resolve_gateway_model", return_value="primary"), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", return_value={"provider": "openai-codex", "api_key": "fixture"}), \
         patch("run_agent.AIAgent", side_effect=lambda **kw: SimpleNamespace(**kw)):
        agent = adapter._create_agent()
    assert agent.fallback_model == BACKUPS
