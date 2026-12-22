"""API routes for querying request/response logs.

All endpoints require admin authentication.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AfterValidator

from luthien_proxy.auth import verify_admin_token
from luthien_proxy.dependencies import get_db_pool
from luthien_proxy.settings import client_error_detail
from luthien_proxy.utils.constants import SQL_BIGINT_MAX

from .models import RequestLogDetailResponse, RequestLogListResponse
from .service import get_transaction_logs, list_request_logs

if TYPE_CHECKING:
    from luthien_proxy.utils import db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/request-logs", tags=["request-logs"])


def _convertible_to_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        try:
            value.astimezone(UTC)
        except OverflowError:
            raise ValueError("date is out of range once converted to UTC") from None
    return value


UtcConvertibleDatetime = Annotated[datetime, AfterValidator(_convertible_to_utc)]


def _without_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    return value


NulFreeStr = Annotated[str, AfterValidator(_without_nul)]


@router.get("", response_model=RequestLogListResponse)
async def list_logs(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=SQL_BIGINT_MAX),
    direction: str | None = Query(default=None, pattern="^(inbound|outbound)$"),
    endpoint: NulFreeStr | None = Query(default=None),
    session_id: NulFreeStr | None = Query(default=None),
    user_id: NulFreeStr | None = Query(default=None),
    status: int | None = Query(default=None, ge=100, le=599),
    model: NulFreeStr | None = Query(default=None),
    after: UtcConvertibleDatetime | None = Query(default=None),
    before: UtcConvertibleDatetime | None = Query(default=None),
    search: NulFreeStr | None = Query(default=None),
    _: str = Depends(verify_admin_token),
    db_pool: db.DatabasePool | None = Depends(get_db_pool),
) -> RequestLogListResponse:
    """List request/response logs with optional filters."""
    if not db_pool:
        raise HTTPException(status_code=503, detail="Database not configured")

    try:
        return await list_request_logs(
            db_pool,
            limit=limit,
            offset=offset,
            direction=direction,
            endpoint=endpoint,
            session_id=session_id,
            user_id=user_id,
            status=status,
            model=model,
            after=after,
            before=before,
            search=search,
        )
    except Exception as exc:
        logger.error(f"Failed to list request logs: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=client_error_detail(f"Database error: {exc}"))


@router.get("/{transaction_id}", response_model=RequestLogDetailResponse)
async def get_transaction(
    transaction_id: NulFreeStr,
    _: str = Depends(verify_admin_token),
    db_pool: db.DatabasePool | None = Depends(get_db_pool),
) -> RequestLogDetailResponse:
    """Get all log entries for a single transaction (inbound + outbound)."""
    if not db_pool:
        raise HTTPException(status_code=503, detail="Database not configured")

    try:
        return await get_transaction_logs(db_pool, transaction_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        logger.error(f"Failed to get transaction logs for {transaction_id}: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=client_error_detail(f"Database error: {exc}"))


__all__ = ["router"]
