"""RetentionSignal AI — 4-View Customer Success GTM Engineering Console.

Pure API client (talks only to FastAPI via `ui/backend.py`):
  1. CS Health & Growth Dashboard
  2. Account 360 & Call Intelligence
  3. Book Balancing & CRM Action Center
  4. Data Quality, MCP & Monitoring
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ui.backend import RetentionSignalClient

st.set_page_config(
    page_title="RetentionSignal AI — CS GTM Console",
    page_icon="📡",
    layout="wide",
)


@st.cache_resource
def _get_client() -> RetentionSignalClient:
    return RetentionSignalClient()


def _fmt_usd(amount: int | float | None) -> str:
    if amount is None:
        return "$0"
    return f"${int(round(amount)):,}"


def main() -> None:
    client = _get_client()
    health = client.get("/health")

    with st.sidebar:
        st.title("📡 RetentionSignal AI")
        st.caption("Post-Sales GTM Engineering Platform")
        st.info(
            f"**Mode:** {client.mode_label}\n\n"
            f"**Accounts Scored:** {health['scored_accounts']}/{health['accounts']}\n\n"
            f"**HubSpot Writes:** {'Enabled' if health['hubspot_writes_enabled'] else 'Disabled (Safe)'}\n\n"
            f"**Claude Calls:** {'Enabled' if health['claude_analysis_enabled'] else 'Offline Deterministic'}"
        )
        view = st.radio(
            "Navigation",
            [
                "1. CS Health & Growth Dashboard",
                "2. Account 360 & Call Intelligence",
                "3. Book Balancing & CRM Action Center",
                "4. Data Quality, MCP & Monitoring",
            ],
        )

    if view.startswith("1."):
        render_dashboard(client)
    elif view.startswith("2."):
        render_account_360(client)
    elif view.startswith("3."):
        render_book_and_crm(client, demo_mode=bool(health["demo_mode"]))
    else:
        render_monitoring_and_mcp(client)


def render_dashboard(client: RetentionSignalClient) -> None:
    st.header("CS Health & Growth Visibility Dashboard")
    growth = client.get("/growth/summary")
    portfolio = growth["portfolio"]

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total Portfolio ARR", _fmt_usd(portfolio["total_arr_usd"]), f"{portfolio['total_accounts']} accounts")
    c2.metric("Avg Health Score", f"{portfolio['avg_health_score']}/100", f"Credit Burn {portfolio['avg_credit_utilization_pct']}%")
    c3.metric("Healthy ARR", _fmt_usd(portfolio["healthy_arr_usd"]))
    c4.metric("At-Risk ARR", _fmt_usd(portfolio["at_risk_arr_usd"]))
    c5.metric("Est. Expansion Pipeline", _fmt_usd(portfolio["estimated_expansion_pipeline_usd"]), f"{len(growth['expansion_ready_accounts'])} ready")

    left, right = st.columns(2)
    with left:
        st.subheader("ARR by Health Tier")
        tier_df = pd.DataFrame(
            [
                {"Tier": "Healthy", "ARR ($)": portfolio["healthy_arr_usd"]},
                {"Tier": "Watch", "ARR ($)": portfolio["watch_arr_usd"]},
                {"Tier": "At Risk", "ARR ($)": portfolio["at_risk_arr_usd"]},
            ]
        ).set_index("Tier")
        st.bar_chart(tier_df)

    with right:
        st.subheader("Product Ownership vs. Call Pitches")
        products = sorted(
            set(growth["product_ownership_counts"].keys()) | set(growth["product_pitches_on_calls"].keys())
        )
        prod_df = pd.DataFrame(
            [
                {
                    "Product": p,
                    "Owned Accounts": growth["product_ownership_counts"].get(p, 0),
                    "Pitched on Calls": growth["product_pitches_on_calls"].get(p, 0),
                }
                for p in products
            ]
        ).set_index("Product")
        st.bar_chart(prod_df)

    st.subheader("Portfolio Accounts")
    f1, f2, f3 = st.columns(3)
    tier_filter = f1.selectbox("Health Tier", ["all", "healthy", "watch", "at_risk"])
    segment_filter = f2.selectbox("Segment", ["all", "enterprise", "mid_market", "growth"])
    signal_filter = f3.selectbox("Signal Filter", ["all", "expansion_ready", "churn_risk"])

    params: dict[str, object] = {}
    if tier_filter != "all":
        params["tier"] = tier_filter
    if segment_filter != "all":
        params["segment"] = segment_filter
    if signal_filter == "expansion_ready":
        params["expansion_ready"] = True
    elif signal_filter == "churn_risk":
        params["churn_risk"] = True

    accounts = client.get("/accounts", params=params)["accounts"]
    if accounts:
        df = pd.DataFrame(
            [
                {
                    "Account ID": a["id"],
                    "Account": a["name"],
                    "Segment": a["segment"],
                    "ARR ($)": a["arr_usd"],
                    "CSM": a.get("csm_name") or "Unassigned",
                    "Health": a.get("health_score"),
                    "Tier": a.get("health_tier"),
                    "Credit Burn %": a.get("credit_utilization_pct"),
                    "Credit WoW %": a.get("credit_wow_delta_pct"),
                    "Seat Util %": a.get("seat_utilization_pct"),
                    "Exec Active": bool(a.get("exec_sponsor_active")),
                    "Expansion": bool(a.get("expansion_ready")),
                    "Churn Risk": bool(a.get("churn_risk_flag")),
                    "Renewal": a["renewal_date"],
                }
                for a in accounts
            ]
        )
        st.dataframe(df, use_container_width=True, hide_index=True)
    else:
        st.warning("No accounts match the selected filters.")


def render_account_360(client: RetentionSignalClient) -> None:
    st.header("Account 360 & Call Intelligence")
    accounts = client.get("/accounts")["accounts"]
    if not accounts:
        st.warning("No accounts loaded.")
        return

    labels = {f"{a['id']} — {a['name']} ({a.get('health_tier')}, {a.get('health_score')}/100)": a["id"] for a in accounts}
    selected_label = st.selectbox("Select Account", list(labels.keys()))
    detail = client.get(f"/accounts/{labels[selected_label]}")

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Health Score", f"{detail.get('health_score')}/100", str(detail.get("health_tier", "")).upper())
    m2.metric("ARR", _fmt_usd(detail["arr_usd"]), detail["segment"])
    m3.metric("AI Credit Burn", f"{detail.get('credit_utilization_pct')}%", f"{detail.get('credit_wow_delta_pct'):+.1f}% WoW")
    m4.metric("Seat Utilization", f"{detail.get('seat_utilization_pct')}%", f"Agent breadth {detail.get('agent_adoption_pct')}%")
    m5.metric("CSM Owner", detail.get("csm_name") or "Unassigned", f"Renewal {detail['renewal_date']}")

    st.subheader("SQL Health Pillar Breakdown & Explanation")
    p1, p2, p3, p4 = st.columns(4)
    p1.metric("Adoption (30%)", f"{detail.get('adoption_score')}/100")
    p2.metric("AI Credit Velocity (30%)", f"{detail.get('credit_score')}/100")
    p3.metric("Exec Coverage (20%)", f"{detail.get('coverage_score')}/100")
    p4.metric("Call Signals (20%)", f"{detail.get('call_signal_score')}/100")

    for line in detail.get("explanation", []):
        st.markdown(f"- {line}")

    usage = detail.get("usage_history", [])
    if usage:
        st.subheader("Weekly AI Credit & Active Seat Trend")
        u_df = pd.DataFrame(usage)[["snapshot_date", "credits_consumed", "active_seats", "agent_runs", "open_p1_tickets"]]
        col_a, col_b = st.columns(2)
        with col_a:
            st.line_chart(u_df.set_index("snapshot_date")[["credits_consumed"]])
        with col_b:
            st.line_chart(u_df.set_index("snapshot_date")[["active_seats"]])

    c_left, c_right = st.columns(2)
    with c_left:
        st.subheader("Stakeholder & Executive Coverage")
        contacts = detail.get("contacts", [])
        if contacts:
            st.dataframe(
                pd.DataFrame(contacts)[["name", "title", "persona_role", "last_engaged_date"]],
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("No contacts mapped.")

    with c_right:
        st.subheader("Call Intelligence & Verbatim Quotes")
        calls = detail.get("calls", [])
        if not calls:
            st.info("No analyzed calls for this account yet.")
        for call in calls:
            with st.expander(f"{call['call_date']} · {call['title']} ({call.get('sentiment_label')}, {call.get('sentiment_score')}/100)", expanded=True):
                st.markdown(f"**Summary:** {call.get('summary')}")
                st.markdown(f"**Model:** `{call.get('model')}` · **Exec Engaged:** `{call.get('exec_engaged')}` ({call.get('exec_participant') or 'None'})")
                if call.get("evidence_quote"):
                    st.info(f"\"{call['evidence_quote']}\"")
                if call.get("expansion_triggers"):
                    st.markdown("**Expansion Triggers:**")
                    for t in call["expansion_triggers"]:
                        st.markdown(f"- **{t['signal']}**: _{t['evidence']}_")
                if call.get("churn_risks"):
                    st.markdown("**Churn Risks:**")
                    for r in call["churn_risks"]:
                        st.markdown(f"- **[{r['severity'].upper()}] {r['risk']}**: _{r['evidence']}_")


def render_book_and_crm(client: RetentionSignalClient, *, demo_mode: bool) -> None:
    st.header("Book Balancing & Human-in-the-Loop CRM Action Center")

    plan = client.get("/workflows/book-balance")
    k1, k2, k3 = st.columns(3)
    k1.metric("Before Utilization Spread", f"{plan['before_spread_pct']}%")
    k2.metric("After Utilization Spread", f"{plan['after_spread_pct']}%", f"{plan['after_spread_pct'] - plan['before_spread_pct']:+.1f}%")
    k3.metric("Rebalance Proposals", len(plan["proposals"]))

    b1, b2 = st.columns(2)
    with b1:
        st.subheader("Current CSM Book Utilization")
        st.dataframe(
            pd.DataFrame(plan["before_books"])[
                ["csm_name", "segment", "account_count", "arr_usd", "load_units", "utilization_pct", "overloaded"]
            ],
            use_container_width=True,
            hide_index=True,
        )
    with b2:
        st.subheader("Projected Post-Rebalance Utilization")
        st.dataframe(
            pd.DataFrame(plan["after_books"])[
                ["csm_name", "segment", "account_count", "arr_usd", "load_units", "utilization_pct", "overloaded"]
            ],
            use_container_width=True,
            hide_index=True,
        )

    st.subheader("Proposed Reassignments (30-Day Renewal Freeze Enforced)")
    if plan["proposals"]:
        st.dataframe(
            pd.DataFrame(plan["proposals"])[
                ["action", "account_id", "account_name", "arr_usd", "from_csm_name", "to_csm_name", "load_units", "reason"]
            ],
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.success("All CSM books are balanced within capacity threshold.")

    st.subheader("Post-Sales Automated Routes")
    routes = client.get("/workflows/routes")["routes"]
    if routes:
        st.dataframe(
            pd.DataFrame(routes)[
                ["route", "priority", "account_id", "account_name", "owner_role", "owner_name", "estimated_expansion_usd", "reason"]
            ],
            use_container_width=True,
            hide_index=True,
        )

    st.subheader("HubSpot CRM Action Queue (Human-in-the-Loop)")
    if demo_mode:
        st.caption("Read-only DEMO_MODE active: approve/reject/execute mutations are disabled in this view.")
    status_filter = st.selectbox(
        "Filter Action Status",
        ["all", "pending_approval", "approved", "succeeded", "rejected", "failed", "needs_reconciliation"],
    )
    params = {} if status_filter == "all" else {"status": status_filter}
    actions = client.get("/crm/actions", params=params)["actions"]
    if actions:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "ID": a["id"],
                        "Status": a["status"],
                        "Route": a["route"],
                        "Type": a["action_type"],
                        "Account": f"{a['account_id']} ({a['account_name']})",
                        "Depends On": a.get("depends_on"),
                        "Reviewed By": a.get("reviewed_by"),
                        "Reason": a["routing_reason"],
                    }
                    for a in actions
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )


def render_monitoring_and_mcp(client: RetentionSignalClient) -> None:
    st.header("Data Quality Gates, MCP Server & Telemetry")
    summary = client.get("/monitoring/summary")
    dq = summary["data_quality"]
    mcp = client.get("/mcp/tools")

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Data Quality Gate", dq["status"].upper(), f"{dq['passed']}/{dq['total_checks']} passed")
    m2.metric("Critical DQ Failures", dq["critical_failures"])
    m3.metric("MCP Tools Exposed", mcp["count"], f"Protocol {mcp['protocol_version']}")
    m4.metric("Unique Webhooks Processed", summary["webhooks"]["unique_events_processed"])

    st.subheader("Automated SQL Data Quality Assertions")
    if dq["checks"]:
        st.dataframe(pd.DataFrame(dq["checks"]), use_container_width=True, hide_index=True)

    st.subheader("CSM-Facing MCP Tool Catalog")
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Tool": t["name"],
                    "Description": t["description"],
                    "Required Args": ", ".join(t["inputSchema"].get("required", [])) or "(none)",
                }
                for t in mcp["tools"]
            ]
        ),
        use_container_width=True,
        hide_index=True,
    )

    col_h, col_c = st.columns(2)
    with col_h:
        st.subheader("HubSpot API Telemetry")
        endpoints = summary["hubspot"]["endpoints"]
        if endpoints:
            st.dataframe(pd.DataFrame(endpoints), use_container_width=True, hide_index=True)
        else:
            st.info("No outbound HubSpot API calls recorded.")
    with col_c:
        st.subheader("Call Analysis Cost & Token Accounting")
        st.json(summary["claude"])

    st.subheader("Recent Pipeline Runs")
    if summary["recent_runs"]:
        st.dataframe(
            pd.DataFrame(summary["recent_runs"])[["id", "run_type", "status", "started_at", "finished_at"]],
            use_container_width=True,
            hide_index=True,
        )


if __name__ == "__main__":
    main()
