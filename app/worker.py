from __future__ import annotations

import asyncio

from app.db import initialize_database
from app.dispatch import dispatch_worker


def main() -> None:
    initialize_database()
    asyncio.run(dispatch_worker())


if __name__ == "__main__":
    main()
