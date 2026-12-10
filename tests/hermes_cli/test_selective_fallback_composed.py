"""Selective fallback at real caller boundaries, with isolated provider I/O."""
import ssl
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import openai
import pytest
import yaml

from hermes_cli.auth_constants import AuthError

BACKUP = {"provider": "openrouter", "model": "backup/model"}
MAIN = {"provider": "openai-api", "model": "live-model"}


def configure(home, **config):
    (home / "config.yaml").write_text(yaml.safe_dump(config))


def completion():
    return {"choices": [{"index": 0, "finish_reason": "stop", "message": {
        "role": "assistant", "content": "Backup answered."}}]}


def sdk_client(handler):
    return openai.OpenAI(api_key="fixture", base_url="https://api.openai.com/v1", max_retries=0,
                         http_client=httpx.Client(transport=httpx.MockTransport(handler)))


@pytest.mark.parametrize("errors, policy, allowed", [
    ([429, 401], ["rate_limit"], False),
    ([ssl.SSLCertVerificationError("bad certificate")], ["timeout"], False),
    ([httpx.ConnectError("DNS failure")], ["timeout"], True),
    ([503], ["overloaded"], True),
    ([503], ["rate_limit"], False),
])
def test_live_auxiliary_failure(monkeypatch, tmp_path, errors, policy, allowed):
    from agent import auxiliary_client as aux

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    configure(tmp_path, model={"provider": "openai-api", "default": "saved-model"},
              fallback_on=policy, auxiliary={"transient_retries": 0, "title_generation": {"fallback_chain": [BACKUP]}})
    monkeypatch.setattr(aux, "_TRANSIENT_RETRY_BACKOFF_BASE", 0)
    primary_requests, backup_requests = [], []

    def primary_response(request):
        primary_requests.append(request)
        error = errors[min(len(primary_requests) - 1, len(errors) - 1)]
        if isinstance(error, Exception):
            raise error
        return httpx.Response(error, json={"error": {"message": "Primary fixture failure"}})

    def backup_response(request):
        backup_requests.append(request)
        return httpx.Response(200, json=completion())

    with sdk_client(primary_response) as primary, sdk_client(backup_response) as backup:
        monkeypatch.setattr(aux, "_get_cached_client", lambda *a, **kw: (primary, MAIN["model"]))
        monkeypatch.setattr(aux, "_recoverable_pool_provider", lambda *a, **kw: "openai-api")
        monkeypatch.setattr(aux, "_recover_provider_pool", lambda *a, **kw: False)
        resolve = Mock(return_value=(backup, BACKUP["model"]))
        monkeypatch.setattr(aux, "_resolve_fallback_entry", resolve)

        def run():
            return aux.call_llm("title_generation", main_runtime=MAIN,
                                messages=[{"role": "user", "content": "Title the meeting agenda."}])

        if allowed:
            assert run().choices[0].message.content == "Backup answered."
            resolve.assert_called_once()
        else:
            expected = (openai.AuthenticationError if len(errors) > 1 else
                        openai.InternalServerError if errors == [503] else openai.APIConnectionError)
            with pytest.raises(expected):
                run()
            resolve.assert_not_called()
        assert len(primary_requests) == len(errors)
        assert len(backup_requests) == int(allowed)


@pytest.mark.parametrize("override_kind", ["session", "channel"])
@pytest.mark.parametrize("allowed", [False, True])
def test_gateway_override_stays_primary_until_admitted(monkeypatch, tmp_path, allowed, override_kind):
    from hermes_cli import runtime_provider
    from tests.hermes_cli.test_fallback_composition_review import runner_with_override

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cfg = {"model": {"provider": "openai-api", "default": "saved-model"},
           "fallback_on": ["overloaded"], "fallback_providers": [BACKUP]}
    configure(tmp_path, **cfg)
    override = {"provider": "openai-codex", "model": "gpt-5.4"}
    runner = runner_with_override(override if override_kind == "session" else None)
    source = None
    if override_kind == "channel":
        source = SimpleNamespace(platform="telegram", chat_id="123")
        runner.config = SimpleNamespace(platforms={"telegram": SimpleNamespace(
            channel_overrides={"123": SimpleNamespace(**override)},
        )})
    attempts = []

    def resolve(**kwargs):
        provider = kwargs["requested"]
        attempts.append(provider)
        if provider == "openai-codex":
            if allowed:
                response = httpx.Response(503, request=httpx.Request("POST", "https://example.invalid"))
                raise openai.InternalServerError("Overloaded", response=response, body=None)
            raise AuthError("Revoked fixture credential", code="invalid_grant", provider=provider)
        return {"provider": provider, "api_key": "fixture"}

    monkeypatch.setattr(runtime_provider, "resolve_runtime_provider", resolve)
    if allowed:
        model, runtime = runner._resolve_session_agent_runtime(user_config=cfg, source=source)
        assert (model, runtime["provider"]) == (BACKUP["model"], BACKUP["provider"])
        assert runtime["_fallback_primary_route"] == ("openai-codex", "gpt-5.4")
        assert attempts == ["openai-codex", "openrouter"]
    else:
        with pytest.raises(RuntimeError, match="Revoked fixture credential"):
            runner._resolve_session_agent_runtime(user_config=cfg, source=source)
        assert attempts == ["openai-codex"]
        assert runner._pre_agent_fallback_notice is None


def test_resolution_backup_does_not_survive_reload(monkeypatch, tmp_path):
    from agent import auxiliary_client as aux

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    config = {"model": {"provider": "openai-api", "default": MAIN["model"]},
              "fallback_providers": [BACKUP]}
    configure(tmp_path, **config)
    main_route = Mock(return_value=None)
    monkeypatch.setattr(aux, "_try_main_provider_route", main_route)
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=completion())

    with sdk_client(respond) as backup:
        resolve = Mock(return_value=(backup, BACKUP["model"]))
        monkeypatch.setattr(aux, "_resolve_fallback_entry", resolve)
        args = {"task": "title_generation", "main_runtime": MAIN,
                "messages": [{"role": "user", "content": "Title the meeting agenda."}]}
        assert aux.call_llm(**args).choices[0].message.content == "Backup answered."
        configure(tmp_path, **config, fallback_on=[])
        with pytest.raises(aux.AuxiliaryClientUnavailable):
            aux.call_llm(**args)
        assert main_route.call_count >= 2
        resolve.assert_called_once()
        assert len(requests) == 1


def test_exhausted_denial_does_not_arm_cooldown():
    from agent.chat_completion_helpers import try_activate_fallback
    from agent.error_classifier import FailoverReason
    from hermes_cli.fallback_config import select_fallback_chain

    chain = select_fallback_chain({"fallback_on": ["timeout"], "fallback_providers": [BACKUP]})
    agent = SimpleNamespace(_fallback_chain=chain, _fallback_index=1, _rate_limited_until=0,
                            _rate_limit_backoff_count=3)
    original = vars(agent).copy()
    assert not try_activate_fallback(agent, FailoverReason.auth)
    assert vars(agent) == original


@pytest.mark.parametrize("independent", [False, True])
def test_auxiliary_task_follows_live_route_not_saved_model(monkeypatch, tmp_path, independent):
    from agent import auxiliary_client as aux

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    settings = {"fallback_chain": [BACKUP]}
    if independent:
        settings["model"] = "separate-title-model"
    configure(tmp_path, model={"provider": "openai-api", "default": "saved-model"},
              fallback_on=["rate_limit"], auxiliary={"title_generation": settings})
    model = settings.get("model", MAIN["model"])
    with sdk_client(lambda _: httpx.Response(401, json={"error": {"message": "Revoked"}})) as primary, \
         sdk_client(lambda _: httpx.Response(200, json=completion())) as backup:
        monkeypatch.setattr(aux, "_get_cached_client", lambda *a, **kw: (primary, model))
        monkeypatch.setattr(aux, "_recoverable_pool_provider", lambda *a, **kw: None)
        resolve = Mock(return_value=(backup, BACKUP["model"]))
        monkeypatch.setattr(aux, "_resolve_fallback_entry", resolve)
        call = lambda: aux.call_llm("title_generation", main_runtime=MAIN,
                                    messages=[{"role": "user", "content": "Title this agenda."}])
        if independent:
            assert call().choices[0].message.content == "Backup answered."
            resolve.assert_called_once()
        else:
            with pytest.raises(openai.AuthenticationError):
                call()
            resolve.assert_not_called()
