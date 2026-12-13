"""File-backed SQLite for the finance separate-connection concurrency tests."""
import os
import tempfile
from .test_settings import *  # noqa: F403

DATABASES["default"]["TEST"] = {  # noqa: F405
    "NAME": os.path.join(tempfile.gettempdir(), f"carrots-finance-tests-{os.getpid()}.sqlite3"),
}
DATABASES["default"]["OPTIONS"] = {"timeout": 2}  # noqa: F405
