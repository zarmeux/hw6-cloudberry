-- Template rendered by scripts/run.py. Run with psql ON_ERROR_STOP=1.
BEGIN;
SET LOCAL search_path = pg_catalog;
SET LOCAL DateStyle TO 'ISO, YMD';

SELECT current_user = @TEAM@ AND current_database() = 'idp' AS ok \gset
\if :ok
\else
    \echo ERROR: unexpected user or database
    SELECT 1 / 0;
\endif

SELECT 'HW6_SESSION ' || json_build_object('db_user', current_user,
                                            'database', current_database())::text;

CREATE READABLE EXTERNAL TABLE @EXT@ (
    @EXT_FIELDS@
)
LOCATION (@URI@)
FORMAT 'CSV'@CSV_OPTIONS@
ENCODING 'UTF8';

SELECT count(*) AS ext_rows, count(*) = @EXPECTED@ AS ok FROM @EXT@ \gset
\if :ok
\else
    \echo ERROR: external row count differs from the CSV :ext_rows
    SELECT 1 / 0;
\endif

@REPLACE@

CREATE TABLE @TAXI@ (
    @TAXI_FIELDS@
) DISTRIBUTED BY (pickup_at, pickup_zone_id);

INSERT INTO @TAXI@
SELECT
    @SELECT_FIELDS@
FROM @EXT@ AS e;

SELECT count(*) AS taxi_rows, count(*) = @EXPECTED@ AS ok FROM @TAXI@ \gset
\if :ok
\else
    \echo ERROR: internal row count differs from the CSV :taxi_rows
    SELECT 1 / 0;
\endif

SELECT 'HW6_COUNTS ' || json_build_object('external_rows', :ext_rows::bigint,
                                           'internal_rows', :taxi_rows::bigint)::text;

WITH by_segment AS (
    SELECT gp_segment_id AS segment, count(*) AS rows
    FROM @TAXI@
    GROUP BY gp_segment_id
)
SELECT COALESCE(json_agg(s ORDER BY segment)::text, '[]') AS segment_json,
       COALESCE(array_agg(segment ORDER BY segment) = ARRAY[0, 1]
           AND sum(rows) = @EXPECTED@
           AND max(rows)::numeric / NULLIF(min(rows), 0) <= 2, false) AS ok
FROM by_segment AS s \gset
\echo HW6_SEGMENTS :segment_json
\if :ok
\else
    \echo ERROR: expected segments 0 and 1, total = input and max/min <= 2
    SELECT 1 / 0;
\endif

-- Reject ambiguous keys before joining, to avoid artificially inflating counts.
SELECT NOT EXISTS (
    SELECT 1 FROM public.taxi_zones
    WHERE @ZONE_ID@ IS NOT NULL
    GROUP BY @ZONE_ID@::numeric
    HAVING count(*) > 1
) AS ok \gset
\if :ok
\else
    \echo ERROR: public.taxi_zones contains duplicate zone identifiers
    SELECT 1 / 0;
\endif

WITH coverage AS (
    SELECT count(z.@ZONE_ID@) AS matched, count(*) - count(z.@ZONE_ID@) AS unmatched
    FROM @TAXI@ AS t
    LEFT JOIN public.taxi_zones AS z ON t.pickup_zone_id = z.@ZONE_ID@::numeric
)
SELECT row_to_json(coverage)::text AS join_json, matched > 0 AS ok FROM coverage \gset
\echo HW6_JOIN :join_json
\if :ok
\else
    \echo ERROR: no taxi rows match public.taxi_zones
    SELECT 1 / 0;
\endif

-- Analytics 1: the daily demand profile, pooled across days.
WITH hours AS (
    SELECT extract(hour FROM pickup_at)::integer AS pickup_hour,
           count(*) AS trips, sum(total_amount) AS revenue_usd,
           round(avg(trip_distance), 3) AS avg_distance_mi
    FROM @TAXI@
    GROUP BY 1
)
SELECT 'HW6_HOURS ' || json_agg(h ORDER BY pickup_hour)::text FROM hours AS h;

-- Analytics 2: busiest named pickup zones; unmatched rides are counted above.
WITH top_zones AS (
    SELECT z.@ZONE_BOROUGH@::text AS borough, z.@ZONE_NAME@::text AS zone,
           count(*) AS trips, sum(t.total_amount) AS revenue_usd
    FROM @TAXI@ AS t
    JOIN public.taxi_zones AS z ON t.pickup_zone_id = z.@ZONE_ID@::numeric
    GROUP BY 1, 2
    ORDER BY trips DESC, borough, zone
    LIMIT 10
)
SELECT 'HW6_ZONES ' || json_agg(z ORDER BY trips DESC, borough, zone)::text FROM top_zones AS z;

CREATE TABLE @DAILY@ AS
SELECT pickup_at::date AS pickup_day,
       count(*) AS trips,
       sum(total_amount) AS revenue_usd,
       round(avg(trip_distance), 3) AS avg_distance_mi
FROM @TAXI@
GROUP BY 1
DISTRIBUTED BY (pickup_day);

SELECT COALESCE(sum(trips) = @EXPECTED@, false)
       AND sum(revenue_usd) IS NOT DISTINCT FROM
           (SELECT sum(total_amount) FROM @TAXI@) AS ok
FROM @DAILY@ \gset
\if :ok
\else
    \echo ERROR: the daily aggregate does not reconcile with the fact table
    SELECT 1 / 0;
\endif

SELECT 'HW6_DAILY ' || json_agg(d ORDER BY pickup_day)::text FROM @DAILY@ AS d;

ANALYZE @TAXI@;
ANALYZE @DAILY@;
DROP EXTERNAL TABLE @EXT@;

SELECT 'HW6_EXTERNAL ' || (to_regclass(@EXT_LITERAL@) IS NULL)::text;
COMMIT;
SELECT 'HW6_COMMITTED true';
