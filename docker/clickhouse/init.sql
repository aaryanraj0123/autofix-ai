-- AutoFix AI v5.0 — ClickHouse Analytics Schema
-- Used for high-volume event analytics (>10M repair events)
-- Switch from PostgreSQL when repair_events table exceeds 10M rows

CREATE DATABASE IF NOT EXISTS autofix_analytics;

-- Main events table (MergeTree — extremely fast aggregations)
CREATE TABLE IF NOT EXISTS autofix_analytics.repair_events (
    event_id         UUID,
    session_id       UUID,
    org_id           UUID,
    event_type       String,
    source_layer     LowCardinality(String),
    error_type       LowCardinality(String),
    error_category   LowCardinality(String),
    fingerprint      FixedString(64),
    confidence       Float32,
    elapsed_ms       UInt32,
    cost_usd         Float64,
    status           LowCardinality(String),
    apply_mode       LowCardinality(String),
    user_feedback    LowCardinality(String),
    created_at       DateTime64(3, 'UTC')
) ENGINE = MergeTree()
PARTITION BY toYYYYMM(created_at)
ORDER BY (org_id, source_layer, created_at)
TTL created_at + INTERVAL 2 YEAR DELETE
SETTINGS index_granularity = 8192;

-- Cost aggregation materialized view (pre-computed for dashboards)
CREATE MATERIALIZED VIEW IF NOT EXISTS autofix_analytics.cost_by_org_day
ENGINE = SummingMergeTree()
PARTITION BY toYYYYMM(day)
ORDER BY (org_id, source_layer, day)
AS SELECT
    org_id,
    source_layer,
    toDate(created_at) AS day,
    count()            AS repairs,
    sum(cost_usd)      AS total_cost,
    countIf(status = 'fixed') AS fixed_count,
    avg(elapsed_ms)    AS avg_elapsed_ms
FROM autofix_analytics.repair_events
GROUP BY org_id, source_layer, day;

-- Rule performance view
CREATE MATERIALIZED VIEW IF NOT EXISTS autofix_analytics.rule_performance
ENGINE = SummingMergeTree()
ORDER BY (fingerprint, toYYYYMM(day))
AS SELECT
    fingerprint,
    toDate(created_at) AS day,
    count()            AS hits,
    countIf(status = 'fixed') AS resolved,
    avg(confidence)    AS avg_confidence,
    avg(elapsed_ms)    AS avg_elapsed_ms
FROM autofix_analytics.repair_events
WHERE source_layer = 'rule'
GROUP BY fingerprint, day;

-- Revert rate view (memory health indicator)
CREATE MATERIALIZED VIEW IF NOT EXISTS autofix_analytics.revert_rate_daily
ENGINE = SummingMergeTree()
ORDER BY (org_id, toYYYYMM(day))
AS SELECT
    org_id,
    toDate(created_at) AS day,
    countIf(user_feedback = 'accepted')  AS accepted,
    countIf(user_feedback = 'rejected')  AS rejected,
    countIf(user_feedback = 'reverted')  AS reverted
FROM autofix_analytics.repair_events
WHERE user_feedback != ''
GROUP BY org_id, day;
