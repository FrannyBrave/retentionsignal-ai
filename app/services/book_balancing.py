"""Deterministic CSM Assignment & Book Balancing Engine.

Calculates each account's workload units based on segment, ARR, and health risk:
  * Base segment weight: enterprise=18, mid_market=11, growth=6
  * ARR load: +1 unit per $25k ARR
  * Health risk multiplier: at_risk=1.45x (high-touch save work), watch=1.20x, healthy=1.0x

Produces:
  1. Current CSM book utilization (% of max_capacity_units and ARR load)
  2. Automatic assignment for unassigned accounts (segment-matched, lowest projected utilization)
  3. Minimal-disruption rebalance proposals moving accounts from overloaded CSMs (>90% utilization)
     to underutilized CSMs in matching segments without disturbing accounts renewing within 30 days.
"""

from datetime import date
import sqlite3
from typing import Any

from app.storage.repository import list_accounts_with_health, list_team_members

SEGMENT_BASE_UNITS = {"enterprise": 18.0, "mid_market": 11.0, "growth": 6.0}
HEALTH_RISK_MULTIPLIER = {"at_risk": 1.45, "watch": 1.20, "healthy": 1.00}
OVERLOAD_THRESHOLD_PCT = 90.0


def compute_account_load_units(account: dict[str, Any]) -> float:
    base = SEGMENT_BASE_UNITS.get(account["segment"], 10.0)
    arr_load = float(account["arr_usd"]) / 25_000.0
    tier = account.get("health_tier") or "watch"
    multiplier = HEALTH_RISK_MULTIPLIER.get(tier, 1.0)
    return round((base + arr_load) * multiplier, 2)


def _days_until(renewal_date_str: str, *, today: date | None = None) -> int:
    ref = today or date(2026, 12, 23)
    try:
        return (date.fromisoformat(renewal_date_str) - ref).days
    except ValueError:
        return 999


def _segment_compatible(csm_segment: str, account_segment: str) -> bool:
    return csm_segment == "all" or csm_segment == account_segment


def compute_book_balance_plan(conn: sqlite3.Connection, *, today: date | None = None) -> dict[str, Any]:
    csms = list_team_members(conn, role="csm")
    accounts = list_accounts_with_health(conn)

    # Track current book metrics per CSM
    books: dict[str, dict[str, Any]] = {}
    for csm in csms:
        books[csm["id"]] = {
            "csm_id": csm["id"],
            "csm_name": csm["name"],
            "segment": csm["segment"],
            "hubspot_owner_id": csm["hubspot_owner_id"],
            "max_capacity_units": float(csm["max_capacity_units"]),
            "max_arr_usd": int(csm["max_arr_usd"]),
            "account_ids": [],
            "account_count": 0,
            "arr_usd": 0,
            "load_units": 0.0,
            "at_risk_count": 0,
        }

    account_loads: dict[str, float] = {}
    unassigned: list[dict[str, Any]] = []

    for acc in accounts:
        units = compute_account_load_units(acc)
        account_loads[acc["id"]] = units
        csm_id = acc.get("csm_id")
        if csm_id and csm_id in books:
            b = books[csm_id]
            b["account_ids"].append(acc["id"])
            b["account_count"] += 1
            b["arr_usd"] += int(acc["arr_usd"])
            b["load_units"] = round(b["load_units"] + units, 2)
            if acc.get("health_tier") == "at_risk":
                b["at_risk_count"] += 1
        else:
            unassigned.append(acc)

    def summarize_books(state: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for b in state.values():
            util_pct = round(100.0 * b["load_units"] / b["max_capacity_units"], 1) if b["max_capacity_units"] else 0.0
            arr_pct = round(100.0 * b["arr_usd"] / b["max_arr_usd"], 1) if b["max_arr_usd"] else 0.0
            out.append(
                {
                    "csm_id": b["csm_id"],
                    "csm_name": b["csm_name"],
                    "segment": b["segment"],
                    "hubspot_owner_id": b["hubspot_owner_id"],
                    "account_count": b["account_count"],
                    "arr_usd": b["arr_usd"],
                    "load_units": round(b["load_units"], 2),
                    "max_capacity_units": b["max_capacity_units"],
                    "utilization_pct": util_pct,
                    "arr_utilization_pct": arr_pct,
                    "at_risk_count": b["at_risk_count"],
                    "overloaded": util_pct > OVERLOAD_THRESHOLD_PCT,
                }
            )
        return sorted(out, key=lambda x: x["utilization_pct"], reverse=True)

    before_summary = summarize_books(books)

    # Working copy for simulated post-rebalance state
    projected = {k: {**v, "account_ids": list(v["account_ids"])} for k, v in books.items()}
    proposals: list[dict[str, Any]] = []

    def projected_util(b: dict[str, Any], extra_units: float = 0.0) -> float:
        return 100.0 * (b["load_units"] + extra_units) / b["max_capacity_units"]

    # Step 1: Assign any unassigned accounts to the best segment-matched CSM
    for acc in sorted(unassigned, key=lambda a: int(a["arr_usd"]), reverse=True):
        units = account_loads[acc["id"]]
        candidates = [b for b in projected.values() if _segment_compatible(b["segment"], acc["segment"])]
        if not candidates:
            candidates = list(projected.values())
        if not candidates:
            continue
        target = min(candidates, key=lambda b: projected_util(b, units))
        target["account_ids"].append(acc["id"])
        target["account_count"] += 1
        target["arr_usd"] += int(acc["arr_usd"])
        target["load_units"] = round(target["load_units"] + units, 2)
        if acc.get("health_tier") == "at_risk":
            target["at_risk_count"] += 1
        proposals.append(
            {
                "action": "assign_unowned",
                "account_id": acc["id"],
                "account_name": acc["name"],
                "segment": acc["segment"],
                "arr_usd": acc["arr_usd"],
                "health_tier": acc.get("health_tier"),
                "load_units": units,
                "from_csm_id": None,
                "from_csm_name": "Unassigned",
                "to_csm_id": target["csm_id"],
                "to_csm_name": target["csm_name"],
                "to_hubspot_owner_id": target["hubspot_owner_id"],
                "reason": (
                    f"Account is unassigned ({acc['segment']}, ${acc['arr_usd']:,} ARR, {units} load units). "
                    f"Assigned to {target['csm_name']} (lowest projected capacity in segment)."
                ),
            }
        )

    # Step 2: Rebalance overloaded CSMs (>90% utilization) without moving imminent (<30d) renewals
    accounts_by_id = {a["id"]: a for a in accounts}
    for _ in range(10):  # bounded deterministic iterations
        overloaded = [b for b in projected.values() if projected_util(b) > OVERLOAD_THRESHOLD_PCT]
        if not overloaded:
            break
        source = max(overloaded, key=lambda b: projected_util(b))

        # Prefer moving healthy/watch accounts with >30 days to renewal to minimize customer disruption
        movable = [
            accounts_by_id[aid]
            for aid in source["account_ids"]
            if _days_until(accounts_by_id[aid]["renewal_date"], today=today) > 30
        ]
        movable.sort(
            key=lambda a: (
                0 if a.get("health_tier") == "healthy" else (1 if a.get("health_tier") == "watch" else 2),
                -account_loads[a["id"]],
            )
        )

        moved = False
        for acc in movable:
            units = account_loads[acc["id"]]
            candidates = [
                b
                for b in projected.values()
                if b["csm_id"] != source["csm_id"]
                and _segment_compatible(b["segment"], acc["segment"])
                and projected_util(b, units) < projected_util(source) - 5.0
                and projected_util(b, units) <= OVERLOAD_THRESHOLD_PCT
            ]
            if not candidates:
                continue
            target = min(candidates, key=lambda b: projected_util(b, units))

            source["account_ids"].remove(acc["id"])
            source["account_count"] -= 1
            source["arr_usd"] -= int(acc["arr_usd"])
            source["load_units"] = round(source["load_units"] - units, 2)
            if acc.get("health_tier") == "at_risk":
                source["at_risk_count"] = max(0, source["at_risk_count"] - 1)

            target["account_ids"].append(acc["id"])
            target["account_count"] += 1
            target["arr_usd"] += int(acc["arr_usd"])
            target["load_units"] = round(target["load_units"] + units, 2)
            if acc.get("health_tier") == "at_risk":
                target["at_risk_count"] += 1

            proposals.append(
                {
                    "action": "rebalance_transfer",
                    "account_id": acc["id"],
                    "account_name": acc["name"],
                    "segment": acc["segment"],
                    "arr_usd": acc["arr_usd"],
                    "health_tier": acc.get("health_tier"),
                    "load_units": units,
                    "from_csm_id": source["csm_id"],
                    "from_csm_name": source["csm_name"],
                    "to_csm_id": target["csm_id"],
                    "to_csm_name": target["csm_name"],
                    "to_hubspot_owner_id": target["hubspot_owner_id"],
                    "reason": (
                        f"Rebalance {source['csm_name']} (overloaded >{OVERLOAD_THRESHOLD_PCT:.0f}% capacity) -> "
                        f"{target['csm_name']} ({round(projected_util(target), 1)}% post-transfer). "
                        f"Selected because renewal is >30 days out."
                    ),
                }
            )
            moved = True
            break
        if not moved:
            break

    after_summary = summarize_books(projected)
    before_spread = (
        round(max(b["utilization_pct"] for b in before_summary) - min(b["utilization_pct"] for b in before_summary), 1)
        if before_summary
        else 0.0
    )
    after_spread = (
        round(max(b["utilization_pct"] for b in after_summary) - min(b["utilization_pct"] for b in after_summary), 1)
        if after_summary
        else 0.0
    )

    return {
        "overload_threshold_pct": OVERLOAD_THRESHOLD_PCT,
        "before_spread_pct": before_spread,
        "after_spread_pct": after_spread,
        "before_books": before_summary,
        "after_books": after_summary,
        "proposals": proposals,
    }
