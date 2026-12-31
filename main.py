from __future__ import annotations

import logging
import sys

from dotenv import load_dotenv

from bot import BugConnectorBot
from config import Config


def main() -> None:
    load_dotenv()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    cfg = Config.from_env(require_bot_token=True)
    bot = BugConnectorBot(cfg)
    bot.run()


if __name__ == "__main__":
    main()
