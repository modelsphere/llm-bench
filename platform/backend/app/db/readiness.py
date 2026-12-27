"""Database prerequisites shared by API readiness and submission admission."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def submission_schema_ready(session: AsyncSession) -> bool:
    """Check the deployed schema, including databases initialized via create_all."""
    return bool(await session.scalar(text("""
        SELECT count(*) = 2 AND EXISTS (
            SELECT FROM pg_index
            WHERE indrelid = to_regclass('submissions')
              AND indexrelid = to_regclass('uq_submissions_user_key')
              AND indisunique AND indisvalid AND indisready
        )
        FROM pg_attribute
        WHERE attrelid = to_regclass('submissions') AND NOT attisdropped
          AND attname IN ('idempotency_key_digest', 'idempotency_request_mac')
    """)))
