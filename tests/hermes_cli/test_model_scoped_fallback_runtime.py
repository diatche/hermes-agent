"""Real loopback runtime and profile-scoped fallback configuration (#110822).

Run via scripts/run_tests.sh. Only the bounded loopback server receives model traffic.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import yaml


def test_scoped_chain_activates_real_client_and_restores_primary(tmp_path, monkeypatch):
    from run_agent import AIAgent
    from agent.error_classifier import FailoverReason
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
            result = {"id": "loopback", "object": "chat.completion", "created": 1,
                      "model": body["model"], "choices": [{"index": 0, "finish_reason": "stop",
                      "message": {"role": "assistant", "content": "Backup route answered."}}],
                      "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
            data = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/v1"
    chain = [{"provider": "backup-lan", "model": "backup-model", "base_url": url, "api_key": "fixture"}]
    cfg = {"model": {"provider": "primary-lan", "default": "primary-model"},
           "providers": {"primary-lan": {"base_url": url, "api_key": "fixture"},
                         "backup-lan": {"base_url": url, "api_key": "fixture"}},
           "fallback_providers": [{"provider": "never-contacted", "model": "global"}],
           "fallback_routes": [{"when": {"provider": "primary-lan", "model": "primary-model"},
                                "fallback_on": ["overloaded"],
                                "fallback_providers": chain}]}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    agent = None
    try:
        runtime, entry = resolve_runtime_with_fallback(cfg, requested="primary-lan", target_model="primary-model")
        assert entry is None
        with patch("model_tools.get_tool_definitions", return_value=[]), \
             patch("model_tools.check_toolset_requirements", return_value={}):
            agent = AIAgent(model="primary-model", provider=runtime["provider"],
                            requested_provider="primary-lan", api_key=runtime["api_key"], base_url=url,
                            quiet_mode=True, skip_context_files=True, skip_memory=True,
                            fallback_model=select_fallback_chain(cfg, "primary-lan", "primary-model"))
        assert not agent._try_activate_fallback(FailoverReason.auth_permanent)
        assert agent.model == "primary-model"
        assert not requests
        assert agent._try_activate_fallback(FailoverReason.overloaded)
        response = agent.client.chat.completions.create(
            model=agent.model, messages=[{"role": "user", "content": "Check backup route."}])
        assert response.choices[0].message.content == "Backup route answered."
        assert (agent.requested_provider, agent.model) == ("backup-lan", "backup-model")
        assert [r["model"] for r in requests] == ["backup-model"]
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
