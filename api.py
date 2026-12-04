"""FastAPI backend and REST API endpoints for Stock Checker."""

import logging
import os
from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import Body, FastAPI, HTTPException, Query, Request, status
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

from config import APP_VERSION, DEFAULT_SELECTOR, STATIC_DIR
from database import Database, DuplicateProductError
from discord_client import DiscordManager
from log_manager import LogManager
from notifications import (
    build_webhook_payload,
    send_discord_rest_message,
    send_telegram_notification,
    send_webhook_notification,
)
from stock_checker import (
    VALID_STRATEGIES,
    ProductPausedError,
    StockChecker,
    StockMonitor,
)

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Pydantic schemas
# ----------------------------------------------------------------------


def _validate_http_url(value: str) -> str:
    cleaned = value.strip()
    if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
        raise ValueError("URL must start with http:// or https://")
    return cleaned


class HealthResponse(BaseModel):
    status: str
    version: str


class StatusResponse(BaseModel):
    total_products: int
    in_stock_count: int
    out_of_stock_count: int
    paused_count: int = 0
    discord_configured: bool
    discord_connected: bool
    notifications_enabled: bool
    check_interval: int
    last_check: Optional[str] = None
    is_checking: bool


def _validate_strategy_value(value: str) -> str:
    """Normalize and validate a stock detection strategy string."""
    cleaned = value.strip().lower()
    if cleaned not in VALID_STRATEGIES:
        allowed = ", ".join(VALID_STRATEGIES)
        raise ValueError(f"Unsupported strategy '{value}'. Must be one of: {allowed}.")
    return cleaned


class ProductResponse(BaseModel):
    id: int
    name: str
    url: str
    selector: str
    strategy: str = "auto"
    strategy_details: Optional[str] = None
    in_stock: bool
    enabled: bool = True
    current_price: Optional[float] = None
    currency: str = "USD"
    previous_price: Optional[float] = None
    last_checked: Optional[str] = None
    last_status_change: Optional[str] = None
    last_error: Optional[str] = None
    created_at: Optional[str] = None


class ProductCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    url: str = Field(..., min_length=1, max_length=2048)
    selector: Optional[str] = Field(default=None, max_length=500)
    strategy: str = Field(default="auto", max_length=50)
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Product name cannot be empty.")
        return cleaned

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        return _validate_http_url(v)

    @field_validator("strategy")
    @classmethod
    def validate_strategy(cls, v: str) -> str:
        return _validate_strategy_value(v)

    @model_validator(mode="after")
    def normalize_selector(self) -> "ProductCreateRequest":
        cleaned_selector = (self.selector or "").strip()
        if self.strategy == "css_selector":
            cleaned_selector = cleaned_selector or DEFAULT_SELECTOR
        if cleaned_selector:
            err = StockChecker.validate_selector(cleaned_selector)
            if err:
                raise ValueError(err)
        self.selector = cleaned_selector
        return self


class ProductUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    url: Optional[str] = Field(default=None, min_length=1, max_length=2048)
    selector: Optional[str] = Field(default=None, max_length=500)
    strategy: Optional[str] = Field(default=None, max_length=50)
    enabled: Optional[bool] = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Product name cannot be empty.")
        return cleaned

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return _validate_http_url(v)

    @field_validator("strategy")
    @classmethod
    def validate_strategy(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return _validate_strategy_value(v)

    @field_validator("selector")
    @classmethod
    def validate_selector(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if cleaned:
            err = StockChecker.validate_selector(cleaned)
            if err:
                raise ValueError(err)
        return cleaned


class TestSelectorRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)
    selector: Optional[str] = Field(default=None, max_length=500)
    strategy: Optional[str] = Field(default="auto", max_length=50)

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        return _validate_http_url(v)


class TestSelectorResponse(BaseModel):
    in_stock: bool
    found_selector: bool
    strategy_used: str
    detected_by: str
    error: Optional[str] = None
    details: Optional[str] = None
    price: Optional[float] = None
    currency: str = "USD"


class PriceHistoryEntryResponse(BaseModel):
    id: int
    product_id: Optional[int] = None
    product_name: str
    price: float
    currency: str = "USD"
    recorded_at: Optional[str] = None


class ProductToggleEnabledRequest(BaseModel):
    enabled: bool


class CheckAllResponse(BaseModel):
    checked: int
    skipped_count: int = 0
    in_stock_count: int
    out_of_stock_count: int
    products: list[ProductResponse]


class HistoryEntryResponse(BaseModel):
    id: int
    product_id: Optional[int] = None
    product_name: str
    status: str
    notification_sent: bool
    message: Optional[str] = None
    created_at: Optional[str] = None


class SettingsResponse(BaseModel):
    discord_token_set: bool
    discord_token_masked: str
    discord_channel_id: str
    check_stock_interval: int
    notifications_enabled: bool
    telegram_bot_token_set: bool
    telegram_bot_token_masked: str
    telegram_chat_id: str
    telegram_enabled: bool
    webhook_url: str
    webhook_enabled: bool
    price_alerts_enabled: bool
    proxy_list: str
    proxy_enabled: bool
    domain_rate_limit_delay: float


class SettingsUpdateRequest(BaseModel):
    discord_token: Optional[str] = None
    discord_channel_id: Optional[str] = None
    check_stock_interval: Optional[int] = Field(default=None, ge=1, le=86400)
    notifications_enabled: Optional[bool] = None
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    telegram_enabled: Optional[bool] = None
    webhook_url: Optional[str] = Field(default=None, max_length=2048)
    webhook_enabled: Optional[bool] = None
    price_alerts_enabled: Optional[bool] = None
    proxy_list: Optional[str] = Field(default=None, max_length=20000)
    proxy_enabled: Optional[bool] = None
    domain_rate_limit_delay: Optional[float] = Field(default=None, ge=0.0, le=300.0)

    @field_validator("webhook_url")
    @classmethod
    def validate_webhook_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return ""
        return _validate_http_url(cleaned)


class TestDiscordRequest(BaseModel):
    discord_token: Optional[str] = None
    discord_channel_id: Optional[str] = None


class TestTelegramRequest(BaseModel):
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None


class TestWebhookRequest(BaseModel):
    webhook_url: Optional[str] = None


class TestDiscordResponse(BaseModel):
    success: bool
    error: Optional[str] = None


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def mask_token(token: str) -> str:
    """Return a masked representation of a secret token."""
    cleaned = token.strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "••••" + cleaned[-2:]
    return f"{cleaned[:4]}...{cleaned[-4:]}"


def _parse_bool_setting(db: Database, key: str, default: str = "false") -> bool:
    raw = (db.get_setting(key, default) or default).strip().lower()
    return raw in ("true", "1", "yes", "on")


def _build_settings_response(db: Database) -> SettingsResponse:
    token = (db.get_setting("discord_token", "") or "").strip()
    channel_id = (db.get_setting("discord_channel_id", "") or "").strip()
    raw_interval = db.get_setting("check_stock_interval", "15") or "15"
    try:
        interval = max(1, int(raw_interval))
    except ValueError:
        interval = 15
    notifications_enabled = _parse_bool_setting(db, "notifications_enabled", "true")

    tg_token = (db.get_setting("telegram_bot_token", "") or "").strip()
    tg_chat_id = (db.get_setting("telegram_chat_id", "") or "").strip()
    tg_enabled = _parse_bool_setting(db, "telegram_enabled", "false")

    webhook_url = (db.get_setting("webhook_url", "") or "").strip()
    webhook_enabled = _parse_bool_setting(db, "webhook_enabled", "false")
    price_alerts_enabled = _parse_bool_setting(db, "price_alerts_enabled", "true")

    proxy_list = db.get_setting("proxy_list", "") or ""
    proxy_enabled = _parse_bool_setting(db, "proxy_enabled", "false")
    raw_delay = db.get_setting("domain_rate_limit_delay", "1.0") or "1.0"
    try:
        domain_delay = max(0.0, float(raw_delay))
    except ValueError:
        domain_delay = 1.0

    return SettingsResponse(
        discord_token_set=bool(token),
        discord_token_masked=mask_token(token),
        discord_channel_id=channel_id,
        check_stock_interval=interval,
        notifications_enabled=notifications_enabled,
        telegram_bot_token_set=bool(tg_token),
        telegram_bot_token_masked=mask_token(tg_token),
        telegram_chat_id=tg_chat_id,
        telegram_enabled=tg_enabled,
        webhook_url=webhook_url,
        webhook_enabled=webhook_enabled,
        price_alerts_enabled=price_alerts_enabled,
        proxy_list=proxy_list,
        proxy_enabled=proxy_enabled,
        domain_rate_limit_delay=domain_delay,
    )


# ----------------------------------------------------------------------
# Application factory
# ----------------------------------------------------------------------


def create_app(
    db: Optional[Database] = None,
    monitor: Optional[StockMonitor] = None,
    discord_manager: Optional[DiscordManager] = None,
    static_dir: Optional[str] = None,
    start_background_tasks: bool = True,
) -> FastAPI:
    """Create and configure the FastAPI application."""

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        LogManager.setup_logging()
        active_db = db or Database()
        active_discord = discord_manager or DiscordManager(active_db)
        active_monitor = monitor or StockMonitor(
            active_db, discord_manager=active_discord
        )

        application.state.db = active_db
        application.state.discord_manager = active_discord
        application.state.monitor = active_monitor
        application.state.start_background_tasks = start_background_tasks

        if start_background_tasks:
            await active_discord.start()
            active_monitor.start()
        else:
            if not active_discord.is_configured():
                logger.info(
                    "Discord notifications unconfigured. You can configure them "
                    "anytime in the Web UI or via API."
                )

        try:
            yield
        finally:
            if start_background_tasks:
                await active_monitor.stop()
                await active_discord.stop()

    application = FastAPI(
        title="Stock Checker",
        version=APP_VERSION,
        description="Web UI and API for monitoring product stock availability.",
        lifespan=lifespan,
    )

    def _get_db(request: Request) -> Database:
        return request.app.state.db

    def _get_monitor(request: Request) -> StockMonitor:
        return request.app.state.monitor

    def _get_discord(request: Request) -> DiscordManager:
        return request.app.state.discord_manager

    def _record_toggle_history(
        active_db: Database, prev: dict[str, Any], curr: dict[str, Any]
    ) -> None:
        if curr["enabled"] != prev["enabled"]:
            state_label = "resumed" if curr["enabled"] else "paused"
            active_db.add_history(
                product_id=curr["id"],
                product_name=curr["name"],
                status=state_label,
                notification_sent=False,
                message=f"Monitoring {state_label} for {curr['name']}.",
            )

    # ------------------------------------------------------------------
    # Health & Status
    # ------------------------------------------------------------------

    @application.get("/api/health", response_model=HealthResponse)
    async def healthcheck() -> HealthResponse:
        """Container/load-balancer healthcheck endpoint."""
        return HealthResponse(status="ok", version=APP_VERSION)

    @application.get("/api/status", response_model=StatusResponse)
    async def get_status(request: Request) -> StatusResponse:
        """Return aggregate monitoring and Discord status."""
        active_db = _get_db(request)
        active_monitor = _get_monitor(request)
        active_discord = _get_discord(request)

        products = active_db.list_products()
        enabled_products = [p for p in products if p.get("enabled", True)]
        paused_count = len(products) - len(enabled_products)
        in_stock = sum(1 for p in enabled_products if p["in_stock"])
        out_of_stock = len(enabled_products) - in_stock

        return StatusResponse(
            total_products=len(products),
            in_stock_count=in_stock,
            out_of_stock_count=out_of_stock,
            paused_count=paused_count,
            discord_configured=active_discord.is_configured(),
            discord_connected=active_discord.is_connected(),
            notifications_enabled=active_monitor.notifications_enabled(),
            check_interval=active_monitor.get_check_interval(),
            last_check=active_monitor.last_check,
            is_checking=active_monitor.is_checking,
        )

    # ------------------------------------------------------------------
    # Products
    # ------------------------------------------------------------------

    @application.get("/api/products", response_model=list[ProductResponse])
    async def list_products(request: Request) -> list[dict[str, Any]]:
        """List all monitored products."""
        return _get_db(request).list_products()

    @application.post(
        "/api/products",
        response_model=ProductResponse,
        status_code=status.HTTP_201_CREATED,
    )
    async def create_product(
        payload: ProductCreateRequest, request: Request
    ) -> dict[str, Any]:
        """Create a new monitored product."""
        active_db = _get_db(request)
        try:
            return active_db.create_product(
                name=payload.name,
                url=payload.url,
                selector=payload.selector or "",
                strategy=payload.strategy,
                enabled=payload.enabled,
            )
        except DuplicateProductError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc

    @application.post(
        "/api/products/test-selector", response_model=TestSelectorResponse
    )
    async def test_selector(payload: TestSelectorRequest) -> dict[str, Any]:
        """Test a URL and detection strategy without saving to the database."""
        return await StockChecker.test_selector(
            url=payload.url,
            selector=payload.selector,
            strategy=payload.strategy or "auto",
        )

    @application.put("/api/products/{product_id}", response_model=ProductResponse)
    async def update_product(
        product_id: int, payload: ProductUpdateRequest, request: Request
    ) -> dict[str, Any]:
        """Update an existing monitored product."""
        active_db = _get_db(request)
        existing = active_db.get_product(product_id)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product with id {product_id} not found.",
            )

        next_strategy = (
            payload.strategy if payload.strategy is not None else existing["strategy"]
        )
        next_selector = payload.selector
        if next_strategy == "css_selector":
            candidate_selector = (
                next_selector if next_selector is not None else existing["selector"]
            )
            if not (candidate_selector or "").strip():
                next_selector = DEFAULT_SELECTOR

        try:
            updated = active_db.update_product(
                product_id=product_id,
                name=payload.name,
                url=payload.url,
                selector=next_selector,
                strategy=payload.strategy,
                enabled=payload.enabled,
            )
        except DuplicateProductError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc

        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product with id {product_id} not found.",
            )
        if payload.enabled is not None:
            _record_toggle_history(active_db, existing, updated)
        return updated

    @application.patch(
        "/api/products/{product_id}/enabled", response_model=ProductResponse
    )
    async def toggle_product_enabled(
        product_id: int, payload: ProductToggleEnabledRequest, request: Request
    ) -> dict[str, Any]:
        """Pause or resume stock monitoring for a single product."""
        active_db = _get_db(request)
        existing = active_db.get_product(product_id)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product with id {product_id} not found.",
            )
        updated = active_db.set_product_enabled(product_id, payload.enabled)
        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product with id {product_id} not found.",
            )
        _record_toggle_history(active_db, existing, updated)
        return updated

    @application.delete("/api/products/{product_id}")
    async def delete_product(product_id: int, request: Request) -> dict[str, Any]:
        """Delete a monitored product by ID."""
        deleted = _get_db(request).delete_product(product_id)
        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product with id {product_id} not found.",
            )
        return {"status": "deleted", "id": product_id}

    @application.post(
        "/api/products/{product_id}/check", response_model=ProductResponse
    )
    async def check_single_product(product_id: int, request: Request) -> dict[str, Any]:
        """Trigger an immediate stock check for a single product."""
        try:
            updated = await _get_monitor(request).check_product_by_id(product_id)
        except ProductPausedError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc
        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product with id {product_id} not found.",
            )
        return updated

    @application.get(
        "/api/products/{name:path}/price-history",
        response_model=list[PriceHistoryEntryResponse],
    )
    async def get_product_price_history(
        name: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        """Return historical price observations for a named product."""
        active_db = _get_db(request)
        if active_db.get_product_by_name(name) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product '{name}' not found.",
            )
        return active_db.get_price_history(name, limit=limit)

    @application.post("/api/check-all", response_model=CheckAllResponse)
    async def check_all_products(request: Request) -> dict[str, Any]:
        """Trigger an immediate stock check for all enabled monitored products."""
        products = await _get_monitor(request).check_all(record_unchanged=True)
        skipped_count = sum(
            1 for p in _get_db(request).list_products() if not p.get("enabled", True)
        )
        in_stock = sum(1 for p in products if p["in_stock"])
        return {
            "checked": len(products),
            "skipped_count": skipped_count,
            "in_stock_count": in_stock,
            "out_of_stock_count": len(products) - in_stock,
            "products": products,
        }

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------

    @application.get("/api/history", response_model=list[HistoryEntryResponse])
    async def get_history(
        request: Request,
        limit: int = Query(default=50, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        """List recent stock check and notification events."""
        return _get_db(request).get_history(limit=limit)

    @application.delete("/api/history")
    async def clear_history(request: Request) -> dict[str, Any]:
        """Clear all history records."""
        deleted = _get_db(request).clear_history()
        return {"status": "cleared", "deleted": deleted}

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    @application.get("/api/settings", response_model=SettingsResponse)
    async def get_settings(request: Request) -> SettingsResponse:
        """Return application settings with Discord token masked."""
        return _build_settings_response(_get_db(request))

    @application.post("/api/settings", response_model=SettingsResponse)
    async def update_settings(
        payload: SettingsUpdateRequest, request: Request
    ) -> SettingsResponse:
        """Update application settings in SQLite."""
        active_db = _get_db(request)
        active_monitor = _get_monitor(request)
        active_discord = _get_discord(request)

        updates: dict[str, str] = {}
        discord_changed = False

        if payload.discord_token is not None:
            existing_token = (active_db.get_setting("discord_token", "") or "").strip()
            cleaned_token = payload.discord_token.strip()
            if cleaned_token != mask_token(existing_token):
                updates["discord_token"] = cleaned_token
                discord_changed = True

        if payload.discord_channel_id is not None:
            updates["discord_channel_id"] = payload.discord_channel_id.strip()
            discord_changed = True

        if payload.check_stock_interval is not None:
            updates["check_stock_interval"] = str(payload.check_stock_interval)

        if payload.notifications_enabled is not None:
            updates["notifications_enabled"] = (
                "true" if payload.notifications_enabled else "false"
            )

        if payload.telegram_bot_token is not None:
            existing_tg = (
                active_db.get_setting("telegram_bot_token", "") or ""
            ).strip()
            cleaned_tg = payload.telegram_bot_token.strip()
            if cleaned_tg != mask_token(existing_tg):
                updates["telegram_bot_token"] = cleaned_tg

        if payload.telegram_chat_id is not None:
            updates["telegram_chat_id"] = payload.telegram_chat_id.strip()

        if payload.telegram_enabled is not None:
            updates["telegram_enabled"] = (
                "true" if payload.telegram_enabled else "false"
            )

        if payload.webhook_url is not None:
            updates["webhook_url"] = payload.webhook_url.strip()

        if payload.webhook_enabled is not None:
            updates["webhook_enabled"] = "true" if payload.webhook_enabled else "false"

        if payload.price_alerts_enabled is not None:
            updates["price_alerts_enabled"] = (
                "true" if payload.price_alerts_enabled else "false"
            )

        if payload.proxy_list is not None:
            updates["proxy_list"] = payload.proxy_list

        if payload.proxy_enabled is not None:
            updates["proxy_enabled"] = "true" if payload.proxy_enabled else "false"

        if payload.domain_rate_limit_delay is not None:
            updates["domain_rate_limit_delay"] = str(payload.domain_rate_limit_delay)

        active_db.update_settings(updates)
        active_monitor.notify_settings_changed()

        if discord_changed and request.app.state.start_background_tasks:
            await active_discord.restart()

        return _build_settings_response(active_db)

    @application.post("/api/settings/test-discord", response_model=TestDiscordResponse)
    async def test_discord(
        request: Request,
        payload: Optional[TestDiscordRequest] = Body(default=None),
    ) -> TestDiscordResponse:
        """Send a test Discord notification using provided or saved credentials."""
        active_db = _get_db(request)
        saved_token = (active_db.get_setting("discord_token", "") or "").strip()
        saved_channel = (active_db.get_setting("discord_channel_id", "") or "").strip()

        token = saved_token
        channel_id = saved_channel

        if payload is not None:
            if payload.discord_token is not None:
                provided_token = payload.discord_token.strip()
                if provided_token and provided_token != mask_token(saved_token):
                    token = provided_token
            if payload.discord_channel_id is not None:
                provided_channel = payload.discord_channel_id.strip()
                if provided_channel:
                    channel_id = provided_channel

        if not token or not channel_id:
            return TestDiscordResponse(
                success=False,
                error="Discord token and channel ID are required.",
            )

        ok, err = await send_discord_rest_message(
            token,
            channel_id,
            "✅ **Stock Checker test notification!** Your Discord alerts are "
            "configured properly.",
        )
        return TestDiscordResponse(success=ok, error=err)

    @application.post("/api/settings/test-telegram", response_model=TestDiscordResponse)
    async def test_telegram(
        request: Request,
        payload: Optional[TestTelegramRequest] = Body(default=None),
    ) -> TestDiscordResponse:
        """Send a test Telegram notification using provided or saved credentials."""
        active_db = _get_db(request)
        saved_token = (active_db.get_setting("telegram_bot_token", "") or "").strip()
        saved_chat_id = (active_db.get_setting("telegram_chat_id", "") or "").strip()

        token = saved_token
        chat_id = saved_chat_id

        if payload is not None:
            if payload.telegram_bot_token is not None:
                provided_token = payload.telegram_bot_token.strip()
                if provided_token and provided_token != mask_token(saved_token):
                    token = provided_token
            if payload.telegram_chat_id is not None:
                provided_chat_id = payload.telegram_chat_id.strip()
                if provided_chat_id:
                    chat_id = provided_chat_id

        if not token or not chat_id:
            return TestDiscordResponse(
                success=False,
                error="Telegram bot token and chat ID are required.",
            )

        ok, err = await send_telegram_notification(
            token,
            chat_id,
            "✅ Stock Checker test notification! Your Telegram alerts are "
            "configured properly.",
        )
        return TestDiscordResponse(success=ok, error=err)

    @application.post("/api/settings/test-webhook", response_model=TestDiscordResponse)
    async def test_webhook(
        request: Request,
        payload: Optional[TestWebhookRequest] = Body(default=None),
    ) -> TestDiscordResponse:
        """Send a test JSON webhook notification using provided or saved URL."""
        active_db = _get_db(request)
        webhook_url = (active_db.get_setting("webhook_url", "") or "").strip()

        if payload is not None and payload.webhook_url is not None:
            provided_url = payload.webhook_url.strip()
            if provided_url:
                webhook_url = provided_url

        if not (
            webhook_url.startswith("http://") or webhook_url.startswith("https://")
        ):
            return TestDiscordResponse(
                success=False,
                error="Valid HTTP/HTTPS webhook URL is required.",
            )

        test_payload = build_webhook_payload(
            event="test",
            product="Stock Checker Test",
            url="https://example.com",
            status="test",
            price=None,
            message=(
                "Stock Checker test notification! Your webhook is configured properly."
            ),
        )
        ok, err = await send_webhook_notification(webhook_url, test_payload)
        return TestDiscordResponse(success=ok, error=err)

    # ------------------------------------------------------------------
    # Static frontend mount (must come after /api/* routes)
    # ------------------------------------------------------------------
    resolved_static_dir = static_dir or STATIC_DIR
    os.makedirs(resolved_static_dir, exist_ok=True)
    application.mount(
        "/",
        StaticFiles(directory=resolved_static_dir, html=True),
        name="static",
    )

    return application


app = create_app()
