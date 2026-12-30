"""The program's log: the one logger every part writes to, and the rotating file it goes into."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from .paths import AppPaths

LOG = logging.getLogger("live_recorder")


def setup_logging(paths: AppPaths) -> None:
    paths.log_dir.mkdir(parents=True, exist_ok=True)
    LOG.setLevel(logging.DEBUG)
    LOG.handlers.clear()
    handler = RotatingFileHandler(paths.log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s.%(msecs)03d | %(levelname)-8s | %(threadName)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    LOG.addHandler(handler)
    # Telethon's connect/reconnect events are the only trace when Telegram stops answering.
    telethon_log = logging.getLogger("telethon")
    telethon_log.handlers.clear()
    telethon_log.addHandler(handler)
    telethon_log.setLevel(logging.INFO)
    LOG.info("=" * 80)
    LOG.info("Live Recorder starting")
    LOG.info("ROOT=%s", paths.root)
    LOG.info("OUTPUT_ROOT=%s", paths.output_root)
