import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str = os.environ.get(
        "DATABASE_URL", "postgresql://ledger:ledger@localhost:5433/ledger"
    )
    replica: str = os.environ.get("REPLICA_NAME", "local")
    # All stores are assumed to share one time zone (per-store zones: next week).
    store_tz: str = os.environ.get("STORE_TZ", "Asia/Kolkata")
    close_poll_seconds: float = float(os.environ.get("CLOSE_POLL_SECONDS", "5"))
    # Offline gift-card rule: one store may approve at most this much per card per outage.
    offline_card_limit_minor: int = int(os.environ.get("OFFLINE_CARD_LIMIT_MINOR", "2500"))
    # Assumed max number of stores that redeem the same card during one outage.
    max_offline_stores_per_card: int = int(os.environ.get("MAX_OFFLINE_STORES_PER_CARD", "2"))
    max_batch_size: int = int(os.environ.get("MAX_BATCH_SIZE", "1000"))
    allow_admin: bool = os.environ.get("ALLOW_ADMIN", "0") == "1"
    pool_size: int = int(os.environ.get("DB_POOL_SIZE", "10"))


settings = Settings()
