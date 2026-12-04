# Stock Checker v0.5.0 Release Notes

## Overview

Stock Checker `v0.5.0` introduces **Per-Product Pause & Enable/Disable Stock Monitoring** across the Web Dashboard, REST API, SQLite persistence layer, background stock-checking engine, and Discord bot commands—allowing users to temporarily pause individual products without deleting them or losing price and activity history.

## Highlights & Enhancements

### Web Dashboard Pause & Resume Experience (`static/`)
- **One-Click Product Card Toggle**: Every product card now features an inline enable/pause toggle switch (`Monitoring` / `Paused`) for instant pausing and resuming without opening a modal.
- **Add / Edit Modal Controls**: Added a `Monitoring Enabled` toggle to the Add / Edit Product modal so products can be created in a paused state or updated while editing.
- **Paused Dashboard State & Filtering**: Added a dedicated `Paused` summary stat card, a `Paused` status filter pill, dimmed paused card styling with a `Paused` badge and notice banner, and automatic disabling of the `Check Now` button on paused items.
- **Smart Header & Bulk Check Feedback**: The header live status pill transitions to `Paused` and `Check All Now` disables automatically when all monitored products are paused; `Check All` toast notifications explicitly report any skipped paused items.
- **Activity Log Auditing**: Added distinct `Paused` and `Resumed` status badges in the Activity Log when product monitoring states change.

### Backend API, Stock Checker & SQLite Persistence (`api.py`, `stock_checker.py`, `database.py`, `product_manager.py`)
- **Backwards-Compatible Schema Migration**: Added a persistent `enabled` column (`INTEGER NOT NULL DEFAULT 1`) to the SQLite `products` table with automatic `ALTER TABLE` migration for existing databases and legacy `products.json` import support.
- **Dedicated Toggle & CRUD Support**: Added `PATCH /api/products/{id}/enabled` alongside `enabled` support in `POST /api/products` and `PUT /api/products/{id}` with transition-only Activity Log auditing.
- **Zero-Fetch Enforcement on Paused Products**: Paused products are skipped completely by the background polling loop and `POST /api/check-all` (reporting `skipped_count`), while single-item manual checks (`POST /api/products/{id}/check`) return `409 Conflict` without performing any HTTP request, rate-limit wait, or notification dispatch.
- **Active-Product Status Metrics**: `GET /api/status` now reports `paused_count` and scopes `in_stock_count` and `out_of_stock_count` to active (enabled) products.

### Discord Bot Command Parity (`bot_commands.py`, `discord_client.py`)
- **Slash Commands for Pause & Resume**: Added `/pause_product` and `/resume_product` Discord slash commands with transition-aware feedback and Activity Log recording.
- **Product Listing Indicator**: Updated `/list_products` to clearly display `(Paused)` next to paused products.

## Reliability & Fixes

- **Expanded Automated Test Suite (`test_main.py`)**: Expanded cross-tier test coverage to **49 passing tests**, covering SQLite `enabled` migrations, API pause/resume lifecycle, zero-fetch enforcement on paused checks, resume restoration, Discord slash commands, and frontend DOM/API contracts.
- **Cross-Tier Contract Audit & JS Syntax**: Verified full alignment across backend API routes (10 route calls) and frontend DOM element IDs (103 IDs) with 0 errors, plus clean JavaScript syntax verification (`node --check static/app.js`).
- **Linting & Formatting**: Verified clean `uv run ruff check .` and `uv run ruff format --check .`.

## Deployment Instructions

1. **Pull or clone the repository** and navigate to the project root.
2. **Start or rebuild the stack with Docker Compose**:
   ```bash
   docker compose up -d --build
   ```
3. **Access the Web UI**: Open `http://localhost:8000` in your browser.
4. **Verify container health**:
   ```bash
   curl -f http://localhost:8000/api/health
   ```
   Expected response: `{"status":"ok","version":"0.5.0"}`.
