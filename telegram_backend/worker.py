"""Run scheduled support maintenance without a Telegram token."""

import logging
import time

from sqlalchemy.exc import SQLAlchemyError

from telegram_backend.main import database_engine
from telegram_backend.support import SupportStore

logger = logging.getLogger(__name__)


def main():
    logging.basicConfig(level=logging.INFO)
    engine = database_engine()
    store = SupportStore(engine)
    try:
        while True:
            try:
                if not store.ready():
                    raise SystemExit("Support maintenance requires revision 0005.")
                closed = store.maintain()
                if closed:
                    logger.info("Closed %s inactive support tickets", closed)
            except SQLAlchemyError:
                logger.exception("Support maintenance database operation failed")
            time.sleep(60)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
