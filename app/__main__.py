"""Allow running as: python -m app"""

import logging
import os
import sys

if len(sys.argv) > 1 and sys.argv[1] == "mcp-stdio":
    os.environ["CEREBRO_MCP_STDIO"] = "1"

# Initialize logging early
from .logging_config import setup_logging

# Setup logging for CLI/watcher modes
setup_logging()

if len(sys.argv) > 1 and sys.argv[1] == "mcp-stdio":
    logger = logging.getLogger("cerebro")
    logger.info("Launching local MCP stdio bridge")
    sys.argv.pop(1)
    from app.client.mcp.stdio_bridge import main
elif len(sys.argv) > 1 and sys.argv[1] == "telegram":
    # Telegram bot mode
    logger = logging.getLogger("cerebro")
    logger.info("Launching Telegram bot mode")
    sys.argv.pop(1)
    from app.client.telegram.telegram_bot_client import main
elif len(sys.argv) > 1 and sys.argv[1] == "watch":
    logger = logging.getLogger("cerebro")
    logger.info("Launching watcher mode")
    sys.argv.pop(1)
    import time
    from app.service.obsidian_service import ObsidianService
    from app.client.watcher.observer import VaultObserver

    def main():
        service = ObsidianService()
        observer = VaultObserver(
            on_created_callback=service.handle_note_created,
            on_modified_callback=service.handle_note_modified,
            on_deleted_callback=service.handle_note_deleted,
            on_moved_callback=service.handle_note_moved,
        )
        service.start_ingestion_worker()
        try:
            observer.start()
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            observer.stop()
            service.stop_ingestion_worker()
else:
    # Default: API mode (used by Docker container)
    logger = logging.getLogger("cerebro")
    logger.info("Launching API mode")
    from .main import main

main()
