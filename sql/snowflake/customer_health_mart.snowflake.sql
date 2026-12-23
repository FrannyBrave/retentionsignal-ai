-- Snowflake-Ready Customer Health Mart DDL
-- Mirrors sql/models/01..04.sql using Snowflake native LEAST/GREATEST and QUALIFY syntax.
-- Target warehouse schema: REVOPS_ANALYTICS.CUSTOMER_SUCCESS

CREATE OR REPLACE VIEW REVOPS_ANALYTICS.CUSTOMER_SUCCESS.MART_CUSTOMER_HEALTH AS
WITH latest_usage AS (
    SELECT
        u.account_id,
        u.snapshot_date AS latest_snapshot_date,
        u.active_seats,
        u.agent_runs,
        u.agent_features_used,
        u.agent_features_total,
        u.credits_consumed,
        LAG(u.credits_consumed) OVER (PARTITION BY u.account_id ORDER BY u.snapshot_date ASC) AS prev_credits_consumed,
        u.open_p1_tickets,
        u.nps_score
    FROM REVOPS_RAW.TELEMETRY.USAGE_SNAPSHOTS u
    QUALIFY ROW_NUMBER() OVER (PARTITION BY u.account_id ORDER BY u.snapshot_date DESC) = 1
),
contact_cov AS (
    SELECT
        account_id,
        COUNT_IF(persona_role = 'exec_sponsor' AND last_engaged_date IS NOT NULL) AS active_exec_sponsor_count,
        COUNT_IF(persona_role = 'champion') AS champion_count,
        COUNT_IF(persona_role IN ('exec_sponsor', 'champion', 'admin')) AS key_stakeholder_count
    FROM REVOPS_RAW.HUBSPOT.CONTACTS
    GROUP BY account_id
),
call_sig AS (
    SELECT
        ci.account_id,
        AVG(ci.sentiment_score) AS avg_call_sentiment,
        MAX(IFF(ci.exec_engaged, 1, 0)) AS any_exec_on_calls,
        COUNT_IF(ARRAY_SIZE(ci.expansion_triggers) > 0) AS calls_with_expansion_triggers,
        COUNT_IF(ARRAY_SIZE(ci.churn_risks) > 0) AS calls_with_churn_risks
    FROM REVOPS_ANALYTICS.CALL_INTELLIGENCE.CALL_INSIGHTS ci
    GROUP BY ci.account_id
),
pillars AS (
    SELECT
        a.account_id,
        a.account_name,
        a.segment,
        a.arr_usd,
        a.renewal_date,
        u.latest_snapshot_date,
        ROUND(100.0 * u.active_seats / NULLIF(a.licensed_seats, 0), 2) AS seat_utilization_pct,
        ROUND(100.0 * u.agent_features_used / NULLIF(u.agent_features_total, 0), 2) AS agent_adoption_pct,
        ROUND(100.0 * u.credits_consumed / NULLIF(a.monthly_credit_quota, 0), 2) AS credit_utilization_pct,
        ROUND(100.0 * (u.credits_consumed - COALESCE(u.prev_credits_consumed, u.credits_consumed))
              / NULLIF(u.prev_credits_consumed, 0), 2) AS credit_wow_delta_pct,
        GREATEST(0, LEAST(100, ROUND(
            (LEAST(100, 100.0 * u.active_seats / NULLIF(a.licensed_seats, 0)) * 0.50)
            + (LEAST(100, 100.0 * u.agent_features_used / NULLIF(u.agent_features_total, 0)) * 0.50)
            - (COALESCE(u.open_p1_tickets, 0) * 12.0), 2
        ))) AS adoption_score,
        GREATEST(0, LEAST(100, ROUND(
            CASE
                WHEN (100.0 * u.credits_consumed / NULLIF(a.monthly_credit_quota, 0)) >= 85 THEN 95
                WHEN (100.0 * u.credits_consumed / NULLIF(a.monthly_credit_quota, 0)) >= 60 THEN 82
                WHEN (100.0 * u.credits_consumed / NULLIF(a.monthly_credit_quota, 0)) >= 35 THEN 62
                ELSE 30
            END
            + CASE
                WHEN (100.0 * (u.credits_consumed - COALESCE(u.prev_credits_consumed, u.credits_consumed)) / NULLIF(u.prev_credits_consumed, 0)) >= 10 THEN 8
                WHEN (100.0 * (u.credits_consumed - COALESCE(u.prev_credits_consumed, u.credits_consumed)) / NULLIF(u.prev_credits_consumed, 0)) <= -20 THEN -25
                WHEN (100.0 * (u.credits_consumed - COALESCE(u.prev_credits_consumed, u.credits_consumed)) / NULLIF(u.prev_credits_consumed, 0)) <= -10 THEN -12
                ELSE 0
            END, 2
        ))) AS credit_score,
        GREATEST(0, LEAST(100, ROUND(
            IFF(COALESCE(c.active_exec_sponsor_count, 0) >= 1, 45, 0)
            + IFF(COALESCE(c.champion_count, 0) >= 1, 30, 0)
            + LEAST(25, COALESCE(c.key_stakeholder_count, 0) * 8.5), 2
        ))) AS coverage_score,
        GREATEST(0, LEAST(100, ROUND(
            COALESCE(cs.avg_call_sentiment, 65)
            + IFF(COALESCE(cs.any_exec_on_calls, 0) = 1, 8, -5)
            + IFF(COALESCE(cs.calls_with_expansion_triggers, 0) > 0, 7, 0)
            - IFF(COALESCE(cs.calls_with_churn_risks, 0) > 0, 15, 0), 2
        ))) AS call_signal_score,
        COALESCE(cs.calls_with_expansion_triggers, 0) AS calls_with_expansion_triggers,
        COALESCE(cs.calls_with_churn_risks, 0) AS calls_with_churn_risks,
        COALESCE(u.open_p1_tickets, 0) AS open_p1_tickets
    FROM REVOPS_RAW.HUBSPOT.ACCOUNTS a
    LEFT JOIN latest_usage u ON u.account_id = a.account_id
    LEFT JOIN contact_cov c ON c.account_id = a.account_id
    LEFT JOIN call_sig cs ON cs.account_id = a.account_id
)
SELECT
    p.*,
    ROUND(adoption_score * 0.30 + credit_score * 0.30 + coverage_score * 0.20 + call_signal_score * 0.20, 2) AS health_score,
    CASE
        WHEN (adoption_score * 0.30 + credit_score * 0.30 + coverage_score * 0.20 + call_signal_score * 0.20) >= 75 THEN 'healthy'
        WHEN (adoption_score * 0.30 + credit_score * 0.30 + coverage_score * 0.20 + call_signal_score * 0.20) >= 52 THEN 'watch'
        ELSE 'at_risk'
    END AS health_tier
FROM pillars p;
