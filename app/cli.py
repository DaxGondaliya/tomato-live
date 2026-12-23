from __future__ import annotations

import argparse
from getpass import getpass
import re
import time
import uuid

from app.auth import hash_password
from app.db import connect, initialize_database, transaction


def main() -> None:
    parser = argparse.ArgumentParser(description="Tomato Live administration tools")
    subparsers = parser.add_subparsers(dest="command", required=True)
    create_admin = subparsers.add_parser("create-admin", help="Create an administrator login")
    create_admin.add_argument("email")
    create_user = subparsers.add_parser("create-user", help="Create a production actor login")
    create_user.add_argument("role", choices=("customer", "restaurant", "rider"))
    create_user.add_argument("email")
    create_user.add_argument("--capacity", type=int, default=1)
    create_user.add_argument("--lat", type=float)
    create_user.add_argument("--lng", type=float)
    args = parser.parse_args()

    if args.command in {"create-admin", "create-user"}:
        if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", args.email) is None:
            parser.error("Provide a valid email address.")
        password = getpass("Account password (minimum 12 characters): ")
        confirmation = getpass("Confirm password: ")
        if len(password) < 12:
            parser.error("The password must contain at least 12 characters.")
        if password != confirmation:
            parser.error("The passwords do not match.")
        role = "admin" if args.command == "create-admin" else args.role
        capacity = 1 if role != "rider" else args.capacity
        if capacity < 1 or capacity > 100:
            parser.error("Rider capacity must be between 1 and 100.")
        if (args.command == "create-user") and ((args.lat is None) != (args.lng is None)):
            parser.error("--lat and --lng must be provided together.")
        if args.command == "create-user" and args.role == "restaurant" and args.lat is None:
            parser.error("Restaurant accounts require --lat and --lng for rider dispatch.")
        if args.lat is not None and not -90 <= args.lat <= 90:
            parser.error("--lat must be between -90 and 90.")
        if args.lng is not None and not -180 <= args.lng <= 180:
            parser.error("--lng must be between -180 and 180.")
        initialize_database()
        connection = connect()
        try:
            with transaction(connection):
                connection.execute(
                    """INSERT INTO users
                       (id, role, capacity, lat, lng, email, password_hash, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(uuid.uuid4()),
                        role,
                        capacity,
                        getattr(args, "lat", None),
                        getattr(args, "lng", None),
                        args.email.lower(),
                        hash_password(password),
                        time.time(),
                    ),
                )
        finally:
            connection.close()
        print(f"Created {role} account for {args.email.lower()}.")


if __name__ == "__main__":
    main()
