"""Wait for the schema Job without applying any migrations from application pods."""
import os
import time

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

expected = set(ScriptDirectory.from_config(Config("alembic.ini")).get_heads())
engine = create_engine(os.environ["DATABASE_URL_SYNC"], connect_args={"connect_timeout": 5})
deadline = time.monotonic() + 600
while time.monotonic() < deadline:
    try:
        with engine.connect() as connection:
            current = MigrationContext.configure(connection).get_current_heads()
            if expected and set(current) == expected:
                break
    except OperationalError:
        pass  # PostgreSQL may still be starting.
    time.sleep(2)
else:
    raise SystemExit("Timed out waiting for the database schema. Check the schema Job.")
