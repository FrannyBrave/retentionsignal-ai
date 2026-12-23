-- Model 01: Staging Usage & AI Credit Consumption Metrics
-- Dialect: ANSI SQL (executes locally on SQLite; Snowflake equivalent in sql/snowflake/)
-- Computes latest seat utilization, AI agent feature adoption, monthly credit burn rate,
-- and week-over-week AI credit velocity using window functions.

DROP VIEW IF EXISTS stg_usage_metrics;
CREATE VIEW stg_usage_metrics AS
WITH ranked_usage AS (
    SELECT
        u.account_id,
        u.snapshot_date,
        u.active_seats,
        u.agent_runs,
        u.agent_features_used,
        u.agent_features_total,
        u.credits_consumed,
        u.open_p1_tickets,
        u.nps_score,
        ROW_NUMBER() OVER (PARTITION BY u.account_id ORDER BY u.snapshot_date DESC) AS recency_rank,
        LAG(u.credits_consumed) OVER (PARTITION BY u.account_id ORDER BY u.snapshot_date ASC) AS prev_credits_consumed,
        LAG(u.active_seats) OVER (PARTITION BY u.account_id ORDER BY u.snapshot_date ASC) AS prev_active_seats
    FROM usage_snapshots u
)
SELECT
    a.id AS account_id,
    r.snapshot_date AS latest_snapshot_date,
    r.active_seats,
    a.licensed_seats,
    ROUND(100.0 * r.active_seats / a.licensed_seats, 2) AS seat_utilization_pct,
    r.agent_runs,
    r.agent_features_used,
    r.agent_features_total,
    ROUND(100.0 * r.agent_features_used / r.agent_features_total, 2) AS agent_adoption_pct,
    r.credits_consumed,
    COALESCE(r.prev_credits_consumed, r.credits_consumed) AS prev_credits_consumed,
    a.monthly_credit_quota,
    ROUND(100.0 * r.credits_consumed / a.monthly_credit_quota, 2) AS credit_utilization_pct,
    CASE
        WHEN COALESCE(r.prev_credits_consumed, 0) = 0 THEN 0.0
        ELSE ROUND(100.0 * (r.credits_consumed - r.prev_credits_consumed) / r.prev_credits_consumed, 2)
    END AS credit_wow_delta_pct,
    r.open_p1_tickets,
    r.nps_score
FROM accounts a
LEFT JOIN ranked_usage r
    ON r.account_id = a.id
   AND r.recency_rank = 1;
