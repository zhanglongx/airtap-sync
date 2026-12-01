import logging
from pathlib import Path

from airtap_sync.core.log import LOG_FILE_NAME, LOGGER_NAME, setup_logging


def test_setup_is_idempotent_and_writes_file(tmp_path: Path) -> None:
    setup_logging(log_dir=tmp_path)
    setup_logging(log_dir=tmp_path)
    logger = logging.getLogger(LOGGER_NAME)
    assert len(logger.handlers) == 2  # console + file, not duplicated

    logging.getLogger("airtap_sync.test").info("你好 hello")
    for handler in logger.handlers:
        handler.flush()
    assert "你好 hello" in (tmp_path / LOG_FILE_NAME).read_text(encoding="utf-8")

    setup_logging()  # leaves the log file closed for tmp_path cleanup
    assert len(logger.handlers) == 1
