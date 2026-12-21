import asyncio
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

from app.config import AppConfig, ConfigStore
from app.github import GitHubAPIError, RunnerService
from app.main import create_app


def test_dual_dashboard_restart_partial_failure_and_pause(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("APP_SECRET", "secret")
    github = dict(scope_type="organization", scope="team", api_url="https://api.github.com",
                  token="github-private", refresh_interval=60)
    gitea = dict(provider="gitea", scope_type="repository", scope="team/app",
                 api_url="https://git.example/api/v1", token="gitea-private", refresh_interval=15)
    with TestClient(create_app(tmp_path)) as client:
        client.post("/api/login", json={"password": "pw"})
        for settings in (github, gitea):
            assert client.put("/api/settings", json=settings).status_code == 200

    calls = []
    both_started = asyncio.Event()

    async def fetch(self, config):
        calls.append(config.provider)
        if len(calls) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=2)
        assert config.token == f"{config.provider}-private"
        return [{"id": 7, "name": "machine", "status": "online", "busy": config.provider == "github",
                 "labels": [{"name": "gpu"}]}], {}

    monkeypatch.setattr(RunnerService, "_fetch_all", fetch)
    app = create_app(tmp_path)
    with TestClient(app) as client:
        result = client.get("/api/runners").json()
        assert result["provider"] == "all"
        assert result["summary"] == dict(total=2, online=2, busy=1, idle=1, offline=0, utilization=50)
        assert set(result["sources"]) == {"github", "gitea"}
        assert result["refresh_interval"] == 15
        assert result["sources"]["github"]["labels"] == [dict(name="gpu", total=1, online=1, busy=1, offline=0)]
        assert result["sources"]["gitea"]["labels"] == [dict(name="gpu", total=1, online=1, busy=0, offline=0)]
        assert result["labels"] == [dict(name="gpu", total=2, online=2, busy=1, offline=0)]
        assert {(r["provider"], r["id"]) for r in result["runners"]} == {("github", 7), ("gitea", 7)}
        assert "private" not in str(result) and "api_url" not in str(result)
        assert client.get("/api/runners?force=true").json()["cached"]
        assert len(calls) == 2

        client.post("/api/login", json={"password": "pw"})
        settings = client.get("/api/settings?provider=gitea").json()
        assert settings["provider"] == "gitea" and "private" not in str(settings)
        assert settings["connections"]["github"]["scope"] == "team"
        app.state.monitors["github"].runners._fetch_all = AsyncMock(side_effect=GitHubAPIError("timeout"))
        partial = client.get("/api/runners?force=true").json()
        assert partial["errors"] == {"github": "timeout"}
        assert partial["summary"]["total"] == 1
        assert partial["runners"][0]["provider"] == "gitea"

        github.pop("token")
        assert client.put("/api/settings", json={**github, "enabled": False}).status_code == 200
        assert client.get("/api/runners").json()["provider"] == "gitea"
        assert app.state.monitors["github"].store.load().token == "github-private"


@pytest.mark.asyncio
async def test_legacy_gitea_keeps_separate_alert_history(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_SECRET", "secret")
    ConfigStore(tmp_path, "secret").save(AppConfig(provider="gitea", scope="team", token="original"))
    monitors = create_app(tmp_path).state.monitors
    assert monitors["gitea"].store.load().token == "original"
    assert monitors["gitea"].alert_state.path == tmp_path / "alerts.db"
    offline = {"runners": [{"id": 1, "name": "same", "status": "offline"}]}
    for name, monitor in monitors.items():
        monitor.alert_engine.notifier.send = AsyncMock()
        config = monitor.store.load()
        assert config.provider == name
        if name == "github":
            config.alerts["ignored_runner_ids"] = ["1"]
        for now in (10, 200):
            await monitor.alert_engine.process_snapshot(offline, config, now=now)
    monitors["github"].alert_engine.notifier.send.assert_not_awaited()
    sent = monitors["gitea"].alert_engine.notifier.send
    sent.assert_awaited_once()
    assert "Gitea" in sent.await_args.args[1]


def test_channel_selection_and_reuse(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("APP_SECRET", "secret")
    github = dict(scope_type="organization", scope="team", api_url="https://api.github.com", token="github")
    gitea = dict(provider="gitea", scope_type="instance", api_url="https://git.example/api/v1",
                 token="gitea", alerts={"offline_after": 30, "ignored_runner_ids": ["7"]})
    channel = dict(enabled=True, providers=["github", "gitea"],
                   webhook="https://oapi.dingtalk.com/robot/send?access_token=private",
                   secret="SEC-private", offline_after=60)
    # Keep live monitor tasks away from external services.
    monkeypatch.setattr(RunnerService, "snapshot", AsyncMock(return_value={"runners": []}))
    app = create_app(tmp_path)
    with TestClient(app) as client:
        client.post("/api/login", json={"password": "pw"})
        assert client.put("/api/settings", json=gitea).status_code == 200
        for invalid in ([], ["unknown"]):
            assert client.put("/api/settings", json={
                **github, "alerts": {**channel, "providers": invalid},
            }).status_code == 422
        assert client.put("/api/settings", json={**github, "alerts": channel}).status_code == 200
        settings = client.get("/api/settings").json()
        assert settings["alerts"]["providers"] == ["github", "gitea"]
        assert "SEC-private" not in str(settings)
        assert not settings["connections"]["gitea"]["alerts"]["has_webhook"]
        assert client.put("/api/settings", json={**gitea, "alerts": channel}).status_code == 422

    app = create_app(tmp_path)
    monitors = app.state.monitors
    config = monitors["gitea"].alert_config(monitors)
    assert config.alerts["webhook"] == channel["webhook"]
    assert config.alerts["secret"] == channel["secret"]
    assert config.alerts["offline_after"] == 30
    assert config.alerts["ignored_runner_ids"] == ["7"]
    assert monitors["github"].alert_config(monitors).alerts["offline_after"] == 60
    assert "private" not in (tmp_path / "config.json").read_text()
    with TestClient(app) as client:
        client.post("/api/login", json={"password": "pw"})
        send_test = AsyncMock()
        monitors["gitea"].alert_engine.send_test = send_test
        assert client.post("/api/alerts/test?provider=gitea").status_code == 200
        assert send_test.await_args.args[0].alerts["secret"] == channel["secret"]
        github["alerts"] = dict(enabled=True, providers=["gitea"])
        assert client.put("/api/settings", json=github).status_code == 200
        assert not monitors["github"].alert_config(monitors).alerts["enabled"]
        assert monitors["gitea"].alert_config(monitors).alerts["enabled"]
        github["alerts"]["enabled"] = False
        assert client.put("/api/settings", json=github).status_code == 200
        assert not monitors["gitea"].alert_config(monitors).alerts["enabled"]
