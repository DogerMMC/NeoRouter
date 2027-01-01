"""Provision an authenticated, models-list-only key during offline bootstrap."""

import re
from os import environ

from sqlalchemy import select

from app.config import get_settings
from app.container import build_container
from app.models import GatewayKey
from app.security import hash_secret

def main() -> None:
    raw = environ.get("NEOROUTER_BOOTSTRAP_SMOKE_KEY")
    if not raw:
        return
    if not re.fullmatch(r"nr_[a-zA-Z0-9_-]{43}", raw):
        raise ValueError("Invalid bootstrap smoke Key format; expected nr_ plus 43 URL-safe random characters")
    container = build_container(get_settings())
    try:
        with container.session_factory() as session:
            if not session.scalar(select(GatewayKey.id).where(GatewayKey.key_hash == hash_secret(raw))):
                session.add(GatewayKey(name="deployment-smoke", key_prefix=raw[:11], key_hash=hash_secret(raw), status="active",
                                       allowed_models=[], allowed_ips=["127.0.0.1"], max_concurrency=1, rpm=5))
                session.commit()
    finally:
        container.dispose()


if __name__ == "__main__":
    main()
