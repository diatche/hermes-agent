"""Selective fallback behavior across credential resolution and turn recovery.

Run with scripts/run_tests.sh; provider I/O is isolated from saved credentials.
"""
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import yaml

from agent.error_classifier import FailoverReason
from hermes_cli.auth_constants import AuthError, CODEX_RATE_LIMITED_CODE

BACKUP = {"provider": "openai-api", "model": "backup"}
PRIMARY = {"provider": "openai-codex", "model": "primary"}


@pytest.mark.parametrize("policy, override, exc, allowed", [
    ({}, {}, AuthError("Invalid refresh token", code="invalid_grant"), True),
    ({"fallback_on": ["timeout", "rate_limit"]}, {}, AuthError("Invalid refresh token", code="invalid_grant"), False),
    ({"fallback_on": ["timeout"]}, {}, httpx.ConnectError("DNS lookup failed"), True),
    ({"fallback_on": ["rate_limit"]}, {}, AuthError("Quota exhausted", code=CODEX_RATE_LIMITED_CODE), True),
    ({"fallback_on": ["auth"]}, {"fallback_on": ["timeout"]}, AuthError("No usable credentials"), False),
    ({"fallback_on": []}, {"fallback_on": ["auth_permanent"]}, AuthError("Reauthenticate", relogin_required=True), True),
    ({"fallback_on": ["auth", "raet_limit"]}, {}, AuthError("No usable credentials"), False),
    ({"fallback_on": ["auth"]}, {"fallback_on": []}, AuthError("No usable credentials"), False),
    ({"fallback_on": ["auth"]}, {"fallback_on": "auth"}, AuthError("No usable credentials"), False),
    ({"fallback_on": ["timeout"]}, {}, httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]"), False),
    ({"fallback_on": ["timeout"]}, {}, ValueError("invalid configuration"), False),
])
def test_resolution_gate(monkeypatch, caplog, policy, override, exc, allowed):
    from hermes_cli import runtime_provider

    cfg = {"fallback_providers": [BACKUP], **policy}
    if override:
        cfg["fallback_routes"] = [{"when": PRIMARY, "fallback_providers": [BACKUP], **override}]
    attempts = []

    def resolve(**kwargs):
        attempts.append(kwargs["requested"])
        if kwargs["requested"] == PRIMARY["provider"]:
            raise exc
        return {"provider": BACKUP["provider"]}

    monkeypatch.setattr(runtime_provider, "resolve_runtime_provider", resolve)
    kwargs = {"requested": PRIMARY["provider"], "target_model": PRIMARY["model"]}
    if allowed:
        runtime, entry = runtime_provider.resolve_runtime_with_fallback(cfg, **kwargs)
        assert runtime["provider"] == BACKUP["provider"]
        assert entry["model"] == BACKUP["model"]
        assert attempts == [PRIMARY["provider"], BACKUP["provider"]]
    else:
        with pytest.raises(type(exc)) as error:
            runtime_provider.resolve_runtime_with_fallback(cfg, **kwargs)
        assert error.value is exc
        assert attempts == [PRIMARY["provider"]]
    if "raet_limit" in policy.get("fallback_on", []):
        assert "fallback_on" in caplog.text


def test_denied_turn_does_not_resolve_or_consume_backup(monkeypatch):
    from agent import auxiliary_client
    from agent.chat_completion_helpers import try_activate_fallback
    from hermes_cli.fallback_config import select_fallback_chain

    cfg = {"fallback_routes": [{"when": PRIMARY, "fallback_providers": [BACKUP],
                               "fallback_on": ["rate_limit"]}]}
    chain = select_fallback_chain(cfg, PRIMARY["provider"], PRIMARY["model"])
    agent = SimpleNamespace(_fallback_index=0, _fallback_chain=chain)

    def forbidden(*args, **kwargs):
        pytest.fail("Denied failure attempted to resolve backup credentials")

    monkeypatch.setattr(auxiliary_client, "resolve_provider_client", forbidden)
    assert not try_activate_fallback(agent, FailoverReason.auth_permanent)
    assert not try_activate_fallback(agent)  # No classification is not an implicit allow.
    assert agent._fallback_index == 0


def test_pinned_cron_uses_on_disk_policy_before_and_after_resolution(tmp_path, monkeypatch):
    from cron.scheduler import _CronJobConfig, _resolve_job_runtime
    from hermes_cli.config_effective import load_user_config_effective
    from hermes_cli import runtime_provider

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cfg = {"model": {"provider": PRIMARY["provider"], "default": PRIMARY["model"]},
           "fallback_on": ["auth"], "fallback_providers": [BACKUP],
           "fallback_routes": [{"when": PRIMARY, "fallback_providers": [BACKUP],
                                "fallback_on": ["timeout", "rate_limit"]}]}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))
    jc = _CronJobConfig(cfg=load_user_config_effective(), model=PRIMARY["model"],
                        model_cfg=cfg["model"], cron_default_provider="")
    attempts = []
    failure = AuthError("Invalid refresh token", code="invalid_grant", relogin_required=True)

    def resolve(**kwargs):
        attempts.append(kwargs["requested"])
        if kwargs["requested"] == PRIMARY["provider"]:
            raise failure
        return {"provider": BACKUP["provider"]}

    monkeypatch.setattr(runtime_provider, "resolve_runtime_provider", resolve)
    with pytest.raises(RuntimeError, match="Invalid refresh token") as exc_info:
        _resolve_job_runtime(PRIMARY, "fixture", jc)
    assert exc_info.value.__cause__ is failure
    assert attempts == [PRIMARY["provider"]]
    attempts.clear()
    failure = httpx.ConnectError("DNS lookup failed")
    runtime, model = _resolve_job_runtime(PRIMARY, "fixture", jc)
    assert (runtime["provider"], model) == (BACKUP["provider"], BACKUP["model"])
    assert attempts == [PRIMARY["provider"], BACKUP["provider"]]
    from agent.chat_completion_helpers import try_activate_fallback
    agent = SimpleNamespace(_fallback_index=0, _fallback_chain=runtime["_cron_fallback_chain"])
    assert not try_activate_fallback(agent, FailoverReason.auth)
    assert agent._fallback_index == 0


@pytest.mark.parametrize("status, body, allowed", [
    (400, {"error": "invalid_grant"}, False), (429, {}, True), (503, {}, True),
])
def test_codex_refresh_distinguishes_token_failure_from_outage(monkeypatch, status, body, allowed):
    from hermes_cli import auth_codex, runtime_provider

    monkeypatch.setattr(auth_codex, "_codex_http_client", lambda **_: httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, json=body))))

    def resolve(**kwargs):
        if kwargs["requested"] == PRIMARY["provider"]:
            auth_codex.refresh_codex_oauth_pure("fixture-access", "fixture-refresh")
        return {"provider": BACKUP["provider"]}

    mocked = Mock(side_effect=resolve)
    monkeypatch.setattr(runtime_provider, "resolve_runtime_provider", mocked)
    cfg = {"fallback_on": ["rate_limit", "overloaded"], "fallback_providers": [BACKUP]}
    resolver = runtime_provider.resolve_runtime_with_fallback
    if allowed:
        runtime, _ = resolver(cfg, requested=PRIMARY["provider"], target_model=PRIMARY["model"])
        assert runtime["provider"] == BACKUP["provider"]
        assert mocked.call_count == 2
    else:
        with pytest.raises(AuthError) as error:
            resolver(cfg, requested=PRIMARY["provider"], target_model=PRIMARY["model"])
        assert error.value.code == "invalid_grant"
        assert mocked.call_count == 1


@pytest.mark.parametrize("model, status, allowed", [
    ("primary", 401, False), ("primary", 429, True), ("separate-aux", 401, True),
])
def test_explicit_auxiliary_chain_honors_same_model_policy(tmp_path, monkeypatch, model, status, allowed):
    import openai
    from agent import auxiliary_client as aux

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cfg = {"model": {"provider": "openai-api", "default": "primary"},
           "fallback_routes": [{"when": {"provider": "openai-api", "model": "primary"},
                                "fallback_on": ["rate_limit"], "fallback_providers": [BACKUP]}],
           "auxiliary": {"title_generation": {"fallback_chain": [{"provider": "openrouter", "model": "backup"}]}}}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))
    response = httpx.Response(status, request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"))
    failure = (openai.AuthenticationError if status == 401 else openai.RateLimitError)(
        "Primary refused request", response=response, body=None)
    primary = Mock(base_url="https://api.openai.com/v1", api_key="fixture")
    primary.chat.completions.create.side_effect = failure
    backup = Mock(base_url="https://openrouter.ai/api/v1", api_key="fixture")
    backup.chat.completions.create.return_value = SimpleNamespace(choices=[
        SimpleNamespace(message=SimpleNamespace(content="Backup title"))])
    monkeypatch.setattr(aux, "_get_cached_client", lambda *_, **__: (primary, model))
    candidate = Mock(return_value=(backup, "backup"))
    monkeypatch.setattr(aux, "_resolve_fallback_entry", candidate)
    monkeypatch.setattr(aux, "_recover_provider_pool", lambda *_, **__: False)

    def run():
        return aux.call_llm("title_generation", provider="openai-api", model=model,
                            messages=[{"role": "user", "content": "Title the meeting agenda."}])

    if allowed:
        assert run().choices[0].message.content == "Backup title"
        assert candidate.call_count == 1
    else:
        with pytest.raises(openai.AuthenticationError) as error:
            run()
        assert error.value is failure
        candidate.assert_not_called()
