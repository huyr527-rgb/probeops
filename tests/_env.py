import atexit
import os
import shutil
import tempfile

TEST_API_KEY = "test-secret-api-key"
TEST_TMP_DIR = tempfile.mkdtemp(prefix="probeops-tests-")
DB_FILE = os.path.join(TEST_TMP_DIR, "probeops-test.sqlite3")

os.environ.setdefault("DATABASE_URL", f"sqlite:///{DB_FILE}")
os.environ.setdefault("REDIS_SENTINEL_HOSTS", "10.255.255.1:26379")
os.environ.setdefault("REDIS_MASTER_NAME", "mymaster")
os.environ.setdefault("API_KEY", TEST_API_KEY)
os.environ.setdefault("ALLOW_PRIVATE_TARGETS", "false")


def _cleanup() -> None:
    try:
        from app.db import engine

        engine.dispose()
    except Exception:
        pass
    shutil.rmtree(TEST_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup)
