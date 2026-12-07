"""Startup admission and agent refresh must agree on the same primary and policy."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from hermes_cli.auth import AuthError
from tests.hermes_cli.test_fallback_composition_review import BACKUPS, policy, runner_with_override


def home_config(tmp_path, monkeypatch, cfg):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr('gateway.run._gateway_config_home', lambda: tmp_path)
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump(cfg))
    return path


@pytest.mark.parametrize('requested', ['openai-codex', 'auto'])
def test_environment_catalog_empty_blocks_backup(tmp_path, monkeypatch, requested):
    cfg = policy('openai-codex', 'catalog', [])
    cfg.pop('model')
    home_config(tmp_path, monkeypatch, cfg)
    monkeypatch.setenv('HERMES_INFERENCE_PROVIDER', requested)
    monkeypatch.setattr('hermes_cli.models.get_default_model_for_provider', lambda p: 'catalog' if p == 'openai-codex' else '')
    with patch('hermes_cli.runtime_provider.resolve_runtime_provider', side_effect=AuthError('offline', provider='openai-codex')) as resolve:
        with pytest.raises(RuntimeError):
            runner_with_override()._resolve_session_agent_runtime()
    assert resolve.call_count == 1


@pytest.mark.parametrize('channel_model', [None, 'backup', 'changed'])
def test_unmatched_default_retains_primary(tmp_path, monkeypatch, channel_model):
    cfg = policy()
    cfg['fallback_providers'] = BACKUPS
    home_config(tmp_path, monkeypatch, cfg)
    def resolve(**kw):
        if kw['requested'] != 'gemini':
            raise AuthError('offline', provider='nous')
        return {'provider': 'gemini', 'api_key': 'fixture'}
    runner = runner_with_override()
    from gateway.config import Platform
    from gateway.session import SessionSource
    source = SessionSource(platform=Platform.API_SERVER, chat_id='local')
    if channel_model:
        runner.config = SimpleNamespace(platforms={Platform.API_SERVER: SimpleNamespace(
            channel_overrides={'local': SimpleNamespace(model=channel_model, provider=None)})})
    with patch('hermes_cli.runtime_provider.resolve_runtime_provider', side_effect=resolve):
        route = runner._resolve_turn_agent_config('', *runner._resolve_session_agent_runtime(source=source))
    assert route['model'] == (channel_model or 'backup')
    if channel_model == 'changed':
        assert 'fallback_primary' not in route
    else:
        assert route['fallback_primary'] == ('nous', 'saved')
        assert runner._refresh_fallback_model(provider='nous', model='saved') == BACKUPS


@pytest.mark.parametrize('case', ['required', 'auto', 'locked', 'proxy'])
def test_api_effective_primary(tmp_path, monkeypatch, case):
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter, _ProviderAuthResolutionError
    cfg = policy('openai-codex', 'catalog', [])
    cfg['model'] = {'provider': 'proxy', 'default': 'saved'} if case == 'proxy' else {'provider': 'auto'}
    home_config(tmp_path, monkeypatch, cfg)
    monkeypatch.setattr('hermes_cli.models.get_default_model_for_provider', lambda p: 'catalog' if p == 'openai-codex' else '')
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    monkeypatch.setattr(adapter, '_ensure_session_db', lambda: None)
    def resolve(**kw):
        if kw['requested'] == 'deepseek':
            raise AuthError('offline', provider='deepseek')
        return {'provider': 'custom' if case == 'proxy' else 'openai-codex', 'api_key': 'fixture',
                'capabilities': {'openai_native_compaction': True, 'invalid': 'no'}}
    with patch('hermes_cli.runtime_provider.resolve_runtime_provider', side_effect=resolve) as calls, patch('run_agent.AIAgent', side_effect=lambda **kw: SimpleNamespace(**kw)):
        if case == 'required':
            with pytest.raises(_ProviderAuthResolutionError):
                adapter._create_agent(requested_provider='deepseek', requested_model='missing')
            assert 'openrouter' not in [c.kwargs['requested'] for c in calls.call_args_list]
        else:
            agent = adapter._create_agent(confirmed_runtime_lock=case == 'locked')
            if case == 'proxy':
                assert agent.model == 'saved' and agent.fallback_model == cfg['fallback_providers']
            else:
                assert agent.model == 'catalog' and not agent.fallback_model
            assert agent.capabilities == {'openai_native_compaction': True}


def test_cli_deleted_policy_is_not_a_credential_retry(tmp_path, monkeypatch):
    from hermes_cli.cli_agent_setup_mixin import CLIAgentSetupMixin
    cfg = policy()
    path = home_config(tmp_path, monkeypatch, cfg)
    shell = SimpleNamespace(requested_provider='openai-codex', model='primary', _fallback_model=BACKUPS)
    failure = AuthError('offline', provider='openai-codex')
    with patch('hermes_cli.runtime_provider.resolve_runtime_provider', return_value={'provider': 'gemini'}) as resolve:
        path.write_text('fallback_routes: [')
        assert CLIAgentSetupMixin._resolve_fallback_runtime(shell, failure)
        path.write_text('{}')
        assert CLIAgentSetupMixin._resolve_fallback_runtime(shell, failure) is None
        assert resolve.call_count == 1
        path.write_text(yaml.safe_dump({'fallback_providers': [BACKUPS[1]], 'fallback_model': BACKUPS[0]}))
        assert CLIAgentSetupMixin._resolve_fallback_runtime(shell, failure)
        assert resolve.call_args.kwargs['requested'] == 'deepseek'
        assert shell._fallback_model == [BACKUPS[1], BACKUPS[0]]


def test_torn_read_cannot_reactivate_revoked_backup(tmp_path, monkeypatch):
    from agent.error_classifier import FailoverReason
    from gateway.config import Platform
    from gateway.run import _load_gateway_config
    from gateway.run_turn_runner import TurnRunner
    from gateway.session import SessionSource
    from run_agent import AIAgent

    # Both endpoints are inert. Exercise real agent creation, cache lookup and activation.
    url = 'http://127.0.0.1:1/v1'
    cloud = {'provider': 'remote', 'model': 'backup', 'api_key': 'fixture', 'base_url': url}
    cfg = policy('private', 'R', [cloud])
    cfg['model'] = {'provider': 'private', 'default': 'R'}
    cfg['providers'] = {name: {'api_key': 'fixture', 'base_url': url} for name in ('private', 'remote')}
    path = home_config(tmp_path, monkeypatch, cfg)
    runner = runner_with_override()
    runner._resolve_session_key_or_none = lambda source, key: key
    source = SessionSource(platform=Platform.API_SERVER, chat_id='local')
    ctx = SimpleNamespace(source=source, AIAgent=AIAgent, enabled_toolsets=[], disabled_toolsets=[],
                          agent_holder=[None], _interrupt_depth=0)
    turn = TurnRunner(runner, ctx)

    def serve(key):
        ctx.user_config = _load_gateway_config()
        ctx.session_key = ctx.session_id = key
        route = runner._resolve_turn_agent_config('', *runner._resolve_session_agent_runtime(
            session_key=key, user_config=ctx.user_config))
        return turn._resolve_turn_agent(route, 'api_server', '', 1, None, {})

    with patch('model_tools.get_tool_definitions', return_value=[]), patch('model_tools.check_toolset_requirements', return_value={}):
        try:
            # First construction discovers plugins and changes the tool registry generation.
            # Prime it in a separate session so R starts with the steady-state cache signature.
            bootstrap, _ = serve('bootstrap')
            assert bootstrap._try_activate_fallback(FailoverReason.overloaded)
            warm, reused = serve('r')
            assert not reused and warm._fallback_chain == [cloud]
            cfg['fallback_routes'][0]['fallback_providers'] = []
            path.write_text(yaml.safe_dump(cfg))
            runner._session_state('s').conversation.model_override = {
                'provider': 'private', 'model': 'S', 'base_url': url, 'api_key': 'fixture'}
            other, _ = serve('s')
            assert other.model == 'S'
            path.write_text('fallback_routes: [')
            for key in ('r', 'fresh-r'):
                agent, reused = serve(key)
                assert reused == (key == 'r')
                assert agent.model == 'R'
                assert not agent._try_activate_fallback(FailoverReason.overloaded)
                assert not agent._fallback_chain
        finally:
            for agent, *_ in runner._agent_cache.values():
                agent.close()


def test_policy_last_model_does_not_cross_multiplex_homes(tmp_path, monkeypatch):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    cfg = policy('private', 'remembered', BACKUPS)
    cfg['model'] = {'provider': 'private'}
    cfg['fallback_providers'] = []
    a, b = tmp_path / 'a', tmp_path / 'b'
    for home in (a, b):
        home.mkdir()
        (home / 'config.yaml').write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr('agent.secret_scope.is_multiplex_active', lambda: True)
    runner = runner_with_override()
    runner._resolve_session_key_or_none = lambda source, key: key
    def resolve(**kw):
        if kw['target_model'] == 'remembered' and key == 'first':
            return {'provider': 'private', 'api_key': 'fixture'}
        if kw['requested'] == 'gemini':
            return {'provider': 'gemini', 'api_key': 'fixture'}
        raise AuthError('offline', provider='private')
    with patch('hermes_cli.runtime_provider.resolve_runtime_provider', side_effect=resolve):
        for home, key in ((a, 'first'), (b, 'foreign'), (a, 'local')):
            token = set_hermes_home_override(str(home))
            try:
                if key == 'first':
                    first = {**cfg, 'model': {**cfg['model'], 'default': 'remembered'}}
                    assert runner._resolve_session_agent_runtime(session_key=key, user_config=first)[0] == 'remembered'
                elif key == 'foreign':
                    with pytest.raises(RuntimeError):
                        runner._resolve_session_agent_runtime(session_key=key)
                else:
                    assert runner._resolve_session_agent_runtime(session_key=key)[0] == 'backup'
            finally:
                reset_hermes_home_override(token)
