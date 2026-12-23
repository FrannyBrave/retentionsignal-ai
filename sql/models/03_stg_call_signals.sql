-- Model 03: Staging Customer Call Signal Aggregation
-- Combines Claude-extracted call sentiment, executive engagement, expansion triggers, and churn risks.

DROP VIEW IF EXISTS stg_call_signals;
CREATE VIEW stg_call_signals AS
WITH ranked_calls AS (
    SELECT
        ci.account_id,
        ci.call_id,
        ct.call_date,
        ct.call_type,
        ci.sentiment_score,
        ci.sentiment_label,
        ci.exec_engaged,
        ci.products_pitched,
        ci.expansion_triggers,
        ci.churn_risks,
        ROW_NUMBER() OVER (PARTITION BY ci.account_id ORDER BY ct.call_date DESC, ci.analyzed_at DESC) AS call_rank
    FROM call_insights ci
    JOIN call_transcripts ct ON ct.id = ci.call_id
)
SELECT
    a.id AS account_id,
    COUNT(rc.call_id) AS analyzed_call_count,
    ROUND(COALESCE(AVG(rc.sentiment_score), 65.0), 2) AS avg_call_sentiment,
    MAX(CASE WHEN rc.call_rank = 1 THEN rc.sentiment_score END) AS latest_call_sentiment,
    MAX(CASE WHEN rc.call_rank = 1 THEN rc.sentiment_label END) AS latest_call_sentiment_label,
    MAX(COALESCE(rc.exec_engaged, 0)) AS any_exec_on_calls,
    SUM(CASE WHEN rc.expansion_triggers IS NOT NULL AND rc.expansion_triggers != '[]' THEN 1 ELSE 0 END) AS calls_with_expansion_triggers,
    SUM(CASE WHEN rc.churn_risks IS NOT NULL AND rc.churn_risks != '[]' THEN 1 ELSE 0 END) AS calls_with_churn_risks,
    SUM(CASE WHEN rc.products_pitched IS NOT NULL AND rc.products_pitched != '[]' THEN 1 ELSE 0 END) AS calls_with_product_pitches
FROM accounts a
LEFT JOIN ranked_calls rc ON rc.account_id = a.id
GROUP BY a.id;
