-- Model 04: Customer Health Scoring Mart (End-to-End 0-100 Score)
-- Weighted pillars:
--   30% Product & AI Agent Adoption (seat utilization + agent feature breadth - P1 ticket penalty)
--   30% AI Credit Consumption Velocity (burn vs quota + WoW expansion/contraction momentum)
--   20% Stakeholder & Executive Coverage (active exec sponsor, champion, multi-threading)
--   20% Customer Call Signals (sentiment, exec presence, risk/expansion signals)

DROP VIEW IF EXISTS mart_customer_health;
CREATE VIEW mart_customer_health AS
WITH pillar_scores AS (
    SELECT
        a.id AS account_id,
        a.name AS account_name,
        a.segment,
        a.arr_usd,
        a.renewal_date,
        a.csm_id,
        a.ae_id,
        u.latest_snapshot_date,
        COALESCE(u.seat_utilization_pct, 0.0) AS seat_utilization_pct,
        COALESCE(u.agent_adoption_pct, 0.0) AS agent_adoption_pct,
        COALESCE(u.credit_utilization_pct, 0.0) AS credit_utilization_pct,
        COALESCE(u.credit_wow_delta_pct, 0.0) AS credit_wow_delta_pct,
        COALESCE(u.open_p1_tickets, 0) AS open_p1_tickets,
        COALESCE(c.active_exec_sponsor_count, 0) AS active_exec_sponsor_count,
        COALESCE(c.champion_count, 0) AS champion_count,
        COALESCE(c.key_stakeholder_count, 0) AS key_stakeholder_count,
        COALESCE(cs.analyzed_call_count, 0) AS analyzed_call_count,
        COALESCE(cs.avg_call_sentiment, 65.0) AS avg_call_sentiment,
        COALESCE(cs.any_exec_on_calls, 0) AS any_exec_on_calls,
        COALESCE(cs.calls_with_expansion_triggers, 0) AS calls_with_expansion_triggers,
        COALESCE(cs.calls_with_churn_risks, 0) AS calls_with_churn_risks,

        -- Pillar 1: Product & AI Agent Adoption (0..100)
        MAX(0.0, MIN(100.0, ROUND(
            (MIN(100.0, COALESCE(u.seat_utilization_pct, 0.0)) * 0.50)
            + (MIN(100.0, COALESCE(u.agent_adoption_pct, 0.0)) * 0.50)
            - (COALESCE(u.open_p1_tickets, 0) * 12.0),
            2
        ))) AS adoption_score,

        -- Pillar 2: AI Credit Consumption & Velocity (0..100)
        MAX(0.0, MIN(100.0, ROUND(
            CASE
                WHEN COALESCE(u.credit_utilization_pct, 0.0) >= 85.0 THEN 95.0
                WHEN COALESCE(u.credit_utilization_pct, 0.0) >= 60.0 THEN 82.0
                WHEN COALESCE(u.credit_utilization_pct, 0.0) >= 35.0 THEN 62.0
                ELSE 30.0
            END
            + CASE
                WHEN COALESCE(u.credit_wow_delta_pct, 0.0) >= 10.0 THEN 8.0
                WHEN COALESCE(u.credit_wow_delta_pct, 0.0) <= -20.0 THEN -25.0
                WHEN COALESCE(u.credit_wow_delta_pct, 0.0) <= -10.0 THEN -12.0
                ELSE 0.0
            END,
            2
        ))) AS credit_score,

        -- Pillar 3: Executive & Stakeholder Coverage (0..100)
        MAX(0.0, MIN(100.0, ROUND(
            (CASE WHEN COALESCE(c.active_exec_sponsor_count, 0) >= 1 THEN 45.0 ELSE 0.0 END)
            + (CASE WHEN COALESCE(c.champion_count, 0) >= 1 THEN 30.0 ELSE 0.0 END)
            + MIN(25.0, COALESCE(c.key_stakeholder_count, 0) * 8.5),
            2
        ))) AS coverage_score,

        -- Pillar 4: Customer Call Signal Score (0..100)
        MAX(0.0, MIN(100.0, ROUND(
            COALESCE(cs.avg_call_sentiment, 65.0)
            + (CASE WHEN COALESCE(cs.any_exec_on_calls, 0) = 1 THEN 8.0 ELSE -5.0 END)
            + (CASE WHEN COALESCE(cs.calls_with_expansion_triggers, 0) > 0 THEN 7.0 ELSE 0.0 END)
            - (CASE WHEN COALESCE(cs.calls_with_churn_risks, 0) > 0 THEN 15.0 ELSE 0.0 END),
            2
        ))) AS call_signal_score
    FROM accounts a
    LEFT JOIN stg_usage_metrics u ON u.account_id = a.id
    LEFT JOIN stg_contact_coverage c ON c.account_id = a.id
    LEFT JOIN stg_call_signals cs ON cs.account_id = a.id
),
final_scores AS (
    SELECT
        p.*,
        ROUND(
            (p.adoption_score * 0.30)
            + (p.credit_score * 0.30)
            + (p.coverage_score * 0.20)
            + (p.call_signal_score * 0.20),
            2
        ) AS health_score
    FROM pillar_scores p
)
SELECT
    f.*,
    CASE
        WHEN f.health_score >= 75.0 THEN 'healthy'
        WHEN f.health_score >= 52.0 THEN 'watch'
        ELSE 'at_risk'
    END AS health_tier,
    CASE WHEN f.active_exec_sponsor_count >= 1 THEN 1 ELSE 0 END AS exec_sponsor_active,
    CASE
        WHEN f.health_score >= 75.0
         AND (f.credit_utilization_pct >= 80.0 OR f.seat_utilization_pct >= 85.0)
         AND (f.calls_with_expansion_triggers >= 1 OR f.credit_wow_delta_pct >= 12.0)
        THEN 1
        ELSE 0
    END AS expansion_ready,
    CASE
        WHEN f.health_score < 52.0
          OR f.credit_wow_delta_pct <= -20.0
          OR f.open_p1_tickets >= 2
          OR f.calls_with_churn_risks >= 1
        THEN 1
        ELSE 0
    END AS churn_risk_flag
FROM final_scores f;
