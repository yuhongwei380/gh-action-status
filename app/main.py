from __future__ import annotations

import asyncio
import hmac
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.sessions import SessionMiddleware

from .alerts import AlertEngine, AlertStateStore, DingTalkNotifier, NotificationError, monitor_loop
from .config import AppConfig, ConfigStore, default_alert_settings
from .fonts import FontDownloadError, FontStore
from .github import GitHubAPIError, RunnerService

BASE_DIR = Path(__file__).resolve().parent


class LoginPayload(BaseModel):
    password: str


class AlertRoutePayload(BaseModel):
    match_type: Literal["runner", "label"]
    match_value: str = Field(min_length=1, max_length=200)
    mentions: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("match_value")
    @classmethod
    def strip_match_value(cls, value: str) -> str:
        return value.strip()

    @field_validator("mentions")
    @classmethod
    def validate_mentions(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for value in values:
            mobile = value.strip()
            if not re.fullmatch(r"\+?\d{6,20}", mobile):
                raise ValueError("@手机号格式不正确")
            if mobile not in cleaned:
                cleaned.append(mobile)
        return cleaned


Provider = Literal["github", "gitea"]


class AlertSettingsPayload(BaseModel):
    providers: list[Provider] | None = Field(default=None, max_length=2)
    enabled: bool = False
    webhook: str | None = Field(default=None, max_length=1000)
    secret: str | None = Field(default=None, max_length=500)
    offline_after: int = Field(default=120, ge=10, le=3600)
    recovery_enabled: bool = True
    default_mentions: list[str] = Field(default_factory=list, max_length=50)
    routes: list[AlertRoutePayload] = Field(default_factory=list, max_length=100)
    ignored_runner_ids: list[str] = Field(default_factory=list, max_length=5000)

    @field_validator("ignored_runner_ids")
    @classmethod
    def validate_ignored_runner_ids(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for value in values:
            runner_id = value.strip()
            if not re.fullmatch(r"[1-9]\d{0,19}", runner_id):
                raise ValueError("忽略告警的 Runner ID 格式不正确")
            if runner_id not in cleaned:
                cleaned.append(runner_id)
        return cleaned

    @field_validator("default_mentions")
    @classmethod
    def validate_default_mentions(cls, values: list[str]) -> list[str]:
        return AlertRoutePayload.validate_mentions(values)

    @field_validator("webhook")
    @classmethod
    def validate_webhook(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        webhook = value.strip()
        parsed = urlparse(webhook)
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not (
            hostname == "dingtalk.com" or hostname.endswith(".dingtalk.com")
        ):
            raise ValueError("Webhook 必须是钉钉官方 HTTPS 地址")
        return webhook


class SettingsPayload(BaseModel):
    provider: Provider = "github"
    enabled: bool = True
    scope_type: Literal["organization", "repository", "enterprise", "instance", "user"]
    scope: str = Field(default="", max_length=200)
    api_url: str = Field(min_length=8, max_length=500)
    token: str | None = Field(default=None, max_length=500)
    refresh_interval: int = Field(default=30, ge=10, le=3600)
    alerts: AlertSettingsPayload | None = None

    @field_validator("scope", "api_url")
    @classmethod
    def strip_values(cls, value: str) -> str:
        return value.strip()

    @field_validator("api_url")
    @classmethod
    def validate_api_url(cls, value: str) -> str:
        if not value.startswith("https://") and not (
            os.getenv("ALLOW_HTTP_API", "false").lower() == "true" and value.startswith("http://")
        ):
            raise ValueError("API 地址必须使用 HTTPS")
        parsed = urlparse(value)
        if not parsed.hostname or parsed.port == 0 or parsed.username is not None or parsed.query or parsed.fragment:
            raise ValueError("请填写有效的 API 地址")
        return value.rstrip("/")


class PlatformMonitor:
    def __init__(self, store: ConfigStore) -> None:
        self.store = store
        self.runners = RunnerService(store)
        self.alert_state = AlertStateStore(store.data_dir / "alerts.db")
        self.alert_engine = AlertEngine(self.alert_state, DingTalkNotifier())
        self.wake = asyncio.Event()

    def alert_config(self, monitors: dict[str, "PlatformMonitor"]) -> AppConfig:
        config = self.store.load()
        # Only the channel credentials are shared. Rules and state belong to the runner source.
        for name, monitor in monitors.items():
            channel = monitor.store.load().alerts if monitor is not self else config.alerts
            if channel.get("enabled") and config.provider in channel.get("providers", [name]):
                config.alerts.update(enabled=True, webhook=channel["webhook"], secret=channel.get("secret", ""))
                return config
        config.alerts["enabled"] = False
        return config

    async def run(self, monitors: dict[str, "PlatformMonitor"]) -> None:
        await monitor_loop(lambda: self.alert_config(monitors), self.runners, self.alert_engine, self.wake)


async def combined_snapshot(monitors: dict[str, PlatformMonitor], force: bool) -> dict[str, Any]:
    configs = {name: monitor.store.load() for name, monitor in monitors.items()}
    active = {name: cfg for name, cfg in configs.items() if cfg.enabled and cfg.scope}
    if not active:
        if any(cfg.scope for cfg in configs.values()):
            raise GitHubAPIError("所有平台已暂停，请在连接设置中启用监控", 409)
        return await monitors["github"].runners.snapshot(force=force)
    if len(active) == 1:
        return await monitors[next(iter(active))].runners.snapshot(force=force)

    results = await asyncio.gather(
        *(asyncio.wait_for(monitors[name].runners.snapshot(force=force), timeout=16) for name in active),
        return_exceptions=True,
    )
    snapshots = {}
    errors = {}
    for name, result in zip(active, results):
        if isinstance(result, asyncio.TimeoutError):
            errors[name] = "同步超时"
        elif isinstance(result, GitHubAPIError):
            errors[name] = str(result)
        elif isinstance(result, BaseException):
            raise result
        else:
            snapshots[name] = result
    if not snapshots:
        raise GitHubAPIError(" · ".join(f"{name}: {error}" for name, error in errors.items()))
    return {
        **RunnerService.summarize([r for snapshot in snapshots.values() for r in snapshot["runners"]]),
        "provider": "all",
        "sources": {
            name: {key: snapshot[key] for key in ("scope", "summary", "labels", "fetched_at", "cached", "rate_limit")}
            for name, snapshot in snapshots.items()
        },
        "errors": errors,
        "refresh_interval": min(cfg.refresh_interval for cfg in active.values()),
        "fetched_at": min(snapshot["fetched_at"] for snapshot in snapshots.values()),
        "cached": all(snapshot["cached"] for snapshot in snapshots.values()),
        "rate_limit": snapshots.get("github", {}).get("rate_limit", {}),
    }


def create_app(data_dir: Path | None = None) -> FastAPI:
    secret = os.getenv("APP_SECRET", "change-me-before-production")
    resolved_data_dir = data_dir or Path(os.getenv("DATA_DIR", "./data"))
    # Keep the original config and its SQLite history together, including Gitea-only installs.
    original = ConfigStore(resolved_data_dir, secret).load().provider
    monitors = {
        name: PlatformMonitor(ConfigStore(
            resolved_data_dir if name == original else resolved_data_dir / name, secret, name
        ))
        for name in ("github", "gitea")
    }
    font_store = FontStore(resolved_data_dir / "fonts", BASE_DIR / "font-cache")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        tasks = [asyncio.create_task(m.run(monitors), name=f"{name}-monitor") for name, m in monitors.items()]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(title="Runner Beacon", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.monitors = monitors
    app.state.store = monitors[original].store
    app.state.runners = monitors[original].runners
    app.state.alert_engine = monitors[original].alert_engine
    app.state.font_store = font_store
    app.state.admin_password = os.getenv("ADMIN_PASSWORD", "admin")
    app.state.insecure_defaults = secret == "change-me-before-production" or app.state.admin_password == "admin"

    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        session_cookie="runner_beacon_session",
        same_site="strict",
        https_only=os.getenv("COOKIE_SECURE", "false").lower() == "true",
        max_age=60 * 60 * 12,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; font-src 'self'; script-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'"
        )
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"
        return response

    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(BASE_DIR / "static" / "index.html")

    @app.get("/fonts/{filename}", include_in_schema=False)
    async def font_asset(filename: str) -> FileResponse:
        try:
            path = await font_store.ensure(filename)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Font not found") from exc
        except FontDownloadError as exc:
            raise HTTPException(status_code=503, detail="Official font is temporarily unavailable") from exc
        return FileResponse(
            path,
            media_type="font/woff2",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/session")
    async def session(request: Request) -> dict[str, bool]:
        return {
            "authenticated": bool(request.session.get("authenticated")),
            "insecure_defaults": app.state.insecure_defaults,
        }

    @app.post("/api/login")
    async def login(payload: LoginPayload, request: Request) -> dict[str, bool]:
        if not hmac.compare_digest(payload.password, app.state.admin_password):
            raise HTTPException(status_code=401, detail="密码错误")
        request.session.clear()
        request.session["authenticated"] = True
        return {"authenticated": True}

    @app.post("/api/logout")
    async def logout(request: Request) -> dict[str, bool]:
        request.session.clear()
        return {"authenticated": False}

    def require_auth(request: Request) -> bool:
        if not request.session.get("authenticated"):
            raise HTTPException(status_code=401, detail="请先登录")
        return True

    def settings_view(config: AppConfig) -> dict[str, object]:
        return {
            "provider": config.provider,
            "enabled": config.enabled,
            "scope_type": config.scope_type,
            "scope": config.scope,
            "api_url": config.api_url,
            "refresh_interval": config.refresh_interval,
            "has_token": bool(config.token),
            "token_hint": f"••••{config.token[-4:]}" if len(config.token) >= 4 else ("••••" if config.token else ""),
            "alerts": {
                "enabled": bool(config.alerts.get("enabled")),
                "providers": config.alerts.get("providers", [config.provider]),
                "has_webhook": bool(config.alerts.get("webhook")),
                "webhook": str(config.alerts.get("webhook", "")),
                "has_secret": bool(config.alerts.get("secret")),
                "offline_after": int(config.alerts.get("offline_after", 120)),
                "recovery_enabled": bool(config.alerts.get("recovery_enabled", True)),
                "default_mentions": config.alerts.get("default_mentions", []),
                "routes": config.alerts.get("routes", []),
                "ignored_runner_ids": config.alerts.get("ignored_runner_ids", []),
            },
        }

    def selected_provider(request: Request, provider: Provider | None) -> str:
        if provider:
            return provider
        if request.session.get("provider") in monitors:
            return request.session["provider"]
        return next((name for name, m in monitors.items() if m.store.load().scope), original)

    @app.get("/api/settings")
    async def get_settings(request: Request, provider: Provider | None = None,
                           _: bool = Depends(require_auth)) -> dict[str, object]:
        connections = {name: settings_view(m.store.load()) for name, m in monitors.items()}
        return {**connections[selected_provider(request, provider)], "connections": connections}

    @app.put("/api/settings")
    async def update_settings(request: Request, payload: SettingsPayload, _: bool = Depends(require_auth)) -> dict[str, object]:
        monitor = monitors[payload.provider]
        current = monitor.store.load()
        changed = (current.provider, current.api_url) != (payload.provider, payload.api_url)
        token = (payload.token or "").strip()
        if changed and not token:
            raise HTTPException(status_code=422, detail="更换 API 地址后请重新填写 Token")
        token = token or current.token
        if not token:
            raise HTTPException(status_code=422, detail="请填写访问 Token")
        alerts = dict(current.alerts or default_alert_settings())
        if payload.alerts is not None:
            incoming = payload.alerts.model_dump()
            if incoming["providers"] is None:
                incoming["providers"] = alerts.get("providers", [payload.provider])
            incoming["providers"] = list(dict.fromkeys(incoming["providers"]))
            incoming["webhook"] = incoming["webhook"] or alerts.get("webhook", "")
            incoming["secret"] = incoming["secret"] or alerts.get("secret", "")
            alerts = incoming
        if changed and current.scope:
            alerts["ignored_runner_ids"] = []
        if alerts.get("enabled") and not alerts.get("webhook"):
            raise HTTPException(status_code=422, detail="启用告警前请填写钉钉 Webhook")
        if alerts.get("enabled"):
            targets = set(alerts.get("providers", [payload.provider]))
            if not targets:
                raise HTTPException(status_code=422, detail="请至少选择一个告警平台")
            for name, other in monitors.items():
                if other is monitor:
                    continue
                channel = other.store.load().alerts
                if channel.get("enabled") and targets.intersection(channel.get("providers", [name])):
                    source = "GitHub" if name == "github" else "Gitea"
                    raise HTTPException(status_code=422, detail=f"平台已使用 {source} 的通知渠道，请先在该渠道取消勾选或停用")
        config = AppConfig(
            provider=payload.provider,
            enabled=payload.enabled,
            scope_type=payload.scope_type,
            scope={"instance": "全站", "user": "当前用户"}.get(payload.scope_type, payload.scope),
            api_url=payload.api_url,
            token=token,
            refresh_interval=payload.refresh_interval,
            alerts=alerts,
        )
        # Validate repository formatting before persisting.
        RunnerService._endpoint(config)
        monitor.store.save(config)
        monitor.runners.invalidate()
        monitor.alert_state.reset()
        monitor.wake.set()
        channel_fields = ("enabled", "providers", "webhook", "secret")
        if any(current.alerts.get(key) != alerts.get(key) for key in channel_fields):
            for other in monitors.values():
                if other is not monitor:
                    other.wake.set()
        request.session["provider"] = payload.provider
        return {"saved": True, "token_hint": f"••••{token[-4:]}"}

    @app.post("/api/alerts/test")
    async def test_alert(request: Request, provider: Provider | None = None,
                         _: bool = Depends(require_auth)) -> dict[str, bool]:
        monitor = monitors[selected_provider(request, provider)]
        config = monitor.alert_config(monitors)
        if not config.alerts.get("enabled"):
            config = monitor.store.load()
        if not config.alerts.get("webhook"):
            raise HTTPException(status_code=422, detail="请先保存钉钉 Webhook")
        try:
            await monitor.alert_engine.send_test(config)
        except NotificationError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"sent": True}

    @app.get("/api/runners")
    async def runners(request: Request, force: bool = False) -> dict[str, object]:
        # Status data is intentionally public. Only authenticated administrators
        # may bypass the cache, preventing anonymous clients from exhausting the
        # upstream API rate limit.
        is_admin = bool(request.session.get("authenticated"))
        return await combined_snapshot(monitors, force=force and is_admin)

    @app.exception_handler(GitHubAPIError)
    async def github_error(_: Request, exc: GitHubAPIError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": str(exc), "code": "github_api_error"},
        )

    return app
app = create_app()
