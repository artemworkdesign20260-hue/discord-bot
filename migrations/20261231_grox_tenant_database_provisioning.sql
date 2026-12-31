-- Tenant database provisioning ledger for generated Bot 2 projects.
-- Run once as the Grox database owner after migrations/001_grox_database.sql.
-- This migration records resource identity and recovery state only. It MUST NOT
-- store Neon API keys, PostgreSQL passwords, connection strings, or raw secrets.
-- It is intentionally not applied to production by this change.

BEGIN;

CREATE TABLE IF NOT EXISTS public.grox_tenant_database_provisioning (
    order_id BIGINT PRIMARY KEY
        REFERENCES public.grox_orders(order_id) ON DELETE RESTRICT,
    tenant_key TEXT NOT NULL UNIQUE
        CHECK (tenant_key ~ '^grox-order-[0-9]+-[0-9a-f]{12}$'),
    provider TEXT NOT NULL DEFAULT 'neon'
        CHECK (provider = 'neon'),
    status TEXT NOT NULL DEFAULT 'requested'
        CHECK (status IN (
            'requested',
            'creating',
            'project_created',
            'credential_ready',
            'ready',
            'retryable_error',
            'needs_reconciliation',
            'cleanup_pending',
            'deleted'
        )),
    neon_org_id TEXT NOT NULL,
    neon_project_name TEXT NOT NULL UNIQUE,
    neon_project_id TEXT UNIQUE,
    neon_region_id TEXT NOT NULL,
    neon_branch_id TEXT,
    neon_operation_ids JSONB NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(neon_operation_ids) = 'array'),
    credential_operation_ids JSONB NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(credential_operation_ids) = 'array'),
    database_name TEXT NOT NULL DEFAULT 'neondb',
    runtime_role_name TEXT,
    render_service_id TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0
        CHECK (attempt_count >= 0),
    lease_token UUID,
    lease_expires_at TIMESTAMPTZ,
    create_attempted_at TIMESTAMPTZ,
    last_error_code TEXT
        CHECK (last_error_code IS NULL OR last_error_code ~ '^[A-Z0-9_]{1,64}$'),
    project_created_at TIMESTAMPTZ,
    credential_ready_at TIMESTAMPTZ,
    ready_at TIMESTAMPTZ,
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK (tenant_key = neon_project_name),
    CHECK (runtime_role_name IS NULL OR (length(runtime_role_name) BETWEEN 1 AND 63 AND left(runtime_role_name, 1) >= 'a' AND left(runtime_role_name, 1) <= 'z' AND runtime_role_name = lower(runtime_role_name) AND runtime_role_name !~ '[^a-z0-9_]')),
    CHECK (render_service_id IS NULL OR (length(render_service_id) BETWEEN 12 AND 84 AND left(render_service_id, 4) = 'srv-' AND substring(render_service_id, 5) !~ '[^A-Za-z0-9-]')),
    CHECK (
        status <> 'creating' OR create_attempted_at IS NOT NULL
    ),
    CHECK (
        status <> 'requested' OR create_attempted_at IS NULL
    ),
    CHECK (
        (lease_token IS NULL AND lease_expires_at IS NULL)
        OR
        (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CHECK (
        status NOT IN ('project_created', 'credential_ready', 'ready')
        OR neon_project_id IS NOT NULL
    ),
    CHECK (
        status NOT IN ('credential_ready', 'ready')
        OR (neon_branch_id IS NOT NULL AND runtime_role_name IS NOT NULL)
    ),
    CHECK (
        status <> 'credential_ready'
        OR (render_service_id IS NOT NULL AND credential_ready_at IS NOT NULL)
    ),
    CHECK (
        status NOT IN ('credential_ready', 'ready')
        OR (credential_ready_at IS NOT NULL AND credential_operation_ids <> '[]'::jsonb)
    ),
    CHECK (
        status <> 'ready'
        OR (render_service_id IS NOT NULL AND ready_at IS NOT NULL)
    ),
    CHECK (
        status <> 'deleted'
        OR (deleted_at IS NOT NULL AND lease_token IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_reconcile_idx
    ON public.grox_tenant_database_provisioning (updated_at)
    WHERE status IN (
        'creating',
        'project_created',
        'credential_ready',
        'retryable_error',
        'needs_reconciliation',
        'cleanup_pending'
    );

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_lease_idx
    ON public.grox_tenant_database_provisioning (lease_expires_at)
    WHERE lease_token IS NOT NULL;

GRANT SELECT, INSERT, UPDATE
    ON TABLE public.grox_tenant_database_provisioning TO grox_runtime;

COMMIT;
),
    render_service_id TEXT
        CHECK (render_service_id IS NULL OR render_service_id ~ '^srv-[A-Za-z0-9-]{8,80}    attempt_count INTEGER NOT NULL DEFAULT 0
        CHECK (attempt_count >= 0),
    lease_token UUID,
    lease_expires_at TIMESTAMPTZ,
    create_attempted_at TIMESTAMPTZ,
    last_error_code TEXT
        CHECK (last_error_code IS NULL OR last_error_code ~ '^[A-Z0-9_]{1,64}$'),
    project_created_at TIMESTAMPTZ,
    credential_ready_at TIMESTAMPTZ,
    ready_at TIMESTAMPTZ,
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK (tenant_key = neon_project_name),
    CHECK (
        status <> 'creating' OR create_attempted_at IS NOT NULL
    ),
    CHECK (
        status <> 'requested' OR create_attempted_at IS NULL
    ),
    CHECK (
        (lease_token IS NULL AND lease_expires_at IS NULL)
        OR
        (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CHECK (
        status NOT IN ('project_created', 'credential_ready', 'ready')
        OR neon_project_id IS NOT NULL
    ),
    CHECK (
        status NOT IN ('credential_ready', 'ready')
        OR (neon_branch_id IS NOT NULL AND runtime_role_name IS NOT NULL)
    ),
    CHECK (
        status <> 'ready'
        OR (render_service_id IS NOT NULL AND ready_at IS NOT NULL)
    ),
    CHECK (
        status <> 'deleted'
        OR (deleted_at IS NOT NULL AND lease_token IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_reconcile_idx
    ON public.grox_tenant_database_provisioning (updated_at)
    WHERE status IN (
        'creating',
        'project_created',
        'credential_ready',
        'retryable_error',
        'needs_reconciliation',
        'cleanup_pending'
    );

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_lease_idx
    ON public.grox_tenant_database_provisioning (lease_expires_at)
    WHERE lease_token IS NOT NULL;

GRANT SELECT, INSERT, UPDATE
    ON TABLE public.grox_tenant_database_provisioning TO grox_runtime;

COMMIT;
),
    attempt_count INTEGER NOT NULL DEFAULT 0
        CHECK (attempt_count >= 0),
    lease_token UUID,
    lease_expires_at TIMESTAMPTZ,
    create_attempted_at TIMESTAMPTZ,
    last_error_code TEXT
        CHECK (last_error_code IS NULL OR last_error_code ~ '^[A-Z0-9_]{1,64}$'),
    project_created_at TIMESTAMPTZ,
    credential_ready_at TIMESTAMPTZ,
    ready_at TIMESTAMPTZ,
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK (tenant_key = neon_project_name),
    CHECK (
        status <> 'creating' OR create_attempted_at IS NOT NULL
    ),
    CHECK (
        status <> 'requested' OR create_attempted_at IS NULL
    ),
    CHECK (
        (lease_token IS NULL AND lease_expires_at IS NULL)
        OR
        (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CHECK (
        status NOT IN ('project_created', 'credential_ready', 'ready')
        OR neon_project_id IS NOT NULL
    ),
    CHECK (
        status NOT IN ('credential_ready', 'ready')
        OR (neon_branch_id IS NOT NULL AND runtime_role_name IS NOT NULL)
    ),
    CHECK (
        status <> 'ready'
        OR (render_service_id IS NOT NULL AND ready_at IS NOT NULL)
    ),
    CHECK (
        status <> 'deleted'
        OR (deleted_at IS NOT NULL AND lease_token IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_reconcile_idx
    ON public.grox_tenant_database_provisioning (updated_at)
    WHERE status IN (
        'creating',
        'project_created',
        'credential_ready',
        'retryable_error',
        'needs_reconciliation',
        'cleanup_pending'
    );

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_lease_idx
    ON public.grox_tenant_database_provisioning (lease_expires_at)
    WHERE lease_token IS NOT NULL;

GRANT SELECT, INSERT, UPDATE
    ON TABLE public.grox_tenant_database_provisioning TO grox_runtime;

COMMIT;
 AND length(runtime_role_name) <= 63)),
    CHECK (render_service_id IS NULL OR (render_service_id ~ '^srv-[A-Za-z0-9-]+    CHECK (
        status <> 'creating' OR create_attempted_at IS NOT NULL
    ),
    CHECK (
        status <> 'requested' OR create_attempted_at IS NULL
    ),
    CHECK (
        (lease_token IS NULL AND lease_expires_at IS NULL)
        OR
        (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CHECK (
        status NOT IN ('project_created', 'credential_ready', 'ready')
        OR neon_project_id IS NOT NULL
    ),
    CHECK (
        status NOT IN ('credential_ready', 'ready')
        OR (neon_branch_id IS NOT NULL AND runtime_role_name IS NOT NULL)
    ),
    CHECK (
        status <> 'credential_ready'
        OR (render_service_id IS NOT NULL AND credential_ready_at IS NOT NULL)
    ),
    CHECK (
        status NOT IN ('credential_ready', 'ready')
        OR (credential_ready_at IS NOT NULL AND credential_operation_ids <> '[]'::jsonb)
    ),
    CHECK (
        status <> 'ready'
        OR (render_service_id IS NOT NULL AND ready_at IS NOT NULL)
    ),
    CHECK (
        status <> 'deleted'
        OR (deleted_at IS NOT NULL AND lease_token IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_reconcile_idx
    ON public.grox_tenant_database_provisioning (updated_at)
    WHERE status IN (
        'creating',
        'project_created',
        'credential_ready',
        'retryable_error',
        'needs_reconciliation',
        'cleanup_pending'
    );

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_lease_idx
    ON public.grox_tenant_database_provisioning (lease_expires_at)
    WHERE lease_token IS NOT NULL;

GRANT SELECT, INSERT, UPDATE
    ON TABLE public.grox_tenant_database_provisioning TO grox_runtime;

COMMIT;
),
    render_service_id TEXT
        CHECK (render_service_id IS NULL OR render_service_id ~ '^srv-[A-Za-z0-9-]{8,80}    attempt_count INTEGER NOT NULL DEFAULT 0
        CHECK (attempt_count >= 0),
    lease_token UUID,
    lease_expires_at TIMESTAMPTZ,
    create_attempted_at TIMESTAMPTZ,
    last_error_code TEXT
        CHECK (last_error_code IS NULL OR last_error_code ~ '^[A-Z0-9_]{1,64}$'),
    project_created_at TIMESTAMPTZ,
    credential_ready_at TIMESTAMPTZ,
    ready_at TIMESTAMPTZ,
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK (tenant_key = neon_project_name),
    CHECK (
        status <> 'creating' OR create_attempted_at IS NOT NULL
    ),
    CHECK (
        status <> 'requested' OR create_attempted_at IS NULL
    ),
    CHECK (
        (lease_token IS NULL AND lease_expires_at IS NULL)
        OR
        (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CHECK (
        status NOT IN ('project_created', 'credential_ready', 'ready')
        OR neon_project_id IS NOT NULL
    ),
    CHECK (
        status NOT IN ('credential_ready', 'ready')
        OR (neon_branch_id IS NOT NULL AND runtime_role_name IS NOT NULL)
    ),
    CHECK (
        status <> 'ready'
        OR (render_service_id IS NOT NULL AND ready_at IS NOT NULL)
    ),
    CHECK (
        status <> 'deleted'
        OR (deleted_at IS NOT NULL AND lease_token IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_reconcile_idx
    ON public.grox_tenant_database_provisioning (updated_at)
    WHERE status IN (
        'creating',
        'project_created',
        'credential_ready',
        'retryable_error',
        'needs_reconciliation',
        'cleanup_pending'
    );

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_lease_idx
    ON public.grox_tenant_database_provisioning (lease_expires_at)
    WHERE lease_token IS NOT NULL;

GRANT SELECT, INSERT, UPDATE
    ON TABLE public.grox_tenant_database_provisioning TO grox_runtime;

COMMIT;
),
    attempt_count INTEGER NOT NULL DEFAULT 0
        CHECK (attempt_count >= 0),
    lease_token UUID,
    lease_expires_at TIMESTAMPTZ,
    create_attempted_at TIMESTAMPTZ,
    last_error_code TEXT
        CHECK (last_error_code IS NULL OR last_error_code ~ '^[A-Z0-9_]{1,64}$'),
    project_created_at TIMESTAMPTZ,
    credential_ready_at TIMESTAMPTZ,
    ready_at TIMESTAMPTZ,
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK (tenant_key = neon_project_name),
    CHECK (
        status <> 'creating' OR create_attempted_at IS NOT NULL
    ),
    CHECK (
        status <> 'requested' OR create_attempted_at IS NULL
    ),
    CHECK (
        (lease_token IS NULL AND lease_expires_at IS NULL)
        OR
        (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CHECK (
        status NOT IN ('project_created', 'credential_ready', 'ready')
        OR neon_project_id IS NOT NULL
    ),
    CHECK (
        status NOT IN ('credential_ready', 'ready')
        OR (neon_branch_id IS NOT NULL AND runtime_role_name IS NOT NULL)
    ),
    CHECK (
        status <> 'ready'
        OR (render_service_id IS NOT NULL AND ready_at IS NOT NULL)
    ),
    CHECK (
        status <> 'deleted'
        OR (deleted_at IS NOT NULL AND lease_token IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_reconcile_idx
    ON public.grox_tenant_database_provisioning (updated_at)
    WHERE status IN (
        'creating',
        'project_created',
        'credential_ready',
        'retryable_error',
        'needs_reconciliation',
        'cleanup_pending'
    );

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_lease_idx
    ON public.grox_tenant_database_provisioning (lease_expires_at)
    WHERE lease_token IS NOT NULL;

GRANT SELECT, INSERT, UPDATE
    ON TABLE public.grox_tenant_database_provisioning TO grox_runtime;

COMMIT;
 AND length(render_service_id) BETWEEN 12 AND 84)),
    CHECK (
        status <> 'creating' OR create_attempted_at IS NOT NULL
    ),
    CHECK (
        status <> 'requested' OR create_attempted_at IS NULL
    ),
    CHECK (
        (lease_token IS NULL AND lease_expires_at IS NULL)
        OR
        (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CHECK (
        status NOT IN ('project_created', 'credential_ready', 'ready')
        OR neon_project_id IS NOT NULL
    ),
    CHECK (
        status NOT IN ('credential_ready', 'ready')
        OR (neon_branch_id IS NOT NULL AND runtime_role_name IS NOT NULL)
    ),
    CHECK (
        status <> 'credential_ready'
        OR (render_service_id IS NOT NULL AND credential_ready_at IS NOT NULL)
    ),
    CHECK (
        status NOT IN ('credential_ready', 'ready')
        OR (credential_ready_at IS NOT NULL AND credential_operation_ids <> '[]'::jsonb)
    ),
    CHECK (
        status <> 'ready'
        OR (render_service_id IS NOT NULL AND ready_at IS NOT NULL)
    ),
    CHECK (
        status <> 'deleted'
        OR (deleted_at IS NOT NULL AND lease_token IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_reconcile_idx
    ON public.grox_tenant_database_provisioning (updated_at)
    WHERE status IN (
        'creating',
        'project_created',
        'credential_ready',
        'retryable_error',
        'needs_reconciliation',
        'cleanup_pending'
    );

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_lease_idx
    ON public.grox_tenant_database_provisioning (lease_expires_at)
    WHERE lease_token IS NOT NULL;

GRANT SELECT, INSERT, UPDATE
    ON TABLE public.grox_tenant_database_provisioning TO grox_runtime;

COMMIT;
),
    render_service_id TEXT
        CHECK (render_service_id IS NULL OR render_service_id ~ '^srv-[A-Za-z0-9-]{8,80}    attempt_count INTEGER NOT NULL DEFAULT 0
        CHECK (attempt_count >= 0),
    lease_token UUID,
    lease_expires_at TIMESTAMPTZ,
    create_attempted_at TIMESTAMPTZ,
    last_error_code TEXT
        CHECK (last_error_code IS NULL OR last_error_code ~ '^[A-Z0-9_]{1,64}$'),
    project_created_at TIMESTAMPTZ,
    credential_ready_at TIMESTAMPTZ,
    ready_at TIMESTAMPTZ,
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK (tenant_key = neon_project_name),
    CHECK (
        status <> 'creating' OR create_attempted_at IS NOT NULL
    ),
    CHECK (
        status <> 'requested' OR create_attempted_at IS NULL
    ),
    CHECK (
        (lease_token IS NULL AND lease_expires_at IS NULL)
        OR
        (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CHECK (
        status NOT IN ('project_created', 'credential_ready', 'ready')
        OR neon_project_id IS NOT NULL
    ),
    CHECK (
        status NOT IN ('credential_ready', 'ready')
        OR (neon_branch_id IS NOT NULL AND runtime_role_name IS NOT NULL)
    ),
    CHECK (
        status <> 'ready'
        OR (render_service_id IS NOT NULL AND ready_at IS NOT NULL)
    ),
    CHECK (
        status <> 'deleted'
        OR (deleted_at IS NOT NULL AND lease_token IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_reconcile_idx
    ON public.grox_tenant_database_provisioning (updated_at)
    WHERE status IN (
        'creating',
        'project_created',
        'credential_ready',
        'retryable_error',
        'needs_reconciliation',
        'cleanup_pending'
    );

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_lease_idx
    ON public.grox_tenant_database_provisioning (lease_expires_at)
    WHERE lease_token IS NOT NULL;

GRANT SELECT, INSERT, UPDATE
    ON TABLE public.grox_tenant_database_provisioning TO grox_runtime;

COMMIT;
),
    attempt_count INTEGER NOT NULL DEFAULT 0
        CHECK (attempt_count >= 0),
    lease_token UUID,
    lease_expires_at TIMESTAMPTZ,
    create_attempted_at TIMESTAMPTZ,
    last_error_code TEXT
        CHECK (last_error_code IS NULL OR last_error_code ~ '^[A-Z0-9_]{1,64}$'),
    project_created_at TIMESTAMPTZ,
    credential_ready_at TIMESTAMPTZ,
    ready_at TIMESTAMPTZ,
    deleted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK (tenant_key = neon_project_name),
    CHECK (
        status <> 'creating' OR create_attempted_at IS NOT NULL
    ),
    CHECK (
        status <> 'requested' OR create_attempted_at IS NULL
    ),
    CHECK (
        (lease_token IS NULL AND lease_expires_at IS NULL)
        OR
        (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CHECK (
        status NOT IN ('project_created', 'credential_ready', 'ready')
        OR neon_project_id IS NOT NULL
    ),
    CHECK (
        status NOT IN ('credential_ready', 'ready')
        OR (neon_branch_id IS NOT NULL AND runtime_role_name IS NOT NULL)
    ),
    CHECK (
        status <> 'ready'
        OR (render_service_id IS NOT NULL AND ready_at IS NOT NULL)
    ),
    CHECK (
        status <> 'deleted'
        OR (deleted_at IS NOT NULL AND lease_token IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_reconcile_idx
    ON public.grox_tenant_database_provisioning (updated_at)
    WHERE status IN (
        'creating',
        'project_created',
        'credential_ready',
        'retryable_error',
        'needs_reconciliation',
        'cleanup_pending'
    );

CREATE INDEX IF NOT EXISTS grox_tenant_database_provisioning_lease_idx
    ON public.grox_tenant_database_provisioning (lease_expires_at)
    WHERE lease_token IS NOT NULL;

GRANT SELECT, INSERT, UPDATE
    ON TABLE public.grox_tenant_database_provisioning TO grox_runtime;

COMMIT;
