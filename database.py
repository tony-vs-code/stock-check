"""SQLite database persistence layer for UB Stock Bot."""

import json
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

logger = logging.getLogger(__name__)


class DuplicateProductError(ValueError):
    """Raised when attempting to create or rename a product to a duplicate name."""


def utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_db_path(db_path: Optional[str] = None) -> str:
    """Resolve the SQLite database path from explicit argument or environment."""
    if db_path:
        return db_path
    env_db_path = os.getenv("DB_PATH", "").strip()
    if env_db_path:
        return env_db_path
    data_dir = os.getenv("DATA_DIR", "data").strip() or "data"
    return os.path.join(data_dir, "ubstock.db")


def _resolve_products_file(products_file: Optional[str] = None) -> str:
    """Resolve the legacy products.json path for migration."""
    if products_file:
        return products_file
    data_dir = os.getenv("DATA_DIR", "data").strip() or "data"
    return os.path.join(data_dir, "products.json")


class Database:
    """Thread-safe SQLite database manager for settings, products, and history."""

    DEFAULT_SETTINGS: dict[str, str] = {
        "check_stock_interval": "15",
        "notifications_enabled": "true",
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "telegram_enabled": "false",
        "webhook_url": "",
        "webhook_enabled": "false",
        "price_alerts_enabled": "true",
        "proxy_list": "",
        "proxy_enabled": "false",
        "domain_rate_limit_delay": "1.0",
    }

    def __init__(
        self,
        db_path: Optional[str] = None,
        products_file: Optional[str] = None,
    ) -> None:
        self.db_path = _resolve_db_path(db_path)
        self.products_file = _resolve_products_file(products_file)
        self._lock = threading.RLock()
        self.init_db()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a locked SQLite connection with automatic commit/rollback."""
        with self._lock:
            conn = sqlite3.connect(
                self.db_path,
                timeout=30.0,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    _PRODUCT_COLUMNS = (
        "id, name, url, selector, strategy, strategy_details, in_stock, enabled, "
        "current_price, currency, previous_price, "
        "last_checked, last_status_change, last_error, created_at"
    )

    def init_db(self) -> None:
        """Create schema tables, seed defaults, and migrate products.json if needed."""
        parent_dir = os.path.dirname(os.path.abspath(self.db_path))
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            self._init_tables(conn)
            self._seed_settings(conn)
            self._migrate_products_json(conn)

    def _init_tables(self, conn: sqlite3.Connection) -> None:
        """Create core tables and apply backwards-compatible column migrations."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                url TEXT NOT NULL,
                selector TEXT NOT NULL DEFAULT '',
                strategy TEXT DEFAULT 'auto',
                strategy_details TEXT,
                in_stock INTEGER DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                current_price REAL,
                currency TEXT DEFAULT 'USD',
                previous_price REAL,
                last_checked TIMESTAMP,
                last_status_change TIMESTAMP,
                last_error TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # Backwards-compatible migration for existing databases
        existing_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(products)").fetchall()
        }
        if "strategy" not in existing_columns:
            conn.execute("ALTER TABLE products ADD COLUMN strategy TEXT DEFAULT 'auto'")
        if "strategy_details" not in existing_columns:
            conn.execute("ALTER TABLE products ADD COLUMN strategy_details TEXT")
        if "current_price" not in existing_columns:
            conn.execute("ALTER TABLE products ADD COLUMN current_price REAL")
        if "currency" not in existing_columns:
            conn.execute("ALTER TABLE products ADD COLUMN currency TEXT DEFAULT 'USD'")
        if "previous_price" not in existing_columns:
            conn.execute("ALTER TABLE products ADD COLUMN previous_price REAL")
        if "enabled" not in existing_columns:
            conn.execute(
                "ALTER TABLE products ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1"
            )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER,
                product_name TEXT,
                status TEXT,
                notification_sent INTEGER DEFAULT 0,
                message TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER,
                product_name TEXT,
                price REAL,
                currency TEXT,
                recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

    def _seed_settings(self, conn: sqlite3.Connection) -> None:
        """Seed default settings and optional environment variables if absent."""
        now = utc_now_iso()
        existing = {
            row["key"] for row in conn.execute("SELECT key FROM settings").fetchall()
        }

        defaults = dict(self.DEFAULT_SETTINGS)
        env_interval = os.getenv("CHECK_STOCK_INTERVAL", "").strip()
        if env_interval.isdigit() and int(env_interval) > 0:
            defaults["check_stock_interval"] = env_interval

        for key, value in defaults.items():
            if key not in existing:
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (key, value, now),
                )

        env_token = os.getenv("DISCORD_TOKEN", "").strip()
        if env_token and "discord_token" not in existing:
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                ("discord_token", env_token, now),
            )

        env_channel = os.getenv("DISCORD_CHANNEL_ID", "").strip()
        if env_channel and "discord_channel_id" not in existing:
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                ("discord_channel_id", env_channel, now),
            )

    def _migrate_products_json(self, conn: sqlite3.Connection) -> None:
        """Import products from legacy products.json if the products table is empty."""
        count = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        if count > 0 or not os.path.exists(self.products_file):
            return

        try:
            with open(self.products_file, "r", encoding="utf-8") as f:
                content = f.read().strip()
            if not content:
                return
            items = json.loads(content)
            if not isinstance(items, list):
                return
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "Could not migrate %s into SQLite: %s", self.products_file, exc
            )
            return

        now = utc_now_iso()
        imported = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            url = str(item.get("url", "")).strip()
            selector = str(item.get("selector", "")).strip()
            strategy = str(item.get("strategy", "auto") or "auto").strip()
            raw_enabled = item.get("enabled", True)
            enabled = int(bool(True if raw_enabled is None else raw_enabled))
            if not (name and url):
                continue
            conn.execute(
                """
                INSERT OR IGNORE INTO products
                    (name, url, selector, strategy, in_stock, enabled, created_at)
                VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                (name, url, selector, strategy, enabled, now),
            )
            imported += 1

        if imported:
            logger.info(
                "Migrated %d product(s) from %s into SQLite",
                imported,
                self.products_file,
            )

    # ------------------------------------------------------------------
    # Settings operations
    # ------------------------------------------------------------------

    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """Get a single setting value by key."""
        with self._connection() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row is not None else default

    def set_setting(self, key: str, value: str) -> None:
        """Insert or update a single setting."""
        now = utc_now_iso()
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now),
            )

    def update_settings(self, updates: dict[str, str]) -> None:
        """Update multiple settings atomically."""
        if not updates:
            return
        now = utc_now_iso()
        with self._connection() as conn:
            for key, value in updates.items():
                conn.execute(
                    """
                    INSERT INTO settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, value, now),
                )

    def get_all_settings(self) -> dict[str, str]:
        """Return all settings as a dictionary."""
        with self._connection() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            return {row["key"]: row["value"] for row in rows}

    # ------------------------------------------------------------------
    # Product operations
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_product(row: sqlite3.Row) -> dict[str, Any]:
        """Convert a SQLite product row into a serializable dictionary."""
        return {
            "id": row["id"],
            "name": row["name"],
            "url": row["url"],
            "selector": row["selector"],
            "strategy": row["strategy"] or "auto",
            "strategy_details": row["strategy_details"],
            "in_stock": bool(row["in_stock"]),
            "enabled": bool(row["enabled"]) if row["enabled"] is not None else True,
            "current_price": row["current_price"],
            "currency": row["currency"] or "USD",
            "previous_price": row["previous_price"],
            "last_checked": row["last_checked"],
            "last_status_change": row["last_status_change"],
            "last_error": row["last_error"],
            "created_at": row["created_at"],
        }

    def list_products(self) -> list[dict[str, Any]]:
        """List all monitored products ordered by ID."""
        with self._connection() as conn:
            rows = conn.execute(
                f"""
                SELECT {self._PRODUCT_COLUMNS}
                FROM products
                ORDER BY id ASC
                """
            ).fetchall()
            return [self._row_to_product(row) for row in rows]

    def list_enabled_products(self) -> list[dict[str, Any]]:
        """List enabled monitored products ordered by ID."""
        with self._connection() as conn:
            rows = conn.execute(
                f"""
                SELECT {self._PRODUCT_COLUMNS}
                FROM products
                WHERE enabled = 1
                ORDER BY id ASC
                """
            ).fetchall()
            return [self._row_to_product(row) for row in rows]

    def get_products(self) -> list[dict[str, Any]]:
        """Alias for list_products()."""
        return self.list_products()

    def get_product(self, product_id: int) -> Optional[dict[str, Any]]:
        """Fetch a single product by ID."""
        with self._connection() as conn:
            row = conn.execute(
                f"""
                SELECT {self._PRODUCT_COLUMNS}
                FROM products
                WHERE id = ?
                """,
                (product_id,),
            ).fetchone()
            return self._row_to_product(row) if row is not None else None

    def get_product_by_name(self, name: str) -> Optional[dict[str, Any]]:
        """Fetch a single product by unique name."""
        with self._connection() as conn:
            row = conn.execute(
                f"""
                SELECT {self._PRODUCT_COLUMNS}
                FROM products
                WHERE name = ?
                """,
                (name,),
            ).fetchone()
            return self._row_to_product(row) if row is not None else None

    def create_product(
        self,
        name: str,
        url: str,
        selector: str = "",
        strategy: str = "auto",
        strategy_details: Optional[str] = None,
        current_price: Optional[float] = None,
        currency: str = "USD",
        previous_price: Optional[float] = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        """Create a new product and return its full record."""
        now = utc_now_iso()
        clean_strategy = (strategy or "auto").strip().lower()
        clean_currency = (currency or "USD").strip().upper() or "USD"
        enabled_int = int(bool(enabled))
        with self._connection() as conn:
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO products
                        (name, url, selector, strategy, strategy_details,
                         in_stock, enabled, current_price, currency, previous_price,
                         created_at)
                    VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                    """,
                    (
                        name,
                        url,
                        selector,
                        clean_strategy,
                        strategy_details,
                        enabled_int,
                        current_price,
                        clean_currency,
                        previous_price,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateProductError(
                    f"Product '{name}' already exists."
                ) from exc

            product_id = cursor.lastrowid
            row = conn.execute(
                f"""
                SELECT {self._PRODUCT_COLUMNS}
                FROM products
                WHERE id = ?
                """,
                (product_id,),
            ).fetchone()
            return self._row_to_product(row)

    def add_product(
        self,
        name: str,
        url: str,
        selector: str = "",
        strategy: str = "auto",
        strategy_details: Optional[str] = None,
        current_price: Optional[float] = None,
        currency: str = "USD",
        previous_price: Optional[float] = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        """Alias for create_product()."""
        return self.create_product(
            name=name,
            url=url,
            selector=selector,
            strategy=strategy,
            strategy_details=strategy_details,
            current_price=current_price,
            currency=currency,
            previous_price=previous_price,
            enabled=enabled,
        )

    def update_product(
        self,
        product_id: int,
        name: Optional[str] = None,
        url: Optional[str] = None,
        selector: Optional[str] = None,
        strategy: Optional[str] = None,
        strategy_details: Optional[str] = None,
        current_price: Optional[float] = None,
        currency: Optional[str] = None,
        previous_price: Optional[float] = None,
        enabled: Optional[bool] = None,
    ) -> Optional[dict[str, Any]]:
        """Update an existing product's fields and return the updated record."""
        with self._connection() as conn:
            existing = conn.execute(
                f"""
                SELECT {self._PRODUCT_COLUMNS}
                FROM products
                WHERE id = ?
                """,
                (product_id,),
            ).fetchone()
            if existing is None:
                return None

            new_name = name if name is not None else existing["name"]
            new_url = url if url is not None else existing["url"]
            new_selector = selector if selector is not None else existing["selector"]
            new_strategy = (
                strategy.strip().lower()
                if strategy is not None
                else (existing["strategy"] or "auto")
            )
            new_strategy_details = (
                strategy_details
                if strategy_details is not None
                else existing["strategy_details"]
            )
            new_current_price = (
                current_price
                if current_price is not None
                else existing["current_price"]
            )
            new_currency = (
                (currency.strip().upper() or "USD")
                if currency is not None
                else (existing["currency"] or "USD")
            )
            new_previous_price = (
                previous_price
                if previous_price is not None
                else existing["previous_price"]
            )
            new_enabled = (
                int(bool(enabled))
                if enabled is not None
                else (
                    1 if existing["enabled"] is None else int(bool(existing["enabled"]))
                )
            )

            try:
                conn.execute(
                    """
                    UPDATE products
                    SET name = ?, url = ?, selector = ?,
                        strategy = ?, strategy_details = ?,
                        current_price = ?, currency = ?, previous_price = ?,
                        enabled = ?
                    WHERE id = ?
                    """,
                    (
                        new_name,
                        new_url,
                        new_selector,
                        new_strategy,
                        new_strategy_details,
                        new_current_price,
                        new_currency,
                        new_previous_price,
                        new_enabled,
                        product_id,
                    ),
                )
                if new_name != existing["name"]:
                    conn.execute(
                        "UPDATE price_history SET product_name = ? "
                        "WHERE product_id = ?",
                        (new_name, product_id),
                    )
            except sqlite3.IntegrityError as exc:
                raise DuplicateProductError(
                    f"Product '{new_name}' already exists."
                ) from exc

            updated = conn.execute(
                f"""
                SELECT {self._PRODUCT_COLUMNS}
                FROM products
                WHERE id = ?
                """,
                (product_id,),
            ).fetchone()
            return self._row_to_product(updated)

    def set_product_enabled(
        self, product_id: int, enabled: bool
    ) -> Optional[dict[str, Any]]:
        """Enable or disable monitoring for a product by ID."""
        return self.update_product(product_id=product_id, enabled=bool(enabled))

    def delete_product(self, product_id: int) -> bool:
        """Delete a product by ID. Returns True if a row was removed."""
        with self._connection() as conn:
            cursor = conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
            return cursor.rowcount > 0

    def delete_product_by_name(self, name: str) -> bool:
        """Delete a product by name. Returns True if a row was removed."""
        with self._connection() as conn:
            cursor = conn.execute("DELETE FROM products WHERE name = ?", (name,))
            return cursor.rowcount > 0

    def update_product_check_result(
        self,
        product_id: int,
        in_stock: Optional[bool],
        error: Optional[str],
        checked_at: Optional[str] = None,
        status_changed: bool = False,
        strategy_details: Optional[str] = None,
        current_price: Optional[float] = None,
        currency: Optional[str] = None,
        previous_price: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Update stock check metadata for a product after a check attempt."""
        timestamp = checked_at or utc_now_iso()
        with self._connection() as conn:
            existing = conn.execute(
                """
                SELECT id, in_stock, last_status_change, strategy_details,
                       current_price, currency, previous_price
                FROM products
                WHERE id = ?
                """,
                (product_id,),
            ).fetchone()
            if existing is None:
                return None

            stock_val = existing["in_stock"] if in_stock is None else int(in_stock)
            change_ts = timestamp if status_changed else existing["last_status_change"]
            details_val = (
                strategy_details
                if strategy_details is not None
                else existing["strategy_details"]
            )

            existing_price = existing["current_price"]
            if current_price is not None:
                new_price = current_price
                if previous_price is not None:
                    new_prev_price = previous_price
                elif existing_price is not None and current_price != existing_price:
                    new_prev_price = existing_price
                else:
                    new_prev_price = existing["previous_price"]
            else:
                new_price = existing_price
                new_prev_price = (
                    previous_price
                    if previous_price is not None
                    else existing["previous_price"]
                )

            new_currency = (
                (currency.strip().upper() or "USD")
                if currency is not None
                else (existing["currency"] or "USD")
            )

            conn.execute(
                """
                UPDATE products
                SET in_stock = ?,
                    last_checked = ?,
                    last_status_change = ?,
                    last_error = ?,
                    strategy_details = ?,
                    current_price = ?,
                    currency = ?,
                    previous_price = ?
                WHERE id = ?
                """,
                (
                    stock_val,
                    timestamp,
                    change_ts,
                    error,
                    details_val,
                    new_price,
                    new_currency,
                    new_prev_price,
                    product_id,
                ),
            )
            row = conn.execute(
                f"""
                SELECT {self._PRODUCT_COLUMNS}
                FROM products
                WHERE id = ?
                """,
                (product_id,),
            ).fetchone()
            return self._row_to_product(row)

    # ------------------------------------------------------------------
    # Price history operations
    # ------------------------------------------------------------------

    def record_price(
        self,
        product_id: int,
        product_name: str,
        price: float,
        currency: str = "USD",
    ) -> None:
        """Record a price observation in the price_history table."""
        now = utc_now_iso()
        clean_currency = (currency or "USD").strip().upper() or "USD"
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO price_history
                    (product_id, product_name, price, currency, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (product_id, product_name, float(price), clean_currency, now),
            )

    def get_price_history(
        self, product_name: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Return recent price history entries for a product ordered newest first."""
        safe_limit = max(1, min(limit, 500))
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT id, product_id, product_name, price, currency, recorded_at
                FROM price_history
                WHERE product_name = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (product_name, safe_limit),
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "product_id": row["product_id"],
                    "product_name": row["product_name"],
                    "price": row["price"],
                    "currency": row["currency"] or "USD",
                    "recorded_at": row["recorded_at"],
                }
                for row in rows
            ]

    # ------------------------------------------------------------------
    # History operations
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_history(row: sqlite3.Row) -> dict[str, Any]:
        """Convert a SQLite history row into a serializable dictionary."""
        return {
            "id": row["id"],
            "product_id": row["product_id"],
            "product_name": row["product_name"],
            "status": row["status"],
            "notification_sent": bool(row["notification_sent"]),
            "message": row["message"],
            "created_at": row["created_at"],
        }

    def add_history(
        self,
        product_id: Optional[int],
        product_name: str,
        status: str,
        notification_sent: bool = False,
        message: str = "",
    ) -> dict[str, Any]:
        """Insert a history event and return the created record."""
        now = utc_now_iso()
        with self._connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO history
                    (product_id, product_name, status, notification_sent, message,
                     created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    product_id,
                    product_name,
                    status,
                    int(notification_sent),
                    message,
                    now,
                ),
            )
            row = conn.execute(
                """
                SELECT id, product_id, product_name, status, notification_sent,
                       message, created_at
                FROM history
                WHERE id = ?
                """,
                (cursor.lastrowid,),
            ).fetchone()
            return self._row_to_history(row)

    def get_history(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return recent history events ordered newest first."""
        safe_limit = max(1, min(limit, 500))
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT id, product_id, product_name, status, notification_sent,
                       message, created_at
                FROM history
                ORDER BY id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
            return [self._row_to_history(row) for row in rows]

    def clear_history(self) -> int:
        """Delete all history records and return the number of deleted rows."""
        with self._connection() as conn:
            cursor = conn.execute("DELETE FROM history")
            return cursor.rowcount
