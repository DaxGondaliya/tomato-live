from __future__ import annotations

import asyncio

from app.config import database_path
from app.db import initialize_database
from app.dispatch import dispatch_worker


def main() -> None:
    initialize_database(database_path())
    asyncio.run(dispatch_worker())


if __name__ == "__main__":
    main()
