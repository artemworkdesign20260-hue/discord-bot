-- Revalidate the assignment-history schema before later broker migrations rely on it.
-- Dedicated broker database only. NEVER apply to Grox production Neon.
-- This migration validates structure; it does not create or alter runtime resources.
BEGIN;

DO $assignment_history_schema$
DECLARE
    required_column RECORD;
    actual_type TEXT;
    actual_not_null BOOLEAN;
    actual_attnum SMALLINT;
    required_check RECORD;
    actual_definition TEXT;
    job_id_attnum SMALLINT;
    attempt_count_attnum SMALLINT;
    worker_id_attnum SMALLINT;
    job_table_oid OID := to_regclass('public.sandbox_broker_jobs');
    history_table_oid OID := to_regclass('public.sandbox_broker_worker_assignments');
BEGIN
    IF job_table_oid IS NULL OR history_table_oid IS NULL THEN
        RAISE EXCEPTION 'dedicated broker job and assignment history tables are required';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_class relation
        WHERE relation.oid = history_table_oid
          AND (relation.relkind <> 'r' OR relation.relrowsecurity)
    ) THEN
        RAISE EXCEPTION 'worker assignment history must be a plain table without RLS';
    END IF;

    FOR required_column IN
        SELECT * FROM (VALUES
            ('job_id', 'text'),
            ('tenant_id', 'text'),
            ('attempt_count', 'integer'),
            ('worker_id', 'text'),
            ('lease_revision', 'bigint'),
            ('artifact_sha256', 'character(64)'),
            ('platform', 'text'),
            ('qa_profile', 'text'),
            ('runner_image_digest', 'character(64)'),
            ('assigned_at', 'timestamp with time zone'),
            ('lease_deadline_at', 'timestamp with time zone')
        ) AS expected(column_name, data_type)
    LOOP
        SELECT pg_catalog.format_type(attribute.atttypid, attribute.atttypmod),
               attribute.attnotnull,
               attribute.attnum
        INTO actual_type, actual_not_null, actual_attnum
        FROM pg_catalog.pg_attribute attribute
        WHERE attribute.attrelid = history_table_oid
          AND attribute.attname = required_column.column_name
          AND attribute.attnum > 0
          AND NOT attribute.attisdropped;

        IF actual_type IS DISTINCT FROM required_column.data_type
           OR actual_not_null IS DISTINCT FROM TRUE THEN
            RAISE EXCEPTION 'worker assignment history column has invalid type or nullability: %',
                required_column.column_name;
        END IF;

        IF required_column.column_name = 'job_id' THEN
            job_id_attnum := actual_attnum;
        ELSIF required_column.column_name = 'attempt_count' THEN
            attempt_count_attnum := actual_attnum;
        ELSIF required_column.column_name = 'worker_id' THEN
            worker_id_attnum := actual_attnum;
        END IF;
    END LOOP;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'p'
          AND constraint_row.convalidated
          AND constraint_row.conkey = ARRAY[job_id_attnum, attempt_count_attnum]::SMALLINT[]
    ) THEN
        RAISE EXCEPTION 'worker assignment history requires primary key (job_id, attempt_count)';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'u'
          AND constraint_row.convalidated
          AND constraint_row.conkey = ARRAY[worker_id_attnum]::SMALLINT[]
    ) THEN
        RAISE EXCEPTION 'worker assignment history requires unique worker_id';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.confrelid = job_table_oid
          AND constraint_row.contype = 'f'
          AND constraint_row.convalidated
          AND constraint_row.conkey = ARRAY[job_id_attnum]::SMALLINT[]
          AND constraint_row.confkey = ARRAY[
              (SELECT attribute.attnum
               FROM pg_catalog.pg_attribute attribute
               WHERE attribute.attrelid = job_table_oid
                 AND attribute.attname = 'job_id'
                 AND attribute.attnum > 0
                 AND NOT attribute.attisdropped)
          ]::SMALLINT[]
          AND constraint_row.confdeltype = 'r'
    ) THEN
        RAISE EXCEPTION 'worker assignment history requires RESTRICT foreign key to broker jobs';
    END IF;

    FOR required_check IN
        SELECT * FROM (VALUES
            ('sandbox_broker_worker_assignments_tenant_id_check', '(tenant_id~''^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}'),
            ('sandbox_broker_worker_assignments_attempt_count_check', '(attempt_count>=1)'),
            ('sandbox_broker_worker_assignments_worker_id_check', '(worker_id~''^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision>=1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256~''^[0-9a-f]{64}'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform=''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile=''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest~''^[0-9a-f]{64}'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at<=lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_attempt_count_check', '(attempt_count >= 1)'),
            ('sandbox_broker_worker_assignments_worker_id_check', '(worker_id ~ ''^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$''::text)'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision >= 1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256 ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision >= 1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256 ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_attempt_count_check', '(attempt_count >= 1)'),
            ('sandbox_broker_worker_assignments_worker_id_check', '(worker_id ~ ''^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$''::text)'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision >= 1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256 ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_attempt_count_check', '(attempt_count >= 1)'),
            ('sandbox_broker_worker_assignments_worker_id_check', '(worker_id ~ ''^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$''::text)'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision >= 1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256 ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision >= 1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256 ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_attempt_count_check', '(attempt_count >= 1)'),
            ('sandbox_broker_worker_assignments_worker_id_check', '(worker_id ~ ''^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$''::text)'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision >= 1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256 ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_attempt_count_check', '(attempt_count >= 1)'),
            ('sandbox_broker_worker_assignments_worker_id_check', '(worker_id ~ ''^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$''::text)'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision >= 1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256 ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision >= 1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256 ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_attempt_count_check', '(attempt_count >= 1)'),
            ('sandbox_broker_worker_assignments_worker_id_check', '(worker_id ~ ''^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$''::text)'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision >= 1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256 ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_attempt_count_check', '(attempt_count >= 1)'),
            ('sandbox_broker_worker_assignments_worker_id_check', '(worker_id ~ ''^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$''::text)'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision >= 1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256 ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision >= 1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256 ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
'::text)'),
            ('sandbox_broker_worker_assignments_attempt_count_check', '(attempt_count >= 1)'),
            ('sandbox_broker_worker_assignments_worker_id_check', '(worker_id ~ ''^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$''::text)'),
            ('sandbox_broker_worker_assignments_lease_revision_check', '(lease_revision >= 1)'),
            ('sandbox_broker_worker_assignments_artifact_sha256_check', '(artifact_sha256 ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_platform_check', '(platform = ''Discord''::text)'),
            ('sandbox_broker_worker_assignments_qa_profile_check', '(qa_profile = ''discord-offline-v1''::text)'),
            ('sandbox_broker_worker_assignments_runner_image_digest_check', '(runner_image_digest ~ ''^[0-9a-f]{64}$''::text)'),
            ('sandbox_broker_worker_assignments_check', '(assigned_at <= lease_deadline_at)')
        ) AS expected(constraint_name, expected_expression)
    LOOP
        SELECT pg_catalog.regexp_replace(
                   pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid),
                   '[[:space:]]+', '', 'g'
               )
        INTO actual_definition
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.conname = required_check.constraint_name
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated;

        IF actual_definition IS DISTINCT FROM required_check.expected_expression THEN
            RAISE EXCEPTION 'worker assignment history constraint has unexpected definition: %, actual=%, expected=%',
                required_check.constraint_name, actual_definition, required_check.expected_expression;
        END IF;
    END LOOP;

    IF (
        SELECT count(*)
        FROM pg_catalog.pg_constraint constraint_row
        WHERE constraint_row.conrelid = history_table_oid
          AND constraint_row.contype = 'c'
          AND constraint_row.convalidated
    ) < 9 THEN
        RAISE EXCEPTION 'worker assignment history is missing required identity and lifecycle checks';
    END IF;
END;
$assignment_history_schema$;

COMMIT;
