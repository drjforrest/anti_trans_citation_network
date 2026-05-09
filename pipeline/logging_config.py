"""Structured logging via loguru. One JSONL line per pipeline event."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from loguru import logger

from pipeline.config import PROCESSED_DIR

_CONFIGURED = False
LOG_PATH = PROCESSED_DIR / "pipeline_log.jsonl"


def setup_logging(log_path: Path | None = None) -> Path:
    """Configure loguru sinks. Idempotent."""
    global _CONFIGURED
    target = log_path or LOG_PATH
    target.parent.mkdir(parents=True, exist_ok=True)

    if _CONFIGURED:
        return target

    logger.remove()
    logger.add(
        sys.stderr,
        level="INFO",
        format="<green>{time:HH:mm:ss}</green> | <level>{level: <8}</level> | {message}",
    )
    logger.add(
        target,
        level="DEBUG",
        serialize=True,  # JSONL
        enqueue=True,
        backtrace=False,
        diagnose=False,
    )
    _CONFIGURED = True
    return target


def event(stage: str, event_type: str, message: str, **fields: Any) -> None:
    """Emit a structured event. Use this rather than calling logger.* directly
    when an event needs the standardised stage/event_type/doc_id schema."""
    payload = {"stage": stage, "event_type": event_type, **fields}
    if event_type == "error":
        logger.bind(**payload).error(message)
    elif event_type == "warning":
        logger.bind(**payload).warning(message)
    else:
        logger.bind(**payload).info(message)
