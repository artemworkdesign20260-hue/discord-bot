              ON actual.table_name = required.table_name
             AND actual.column_name = required.column_name
            WHERE actual.table_schema = 'public'
            """
        )
        if int(ledger_column_count or 0) != len(required_ledger_columns):
            raise RuntimeError(
                "Grox database is missing or has an incomplete provider operation ledger. "
                "Run migrations/2026-12-22-order-operation-ledger.sql as the database owner "
                "before deploying this runtime."
            )
        has_ledger_operation_key_constraint = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_catalog.pg_constraint
                WHERE conrelid = 'public.grox_order_operations'::regclass
                  AND contype = 'u'
                  AND pg_get_constraintdef(oid) = 'UNIQUE (order_id, operation_key)'
            )
            """
        )
        if not has_ledger_operation_key_constraint:
            raise RuntimeError(
                "Grox database provider operation ledger is missing its unique "
                "(order_id, operation_key) constraint. Re-run "
                "migrations/2026-12-22-order-operation-ledger.sql as the database owner."
            )

        has_ledger_state_attempt_constraint = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_catalog.pg_constraint
                WHERE conrelid = 'public.grox_order_operations'::regclass
                  AND conname = 'grox_order_operations_state_attempt_consistency'
                  AND contype = 'c'
                  AND pg_get_constraintdef(oid) ILIKE '%state = ''PLANNED''%'
                  AND pg_get_constraintdef(oid) ILIKE '%attempt_count = 0%'
                  AND pg_get_constraintdef(oid) ILIKE '%submission_possible_at IS NULL%'
            )
            """
        )
        if not has_ledger_state_attempt_constraint:
            raise RuntimeError(
                "Grox database provider operation ledger is missing the PLANNED-state "
                "attempt/timestamp consistency constraint. Re-run "
                "migrations/2026-12-22-order-operation-ledger.sql as the database owner."
            )
        required_ledger_triggers = (
            ("grox_order_operations", "grox_order_operations_record_attempt"),
            ("grox_order_operations", "grox_order_operations_immutable_update"),
            ("grox_order_operations", "grox_order_operations_no_delete"),
            ("grox_order_operation_observations", "grox_order_operation_observations_no_update"),
            ("grox_order_operation_attempts", "grox_order_operation_attempts_no_update"),
        )
        ledger_trigger_count = await connection.fetchval(
            """
            SELECT COUNT(*)
            FROM (
                VALUES
                    ('grox_order_operations', 'grox_order_operations_record_attempt'),