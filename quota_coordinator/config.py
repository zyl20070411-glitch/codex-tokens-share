from dataclasses import dataclass
import os


@dataclass(frozen=True)
class Settings:
    database_path: str = os.getenv("QC_DATABASE_PATH", "quota_coordinator.sqlite3")
    lease_seconds: int = int(os.getenv("QC_LEASE_SECONDS", "120"))
    worker_stale_seconds: int = int(os.getenv("QC_WORKER_STALE_SECONDS", "30"))
