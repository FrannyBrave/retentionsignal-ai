-- Model 02: Staging Stakeholder & Executive Sponsor Contact Coverage
-- Measures multi-threading depth and whether an executive sponsor and champion are actively engaged.

DROP VIEW IF EXISTS stg_contact_coverage;
CREATE VIEW stg_contact_coverage AS
SELECT
    a.id AS account_id,
    COUNT(c.id) AS total_contacts,
    SUM(CASE WHEN c.persona_role = 'exec_sponsor' THEN 1 ELSE 0 END) AS exec_sponsor_count,
    SUM(CASE WHEN c.persona_role = 'exec_sponsor' AND c.last_engaged_date IS NOT NULL THEN 1 ELSE 0 END) AS active_exec_sponsor_count,
    SUM(CASE WHEN c.persona_role = 'champion' THEN 1 ELSE 0 END) AS champion_count,
    SUM(CASE WHEN c.persona_role IN ('exec_sponsor', 'champion', 'admin') THEN 1 ELSE 0 END) AS key_stakeholder_count,
    MAX(c.last_engaged_date) AS most_recent_contact_date,
    MAX(CASE WHEN c.persona_role = 'exec_sponsor' THEN c.last_engaged_date END) AS latest_exec_engagement_date
FROM accounts a
LEFT JOIN contacts c ON c.account_id = a.id
GROUP BY a.id;
