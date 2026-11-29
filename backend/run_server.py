from __future__ import annotations

import argparse
import logging
import os

import uvicorn

from app.config import migrate_database_filename, migrate_legacy_data_root, settings
from app.diagnostics.logging import configure_logging

migrate_legacy_data_root(settings.data_root)
migrate_database_filename(settings.data_root)
settings.ensure_directories()
configure_logging(settings)
try:
    from app.main import app
    # 托管模式由私有层启用；公开版不设置该变量，也不会加载这些模块。
    if os.environ.get('MUMU_HOSTED_MODE'):
        from app.hosted_guard import install as install_guard
        from app.main import database, ensure_account_idle, preview_manager, attendance_service
        install_guard(app)

        def idle_guard():
            for account in database.list_accounts():
                ensure_account_idle(account['id'])

        @app.get('/api/hosted/idle')
        async def hosted_idle():
            idle_guard()
            for account in database.list_accounts():
                if await preview_manager.is_interactive(account['id']):
                    from fastapi import HTTPException
                    raise HTTPException(409, '请先关闭账号浏览器')
            return {'ok': True}

        @app.post('/api/hosted/stop-active')
        async def hosted_stop_active():
            from app.main import shutdown_running_jobs, event_hub, learning_service, close_preserved_sessions
            await shutdown_running_jobs(database, event_hub)
            await learning_service.shutdown()
            await attendance_service.shutdown()
            await close_preserved_sessions()
            await preview_manager.close()
            return {'ok': True}

        if os.environ['MUMU_HOSTED_MODE'] == 'signed-in':
            from app.hosted_bridge import install as install_bridge
            install_bridge(app, database, settings, idle_guard, attendance_service)
            attendance_service.hosted_execution_reserve = app.state.hosted_execution_reserve
except Exception:
    logging.getLogger("mumu.startup").exception("Backend initialization failed")
    raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8877)
    args = parser.parse_args()
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="info",
        log_config=None,
    )


if __name__ == "__main__":
    main()
