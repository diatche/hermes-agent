"""Provider/model fallback policy through config, startup and turn admission (#110822).

Run with scripts/run_tests.sh; provider credentials/network are isolated by the runner.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from hermes_cli.auth import AuthError
from hermes_cli.fallback_config import get_fallback_chain

GLOBAL = [{"provider": "openrouter", "model": "vendor/global"}]
CHAIN = [{"provider": "openai", "model": "gpt-backup"},
         {"provider": "gemini", "model": "gemini-backup"}]


def config(chain=CHAIN):
    return {"model": {"provider": "openai-codex", "default": "primary"},
            "fallback_providers": GLOBAL,
            "fallback_model": {"provider": "legacy", "model": "last"},
            "fallback_routes": [
                {"when": {"provider": " OpenAI-Codex ", "model": " PRIMARY "},
                 "fallback_providers": chain},
                {"when": {"provider": "local", "model": "private"}, "fallback_providers": []}]}


@pytest.mark.parametrize("provider,model,expected", [
    ("openai-codex", "primary", CHAIN),
    (" OPENAI-CODEX ", " Primary ", CHAIN),
    ("local", "private", []),
    ("openai-codex", "openai/primary", CHAIN),
    ("openai", "primary", GLOBAL + [{"provider": "legacy", "model": "last"}]),
    ("openai-codex", "primary-extra", GLOBAL + [{"provider": "legacy", "model": "last"}]),
])
def test_exact_primary_policy(provider, model, expected):
    from hermes_cli.fallback_config import select_fallback_chain
    cfg = config()
    assert select_fallback_chain(cfg, provider, model) == expected
    # Global management and legacy merging stay independent of scoped policy.
    assert get_fallback_chain(cfg) == GLOBAL + [{"provider": "legacy", "model": "last"}]
    selected = select_fallback_chain(cfg, provider, model)
    if selected:
        selected[0]["model"] = "changed"
        assert select_fallback_chain(cfg, provider, model) == expected


@pytest.mark.parametrize("chain", [CHAIN, []])
def test_startup_and_cached_turns_use_same_policy(tmp_path, monkeypatch, chain):
    from hermes_cli.runtime_provider import resolve_runtime_with_fallback
    from gateway.run import GatewayRunner
    from hermes_cli.cli_chat_turn_mixin import CLIChatTurnMixin
    from tui_gateway.server import _sync_agent_fallback_with_config
    from cron.scheduler import _CronJobConfig, _resolve_job_runtime, _job_fallback_chain
    from tools.delegate_tool_config import _resolve_child_fallback_chain

    cfg = config(chain)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    calls = []

    def resolve(**kwargs):
        route = (kwargs.get("requested"), kwargs.get("target_model"))
        calls.append(route)
        if route[0] in ("openai-codex", "openai"):
            raise AuthError("fixture unavailable", provider=route[0])
        return {"provider": route[0], "api_key": "fixture", "base_url": "https://example.invalid/v1"}

    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve):
        if chain:
            runtime, entry = resolve_runtime_with_fallback(cfg, requested="openai-codex", target_model="primary")
            assert (runtime["provider"], entry["model"]) == ("gemini", "gemini-backup")
            assert calls == [("openai-codex", "primary"), ("openai", "gpt-backup"), ("gemini", "gemini-backup")]
        else:
            with pytest.raises(AuthError):
                resolve_runtime_with_fallback(cfg, requested="openai-codex", target_model="primary")
            assert calls == [("openai-codex", "primary")]
        from hermes_cli.cli_agent_setup_mixin import CLIAgentSetupMixin
        shell = SimpleNamespace(requested_provider="openai-codex", model="primary", _fallback_model=GLOBAL)
        resolved = CLIAgentSetupMixin._resolve_fallback_runtime(shell, AuthError("fixture unavailable"))
        if chain:
            assert resolved["provider"] == "gemini"
            assert shell._fallback_primary_route == ("openai-codex", "primary")
        else:
            assert resolved is None
            assert shell.model == "primary"
        calls.clear()
        jc = _CronJobConfig(cfg, "primary", cfg["model"], "openai-codex")
        if chain:
            runtime, model = _resolve_job_runtime({}, "scoped-job", jc)
            assert (runtime["provider"], model) == ("gemini", "gemini-backup")
        else:
            with pytest.raises(RuntimeError):
                _resolve_job_runtime({}, "scoped-job", jc)
            assert calls == [("openai-codex", "primary")]
    assert (_job_fallback_chain({}, cfg) or []) == chain
    assert (_job_fallback_chain({"model": "primary"}, cfg) or []) == chain

    # A cooled-down agent's current destination must NOT select its own (global) policy.
    agent = SimpleNamespace(provider="gemini", requested_provider="gemini", model="gemini-backup",
                            _primary_runtime={"provider": "openai-codex", "model": "primary"},
                            _fallback_chain=GLOBAL, _fallback_activated=False, _fallback_index=0)
    CLIChatTurnMixin._sync_fallback_chain_with_config(SimpleNamespace(), agent)
    assert agent._fallback_chain == chain
    agent._fallback_chain = GLOBAL
    from tui_gateway import server
    monkeypatch.setattr(server, "_active_config_path", lambda: tmp_path / "config.yaml")
    _sync_agent_fallback_with_config("policy", {"agent": agent})
    assert agent._fallback_chain == chain
    runner = SimpleNamespace(_fallback_model=None)
    with patch("gateway.run._gateway_config_home", return_value=tmp_path):
        selected = GatewayRunner._refresh_fallback_model(runner, provider="openai-codex", model="primary")
    assert (selected or []) == chain
    agent._fallback_chain = chain
    assert (_resolve_child_fallback_chain(agent, {}, pinned=False) or []) == chain
    assert _resolve_child_fallback_chain(agent, {}, pinned=True) is None
    from tests.tools.test_delegate_fallback_matrix import _parent, _spawn_kwargs
    assert (_spawn_kwargs(_parent(chain), {})["fallback_model"] or []) == chain

    # Run an unpinned scheduled job through preflight, startup and actual agent construction.
    from tests.cron import test_cron_pinned_job_fallback as cron_fixture
    job_chain = [{"provider": "openrouter", "model": "vendor/scoped-job"}] if chain else []
    with patch.object(cron_fixture, "_CONFIG", yaml.safe_dump(config(job_chain))):
        success, _, _, kwargs = cron_fixture._run(
            tmp_path, cron_fixture._job(), primary_error=AuthError("fixture unavailable"))
    if chain:
        assert success
        assert kwargs["model"] == "vendor/scoped-job"
        assert kwargs["fallback_model"] == job_chain
    else:
        assert not success
        assert kwargs == {}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))

    # Desktop startup uses the same primary policy, not its process-wide global chain.
    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve), \
         patch.object(server, "_load_cfg", return_value=cfg):
        if chain:
            resolution = server._resolve_runtime_with_fallback(
                {"requested": "openai-codex", "target_model": "primary"})
            assert (resolution.runtime["provider"], resolution.selected_model) == ("gemini", "gemini-backup")
        else:
            with pytest.raises(AuthError):
                server._resolve_runtime_with_fallback({"requested": "openai-codex", "target_model": "primary"})

    if chain:
        cfg["fallback_routes"].append({"when": {"provider": "gemini", "model": "gemini-backup"},
                                       "fallback_providers": []})
        captured = {}

        def build(**kwargs):
            captured.update(kwargs)
            return SimpleNamespace(provider=kwargs["provider"], model=kwargs["model"],
                                   _fallback_chain=kwargs["fallback_model"], _fallback_activated=False)

        with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve), \
             patch.object(server, "_load_cfg", return_value=cfg), \
             patch.object(server, "_resolve_startup_runtime", return_value=("primary", "openai-codex")), \
             patch.object(server, "_get_db", return_value=None), \
             patch.object(server, "_load_enabled_toolsets", return_value=[]), \
             patch("run_agent.AIAgent", side_effect=build):
            built = server._make_agent("policy", "policy")
        assert captured["fallback_model"] == chain
        assert built.model == "gemini-backup"
        _sync_agent_fallback_with_config("policy", {"agent": built})
        assert built._fallback_chain == chain

    # API-backed gateway turns select by the effective request route, not the saved default.
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.config import PlatformConfig
    api_kwargs = {}

    def api_agent(**kwargs):
        api_kwargs.update(kwargs)
        return SimpleNamespace()

    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", return_value={"provider": "local", "api_key": "fixture"}), \
         patch("gateway.run._resolve_gateway_model", return_value="private"), \
         patch("gateway.run._load_gateway_config", return_value=cfg), \
         patch.object(adapter, "_ensure_session_db", return_value=None), \
         patch("run_agent.AIAgent", side_effect=api_agent):
        adapter._create_agent(session_id="policy-api", requested_provider="local")
    assert (api_kwargs["fallback_model"] or []) == []

    # Gateway session overrides must fail in place when their matching policy is empty,
    # rather than leaking a private request to the configured global primary.
    from gateway.run_turn import GatewayTurnMixin
    cfg["fallback_routes"].append({"when": {"provider": "gemini", "model": "gemini-backup"},
                                   "fallback_providers": []})
    override = {"provider": "openai-codex", "model": "primary"}
    state = SimpleNamespace(conversation=SimpleNamespace(model_override=override))
    runner = SimpleNamespace(
        _resolve_session_key_or_none=lambda *args: "session",
        _rehydrate_session_model_override=lambda *args: None,
        _peek_session_state=lambda *args: state, _session_state=lambda *args: state)
    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve):
        if chain:
            model, runtime = GatewayTurnMixin._resolve_session_agent_runtime(runner, user_config=cfg)
            assert (model, runtime["provider"]) == ("gemini-backup", "gemini")
            turn_route = GatewayTurnMixin._resolve_turn_agent_config(
                SimpleNamespace(_fast_mode=False), "hello", model, runtime)
            assert turn_route["fallback_primary"] == ("openai-codex", "primary")
        else:
            with pytest.raises(RuntimeError) as exc:
                GatewayTurnMixin._resolve_session_agent_runtime(runner, user_config=cfg)
            assert isinstance(exc.value.__cause__, AuthError)
