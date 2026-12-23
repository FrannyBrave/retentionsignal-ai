"""Post-sales workflow endpoints: CSM book balancing and account routing."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends

from app.api.deps import get_db
from app.services.book_balancing import compute_book_balance_plan
from app.services.routing import evaluate_post_sales_routes

router = APIRouter(prefix="/workflows", tags=["workflows"])


@router.get("/book-balance")
def get_book_balance(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return compute_book_balance_plan(conn)


@router.get("/routes")
def get_routes(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    routes = evaluate_post_sales_routes(conn)
    return {"count": len(routes), "routes": routes}
