from datetime import datetime

from app.core.time import NAIROBI_TZ
from app.db.session import get_db


def get_now() -> datetime:
    return datetime.now(NAIROBI_TZ)


__all__ = ["get_db", "get_now"]
