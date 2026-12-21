from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote
from urllib.parse import urlparse

import httpx

from .config import AppConfig, ConfigStore


class GitHubAPIError(RuntimeError):
    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


class RunnerService:
    def __init__(self, store: ConfigStore) -> None:
        self.store = store
        self._cache: dict[str, Any] | None = None
        self._cache_key = ""
        self._lock = asyncio.Lock()

    def invalidate(self) -> None:
        self._cache = None
        self._cache_key = ""

    async def snapshot(self, force: bool = False) -> dict[str, Any]:
        config = self.store.load()
        if not config.enabled or not config.token or not config.scope:
            raise GitHubAPIError("请先完成 Runner 连接配置", 409)

        cache_key = f"{config.provider}|{config.api_url}|{config.scope_type}|{config.scope}"
        if not force and self._cache and self._cache_key == cache_key:
            fetched = datetime.fromisoformat(self._cache["fetched_at"])
            age = (datetime.now(timezone.utc) - fetched).total_seconds()
            if age < config.refresh_interval:
                return {**self._cache, "cached": True}

        async with self._lock:
            if not force and self._cache and self._cache_key == cache_key:
                fetched = datetime.fromisoformat(self._cache["fetched_at"])
                if (datetime.now(timezone.utc) - fetched).total_seconds() < config.refresh_interval:
                    return {**self._cache, "cached": True}
            runners, rate_limit = await self._fetch_all(config)
            snapshot = self._build_snapshot(runners, config, rate_limit)
            self._cache = snapshot
            self._cache_key = cache_key
            return snapshot

    async def _fetch_all(self, config: AppConfig) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        endpoint = self._endpoint(config)
        gitea = config.provider == "gitea"
        platform = "Gitea" if gitea else "GitHub"
        headers = {"User-Agent": "runner-beacon/1.0"}
        if gitea:
            headers.update({"Accept": "application/json", "Authorization": f"token {config.token}"})
            params = {"limit": 50, "disabled": "false"}
        else:
            headers.update({
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {config.token}",
                "X-GitHub-Api-Version": self._api_version(config.api_url),
            })
            params = {"per_page": 100}
        runners: list[dict[str, Any]] = []
        rate_limit: dict[str, Any] = {}

        try:
            timeout = httpx.Timeout(12.0, connect=5.0)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                for page in range(1, 101):
                    response = await client.get(
                        endpoint, headers=headers, params={**params, "page": page}
                    )
                    rate_limit = {
                        "remaining": _to_int(response.headers.get("x-ratelimit-remaining")),
                        "limit": _to_int(response.headers.get("x-ratelimit-limit")),
                        "reset": _to_int(response.headers.get("x-ratelimit-reset")),
                    }
                    if not response.is_success:
                        self._raise_for_response(response, platform)
                    payload = response.json()
                    batch = payload.get("runners") if isinstance(payload, dict) else None
                    if not isinstance(batch, list):
                        raise ValueError("Missing runners")
                    for item in batch:
                        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                            raise ValueError("Invalid runner")
                        if gitea and item.get("status") not in ("online", "offline"):
                            raise ValueError("Invalid Gitea runner status")
                        for label in item.get("labels") or []:
                            if not isinstance(label, dict) or not isinstance(label.get("name"), str):
                                raise ValueError("Invalid runner label")
                    runners.extend(batch)
                    if not batch:
                        break
                    if gitea:
                        # Gitea may cap the requested page size at the instance level.
                        if len(runners) >= payload.get("total_count", len(runners)):
                            break
                    elif len(batch) < 100:
                        break
                else:
                    raise GitHubAPIError(f"{platform} Runner 列表超过分页上限")
        except (ValueError, TypeError, httpx.InvalidURL) as exc:
            raise GitHubAPIError(f"{platform} 返回的数据格式异常，请检查 API 地址") from exc
        except httpx.TimeoutException as exc:
            raise GitHubAPIError(f"连接 {platform} 超时，请检查网络或 API 地址", 504) from exc
        except httpx.RequestError as exc:
            raise GitHubAPIError(f"无法连接 {platform}，请检查网络或 API 地址", 502) from exc
        return runners, rate_limit

    @staticmethod
    def _endpoint(config: AppConfig) -> str:
        base = config.api_url.rstrip("/")
        scope = config.scope.strip().strip("/")
        if config.provider == "gitea":
            if config.scope_type == "instance":
                return f"{base}/admin/actions/runners"
            if config.scope_type == "user":
                return f"{base}/user/actions/runners"
        if not scope:
            raise GitHubAPIError("请填写作用域", 422)
        if config.scope_type == "organization":
            return f"{base}/orgs/{quote(scope, safe='')}/actions/runners"
        if config.provider == "github" and config.scope_type == "enterprise":
            return f"{base}/enterprises/{quote(scope, safe='')}/actions/runners"
        if config.scope_type == "repository":
            parts = scope.split("/")
            if len(parts) != 2 or not all(parts):
                raise GitHubAPIError("仓库作用域格式应为 owner/repository", 422)
            owner, repo = (quote(part, safe="") for part in parts)
            return f"{base}/repos/{owner}/{repo}/actions/runners"
        raise GitHubAPIError("不支持的作用域类型", 422)

    @staticmethod
    def _api_version(api_url: str) -> str:
        """Use the current cloud API while retaining broad GHES compatibility."""
        hostname = (urlparse(api_url).hostname or "").lower()
        return "2026-03-10" if hostname == "api.github.com" or hostname.endswith(".ghe.com") else "2022-11-28"

    @staticmethod
    def _raise_for_response(response: httpx.Response, platform: str = "GitHub") -> None:
        messages = {
            401: f"{platform} Token 无效或已过期",
            403: "Token 权限不足或 API 速率已达上限",
            404: ("请检查 Gitea 的 /api/v1 地址、Runner 接口支持和访问权限"
                  if platform == "Gitea" else "找不到该作用域，或 Token 无权访问"),
        }
        message = messages.get(response.status_code, f"{platform} API 返回错误（{response.status_code}）")
        if platform == "Gitea" and response.status_code == 403:
            message = _gitea_forbidden(response)
        # Do not propagate an upstream 401 as our own authentication failure:
        # the browser uses local 401 responses to detect an expired admin session.
        status_code = 424 if response.status_code == 401 else (response.status_code if 400 <= response.status_code < 500 else 502)
        raise GitHubAPIError(message, status_code)

    @staticmethod
    def _build_snapshot(
        raw_runners: list[dict[str, Any]], config: AppConfig, rate_limit: dict[str, Any]
    ) -> dict[str, Any]:
        runners: list[dict[str, Any]] = []
        for item in raw_runners:
            if config.provider == "gitea" and item.get("disabled"):
                continue
            status = "online" if item.get("status") == "online" else "offline"
            busy = bool(item.get("busy")) and status == "online"
            item_labels = [label.get("name", "") for label in (item.get("labels") or []) if label.get("name")]
            runner = {
                "provider": config.provider,
                "id": item.get("id"),
                "name": item.get("name", "未命名 Runner"),
                "os": item.get("os", "unknown"),
                "status": status,
                "busy": busy,
                "labels": item_labels,
            }
            runners.append(runner)
        return {
            **RunnerService.summarize(runners),
            "provider": config.provider,
            "scope": {"type": config.scope_type, "name": config.scope},
            "rate_limit": rate_limit,
            "refresh_interval": config.refresh_interval,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "cached": False,
        }

    @staticmethod
    def summarize(runners: list[dict[str, Any]]) -> dict[str, Any]:
        labels: dict[str, dict[str, Any]] = {}
        for runner in runners:
            for name in runner["labels"]:
                stat = labels.setdefault(name, {"name": name, "total": 0, "online": 0, "busy": 0, "offline": 0})
                stat["total"] += 1
                stat[runner["status"]] += 1
                if runner["busy"]:
                    stat["busy"] += 1

        runners.sort(key=lambda runner: (runner["status"] == "offline", not runner["busy"], runner["name"].lower()))
        label_list = sorted(labels.values(), key=lambda label: (-label["total"], label["name"].lower()))
        total = len(runners)
        online = sum(runner["status"] == "online" for runner in runners)
        busy = sum(runner["busy"] for runner in runners)
        return {
            "summary": {
                "total": total,
                "online": online,
                "idle": online - busy,
                "busy": busy,
                "offline": total - online,
                "utilization": round(busy / online * 100) if online else 0,
            },
            "labels": label_list,
            "runners": runners,
        }


def _gitea_forbidden(response: httpx.Response) -> str:
    # The dashboard is public. Never echo upstream messages or granted token scopes.
    try:
        body = response.json()
    except ValueError:
        body = None
    reason = body.get("message") if isinstance(body, dict) else None
    if isinstance(reason, str):
        for permission, scope in (
            ("organization", "组织"), ("repository", "仓库"),
            ("admin", "实例"), ("user", "当前用户"),
        ):
            if f"required=[read:{permission}]" in reason:
                return f"「{scope}」作用域需要 Token 的 {permission} 可读权限（read:{permission}），请核对作用域和令牌"
        if "user should be the site admin" in reason:
            return "实例监控需要站点管理员账号"
        if "Must be an organization owner" in reason:
            return "组织监控需要组织所有者或站点管理员账号"
        if "user should be the owner of the repo" in reason:
            return "仓库监控需要仓库所有者或站点管理员账号"
    return "Gitea 拒绝访问（403），请检查令牌权限、账号角色及网关限制"


def _to_int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None
