# Runtime entry point. Load the application container and start the Telegram adapter.

from __future__ import annotations

import logging

from nerdush.bootstrap import build_container
from nerdush.config import load_settings
from nerdush.logging_config import configure_logging
from nerdush.telegram.app import build_telegram_application


# Run the command-line entry point for this module.
def main() -> None:
    settings = load_settings()
    configure_logging(settings.logging.level, topology2=settings.logging.topology2)
    container = build_container(settings)
    application = build_telegram_application(container)
    logging.getLogger(__name__).info("Starting Nerdush AI")
    application.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
