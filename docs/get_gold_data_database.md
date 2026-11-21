SELECT
    timestamp,
    open,
    high,
    low,
    close,
    volume
FROM market_data
WHERE instrument_id  = 3
  AND timeframe = '5m'
  AND timestamp >= '2026-01-01 00:00:00'
  AND timestamp <  '2026-10-21 00:00:00'
ORDER BY timestamp ASC;

-------------------------------------
below query is partial order with deployement id
SELECT
    CASE
        WHEN p.broker_account_id = d.broker_account_id
        THEN 'PRIMARY'
        ELSE 'COPY'
    END AS account_type,

    p.symbol,
    p.side,
    p.status AS position_status,
    p.qty AS current_lot,
    p.avg_entry_price AS entry_price,

    d.partial_exit_enabled AS partial_enabled,
    s.partial_exit_at_r AS trigger_r,
    s.partial_trigger_price AS trigger_price,
    s.trigger_quote_price AS triggered_at_price,

    COALESCE(s.partial_status, 'NO_STATE') AS partial_status,
    s.planned_close_size AS close_lot,
    s.planned_runner_size AS runner_lot,
    s.triggered_at,
    s.filled_at,
    s.last_error

FROM live_positions p
JOIN strategy_deployments d
    ON d.id = p.deployment_id
LEFT JOIN live_position_management_states s
    ON s.live_position_id = p.id

WHERE p.deployment_id =
    '141f8fd1-694d-4439-b406-4b7a96ef1ba0'

ORDER BY p.created_at DESC
LIMIT 20;

------------------------------------------
below query to delete deployed strategy

BEGIN;

-- Backup the five local exit-order records
CREATE TABLE live_orders_cleanup_backup_20261011 AS
SELECT *
FROM live_orders
WHERE deployment_id IN (
    '141f8fd1-694d-4439-b406-4b7a96ef1ba0',
    '76fba393-e9f0-44e3-aa14-c40f4ecd63d7'
)
AND action = 'FULL_EXIT'
AND status = 'PLACED';

-- Clear only the five confirmed-stale local blockers
DELETE FROM live_orders
WHERE deployment_id IN (
    '141f8fd1-694d-4439-b406-4b7a96ef1ba0',
    '76fba393-e9f0-44e3-aa14-c40f4ecd63d7'
)
AND action = 'FULL_EXIT'
AND status = 'PLACED'
AND (
    SELECT COUNT(*)
    FROM strategy_deployments
    WHERE id IN (
        '141f8fd1-694d-4439-b406-4b7a96ef1ba0',
        '76fba393-e9f0-44e3-aa14-c40f4ecd63d7'
    )
    AND status = 'STOPPED'
    AND mode = 'DEMO'
) = 2
AND NOT EXISTS (
    SELECT 1
    FROM live_positions
    WHERE deployment_id IN (
        '141f8fd1-694d-4439-b406-4b7a96ef1ba0',
        '76fba393-e9f0-44e3-aa14-c40f4ecd63d7'
    )
    AND status = 'OPEN'
)
RETURNING id, deployment_id, action, status;

-- Verify exactly 5 rows returned.
-- Execute COMMIT only if those are the five broker-verified records.
-- Otherwise execute ROLLBACK.
COMMIT;


# if delete deployment query is failed then update stuck order status

BEGIN;

-- 1. Check deployment and local position status
DO $$
DECLARE
    v_count INTEGER;
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM public.strategy_deployments
        WHERE id = '141f8fd1-694d-4439-b406-4b7a96ef1ba0'
          AND UPPER(status) IN ('STOPPED', 'DRAFT', 'ERROR')
          AND UPPER(mode) = 'DEMO'
    ) THEN
        RAISE EXCEPTION 'Deployment must be DEMO and stopped';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM public.live_positions
        WHERE deployment_id = '141f8fd1-694d-4439-b406-4b7a96ef1ba0'
          AND status = 'OPEN'
    ) THEN
        RAISE EXCEPTION 'Open positions found. Cleanup blocked.';
    END IF;

    SELECT COUNT(*) INTO v_count
    FROM public.live_orders
    WHERE deployment_id = '141f8fd1-694d-4439-b406-4b7a96ef1ba0'
      AND status = 'PLACED';

    IF v_count <> 2 THEN
        RAISE EXCEPTION 'Expected 2 PLACED orders, found %', v_count;
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.live_orders
        WHERE deployment_id = '141f8fd1-694d-4439-b406-4b7a96ef1ba0'
          AND status IN ('PENDING', 'SUBMITTED', 'ACCEPTED', 'PENDING_DEMO')
    ) THEN
        RAISE EXCEPTION 'Other unresolved orders found';
    END IF;
END $$;

-- 2. Create reusable backup table
CREATE TABLE IF NOT EXISTS
    public.live_orders_cleanup_backup_20261122
    (LIKE public.live_orders INCLUDING ALL);

-- 3. Back up the two records
INSERT INTO public.live_orders_cleanup_backup_20261122
SELECT o.*
FROM public.live_orders AS o
WHERE o.deployment_id = '141f8fd1-694d-4439-b406-4b7a96ef1ba0'
  AND o.status = 'PLACED'
ON CONFLICT (id) DO NOTHING;

-- 4. Verify backup
DO $$
BEGIN
    IF (
        SELECT COUNT(*)
        FROM public.live_orders_cleanup_backup_20261122
        WHERE deployment_id = '141f8fd1-694d-4439-b406-4b7a96ef1ba0'
          AND status = 'PLACED'
    ) <> 2 THEN
        RAISE EXCEPTION 'Backup verification failed';
    END IF;
END $$;

-- 5. Remove only the two local blockers
DELETE FROM public.live_orders
WHERE deployment_id = '141f8fd1-694d-4439-b406-4b7a96ef1ba0'
  AND status = 'PLACED'
RETURNING id, action, status, broker_order_id;

COMMIT;

-----------------------------------
below query for find SHA code of any strategy

SELECT
    s.id AS strategy_id,
    s.name AS strategy_name,
    encode(
        digest(
            convert_to(s.parameters->>'source_code', 'UTF8'),
            'sha256'
        ),
        'hex'
    ) AS source_sha256,
    s.parameters->>'source_code_sha256' AS stored_sha256
FROM strategies s
WHERE s.name ILIKE '%Supply and Demand S&R V6.4%'
  AND NULLIF(s.parameters->>'source_code', '') IS NOT NULL;