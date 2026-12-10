"""Real loopback runtime and profile-scoped fallback configuration (#110822).

Run via scripts/run_tests.sh. Only the bounded loopback server receives model traffic.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
import pytest
import yaml


@pytest.mark.parametrize("scenario, reasons, allowed", [
    ("auth", ["overloaded"], False),
    ("overload", ["overloaded"], True),
    ("auth_refresh_revoked", ["overloaded"], False),
    ("auth_refresh_overload", ["overloaded"], True),
    ("incomplete", ["incomplete_response"], True),
    ("embedded_429", ["rate_limit"], True),
    ("empty", ["rate_limit"], False),
])
def test_scoped_turn_fallback_over_loopback(tmp_path, monkeypatch, scenario, reasons, allowed):
    from run_agent import AIAgent
    from hermes_cli import auth, auth_codex
    from hermes_cli.fallback_config import select_fallback_chain
    from hermes_cli.runtime_provider import resolve_runtime_with_fallback

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            requests.append(body)
            if body["model"] == "primary-model":
                status, result = {
                    "auth": (401, {"error": {"message": "Fixture credential denied"}}),
                    "overload": (503, {"error": {"message": "Fixture overloaded"}}),
                    "embedded_429": (200, {"choices": [], "error": {"code": 429}}),
                    "empty": (200, {"choices": []}),
                }[scenario]
            else:
                status = 200
                result = {"id": "loopback", "object": "chat.completion", "created": 1,
                      "model": body["model"], "choices": [{"index": 0, "finish_reason": "stop",
                      "message": {"role": "assistant", "content": "Backup route answered."}}],
                      "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
            data = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/v1"
    chain = [{"provider": "backup-lan", "model": "backup-model", "base_url": url, "api_key": "fixture"}]
    is_codex = scenario.startswith("auth_refresh") or scenario == "incomplete"
    primary_provider = "openai-codex" if is_codex else "primary-lan"
    cfg = {"model": {"provider": primary_provider, "default": "primary-model"},
           "providers": {"primary-lan": {"base_url": url, "api_key": "fixture"},
                         "backup-lan": {"base_url": url, "api_key": "fixture"}},
           "fallback_providers": [{"provider": "never-contacted", "model": "global"}],
           "fallback_routes": [{"when": {"provider": primary_provider, "model": "primary-model"},
                                "fallback_on": reasons,
                                "fallback_providers": chain}]}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("agent.retry_utils.jittered_backoff", lambda *a, **kw: 0)
    monkeypatch.setattr("agent.turn_recovery.compute_error_backoff", lambda *a, **kw: 0)
    token_posts = []

    def token_response(request):
        token_posts.append(request)
        if scenario == "auth_refresh_revoked":
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(503, json={"error": "service_unavailable"})

    def credentials(*, force_refresh=False, **kwargs):
        if force_refresh:
            auth_codex.refresh_codex_oauth_pure("fixture", "fixture-refresh")
        return {"api_key": "fixture", "base_url": url}

    monkeypatch.setattr(auth, "resolve_codex_runtime_credentials", credentials)
    monkeypatch.setattr(auth_codex, "_codex_http_client", lambda **kw: httpx.Client(
        transport=httpx.MockTransport(token_response)))
    agent = None
    try:
        if is_codex:
            runtime = {"provider": primary_provider, "api_key": "fixture", "api_mode": "codex_responses"}
        else:
            runtime, entry = resolve_runtime_with_fallback(cfg, requested=primary_provider, target_model="primary-model")
            assert entry is None
        with patch("model_tools.get_tool_definitions", return_value=[]), \
             patch("model_tools.check_toolset_requirements", return_value={}):
            agent = AIAgent(model="primary-model", provider=runtime["provider"],
                            requested_provider=primary_provider, api_key=runtime["api_key"], base_url=url,
                            api_mode=runtime.get("api_mode"),
                            quiet_mode=True, skip_context_files=True, skip_memory=True,
                            fallback_model=select_fallback_chain(cfg, primary_provider, "primary-model"))
        agent._disable_streaming = True  # The loopback fixture returns ordinary HTTP JSON.
        if is_codex:
            # Simulate only the primary wire reply; real turn handling and the backup SDK run below.
            original_call = agent._interruptible_api_call

            def primary_call(kwargs):
                if agent.provider != primary_provider:
                    return original_call(kwargs)
                if scenario == "incomplete":
                    return SimpleNamespace(status="incomplete", output=[],
                                           incomplete_details=SimpleNamespace(reason="max_output_tokens"))
                response = httpx.Response(401, request=httpx.Request("POST", url + "/responses"))
                raise openai.AuthenticationError("Fixture credential denied", response=response, body=None)

            monkeypatch.setattr(agent, "_interruptible_api_call", primary_call)
            monkeypatch.setattr(agent, "_credential_pool", None)
        result = agent.run_conversation("Check the backup route.")
        assert len(token_posts) == int(scenario.startswith("auth_refresh"))
        models = [r["model"] for r in requests]
        if not is_codex:
            assert models[0] == "primary-model"
        if not allowed:
            assert result.get("failed") is True
            assert "backup-model" not in models
            assert agent.model == "primary-model"
            return
        assert result["final_response"] == "Backup route answered."
        assert models.count("backup-model") == 1
        assert models[-1] == "backup-model"
        if scenario != "overload":
            return
        assert (agent.requested_provider, agent.model) == ("backup-lan", "backup-model")
        agent._rate_limited_until = 0
        from agent.agent_runtime_helpers import restore_primary_runtime
        assert restore_primary_runtime(agent)
        assert agent.model == "primary-model"
        from hermes_cli.fallback_config import agent_primary_route, bind_fallback_primary_route
        bind_fallback_primary_route(agent, ("original-primary", "original-model"))
        assert agent_primary_route(agent) == ("original-primary", "original-model")
        agent.switch_model("backup-model", "backup-lan", api_key="fixture", base_url=url,
                           api_mode="chat_completions")
        assert agent_primary_route(agent) == ("backup-lan", "backup-model")
    finally:
        if agent is not None:
            agent.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_scoped_config_writer_and_reload_are_profile_local(tmp_path, monkeypatch):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    from hermes_cli.config import set_config_value
    from gateway import run
    from gateway.run import GatewayRunner

    a, b = tmp_path / "a", tmp_path / "b"
    for home in (a, b):
        home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(a))
    monkeypatch.setattr(run, "_hermes_home", a)
    monkeypatch.setattr("agent.secret_scope.is_multiplex_active", lambda: True)
    runner = SimpleNamespace(_fallback_model=None)
    for home, model in ((a, "backup-a"), (b, "backup-b"), (a, "backup-a")):
        token = set_hermes_home_override(str(home))
        try:
            routes = [{"when": {"provider": "openai-codex", "model": "primary"},
                       "fallback_providers": [{"provider": "openai", "model": model}]}]
            set_config_value("fallback_routes", json.dumps(routes))
            chain = GatewayRunner._refresh_fallback_model(runner, provider="openai-codex", model="primary")
            assert chain == [{"provider": "openai", "model": model}]
            # A torn file retains this exact home AND route's prior policy, never another home's.
            saved_config = (home / "config.yaml").read_bytes()
            (home / "config.yaml").write_text("fallback_routes: [{{{")
            assert GatewayRunner._refresh_fallback_model(
                runner, provider="openai-codex", model="primary") == chain
            assert GatewayRunner._refresh_fallback_model(runner, provider="local", model="private") is None
            (home / "config.yaml").write_bytes(saved_config)
        finally:
            reset_hermes_home_override(token)
