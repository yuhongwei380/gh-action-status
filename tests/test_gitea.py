import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig, ConfigStore
from app.github import GitHubAPIError, RunnerService
from app.main import create_app

BASE = "https://git.example.org/git/api/v1"


@pytest.mark.parametrize(("kind", "scope", "path"), [
    ("organization", "team", "orgs/team"),
    ("repository", "team/app", "repos/team/app"),
    ("instance", "", "admin"),
    ("user", "", "user"),
])
def test_gitea_endpoints(kind, scope, path):
    config = AppConfig(provider="gitea", api_url=BASE, scope_type=kind, scope=scope)
    assert RunnerService._endpoint(config) == f"{BASE}/{path}/actions/runners"


@pytest.mark.asyncio
async def test_gitea_snapshot(tmp_path, monkeypatch):
    store = ConfigStore(tmp_path, "secret")
    store.save(AppConfig(provider="gitea", scope="team", api_url=BASE, token="test-token"))
    pages = []

    async def get(self, url, headers, params):
        assert url == BASE + "/orgs/team/actions/runners"
        assert headers["Authorization"] == "token test-token"
        assert "X-GitHub-Api-Version" not in headers
        assert params["limit"] == 50 and params["disabled"] == "false"
        page = params["page"]
        pages.append(page)
        return httpx.Response(200, json={"total_count": 3, "runners": [{
            "id": page, "name": f"runner-{page}", "disabled": page == 3,
            "status": "online" if page == 1 else "offline", "busy": page == 1,
            "labels": [{"id": 0, "name": "gpu", "type": "custom"}],
        }]})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    service = RunnerService(store)
    result = await service.snapshot()
    assert result["provider"] == "gitea"
    assert result["summary"] == {
        "total": 2, "online": 1, "offline": 1, "busy": 1, "idle": 0, "utilization": 100,
    }
    assert result["labels"][0]["total"] == 2
    assert result["runners"][0]["os"] == "unknown"
    assert (await service.snapshot())["cached"]
    assert pages == [1, 2, 3]


def test_gitea_settings_isolate_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("APP_SECRET", "secret")
    monkeypatch.setenv("GH_TOKEN", "github-env-token")
    payload = {"provider": "gitea", "scope_type": "instance", "api_url": BASE}
    with TestClient(create_app(tmp_path)) as client:
        client.post("/api/login", json={"password": "pw"})
        assert client.get("/api/settings").json()["provider"] == "github"
        github = {"scope_type": "organization", "scope": "team", "api_url": "https://api.github.com",
                  "alerts": {"ignored_runner_ids": ["1"]}}
        assert client.put("/api/settings", json=github).status_code == 200
        assert client.put("/api/settings", json=payload).status_code == 422
        assert client.put("/api/settings", json={**payload, "token": "gitea-token"}).status_code == 200
        settings = client.get("/api/settings").json()
        assert settings["provider"] == "gitea" and settings["scope"] == "全站"
        assert settings["alerts"]["ignored_runner_ids"] == []
        assert "token" not in settings
        assert client.put("/api/settings", json=payload).status_code == 200
        for invalid in [{"scope_type": "enterprise", "scope": "org"},
                        {"scope_type": "organization"}, {"api_url": "https://other.example/api/v1"}]:
            assert client.put("/api/settings", json={**payload, **invalid}).status_code == 422
    assert ConfigStore(tmp_path / "gitea", "wrong-secret", "gitea").load().token == ""
    assert ConfigStore(tmp_path, "secret").load().alerts["ignored_runner_ids"] == ["1"]


def test_gitea_unauthorized():
    with pytest.raises(GitHubAPIError, match="Gitea Token") as error:
        RunnerService._raise_for_response(httpx.Response(401), "Gitea")
    assert error.value.status_code == 424


def test_switch_instance_to_org_reuses_saved_token(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    requests = []

    async def get(self, url, headers, params):
        requests.append((url, headers["Authorization"]))
        return httpx.Response(200, json={"total_count": 0, "runners": []})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    payload = {"provider": "gitea", "api_url": BASE}
    with TestClient(create_app(tmp_path)) as client:
        client.post("/api/login", json={"password": "pw"})
        for fields in ({"scope_type": "instance", "token": "new-token"},
                       {"scope_type": "organization", "scope": "team", "token": None}):
            assert client.put("/api/settings", json={**payload, **fields}).status_code == 200
            assert client.get("/api/runners").status_code == 200
    assert requests == [
        (BASE + "/admin/actions/runners", "token new-token"),
        (BASE + "/orgs/team/actions/runners", "token new-token"),
    ]


def test_gitea_forbidden_explains_required_scope_without_exposing_token_scopes():
    response = httpx.Response(403, json={
        "message": "token does not have at least one of required scope(s), "
                   "required=[read:organization], token scope=read:admin",
    })
    with pytest.raises(GitHubAPIError, match="read:organization") as error:
        RunnerService._raise_for_response(response, "Gitea")
    assert error.value.status_code == 403
    assert "read:admin" not in str(error.value)


def test_gitea_forbidden_handles_non_json_gateway_response():
    with pytest.raises(GitHubAPIError, match="403") as error:
        RunnerService._raise_for_response(httpx.Response(403, text="private gateway details"), "Gitea")
    assert "private" not in str(error.value)
