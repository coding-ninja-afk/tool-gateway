CREATE TABLE IF NOT EXISTS tools (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL UNIQUE CHECK (btrim(name) <> ''),
    url text NOT NULL,
    input_schema jsonb NOT NULL CHECK (jsonb_typeof(input_schema) = 'object'),
    output_schema jsonb NOT NULL CHECK (jsonb_typeof(output_schema) = 'object'),
    timeout_seconds double precision NOT NULL CHECK (timeout_seconds > 0),
    max_concurrency integer NOT NULL CHECK (max_concurrency > 0),
    supports_idempotency boolean NOT NULL,
    filters text[] NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    agent_id text PRIMARY KEY CHECK (btrim(agent_id) <> '')
);

CREATE TABLE IF NOT EXISTS agent_permissions (
    agent_id text REFERENCES agents ON DELETE CASCADE,
    tool_id bigint REFERENCES tools ON DELETE CASCADE,
    PRIMARY KEY (agent_id, tool_id)
);

CREATE TABLE IF NOT EXISTS rate_limits (
    agent_id text REFERENCES agents ON DELETE CASCADE,
    tool_id bigint REFERENCES tools ON DELETE CASCADE,
    window_start timestamptz NOT NULL,
    used integer NOT NULL CHECK (used > 0),
    PRIMARY KEY (agent_id, tool_id, window_start)
);

CREATE TABLE IF NOT EXISTS calls (
    call_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id text NOT NULL REFERENCES agents,
    tool_id bigint NOT NULL REFERENCES tools,
    idempotency_key text NOT NULL,
    input jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('pending', 'running', 'succeeded', 'failed', 'unknown')),
    attempts integer NOT NULL DEFAULT 0,
    http_status integer,
    response jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    UNIQUE (agent_id, idempotency_key)
);

-- Existing single-attempt calls had no retry allowance.
ALTER TABLE calls ADD COLUMN IF NOT EXISTS max_attempts integer NOT NULL DEFAULT 1
    CHECK (max_attempts > 0);

CREATE TABLE IF NOT EXISTS audit_head (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    sequence bigint NOT NULL,
    current_hash text NOT NULL
);
INSERT INTO audit_head (sequence, current_hash)
VALUES (0, repeat('0', 64)) ON CONFLICT DO NOTHING;

-- History must survive cleanup of the operational calls, agents and tools.
CREATE TABLE IF NOT EXISTS audit_events (
    sequence bigint PRIMARY KEY,
    call_id uuid,
    event_data jsonb NOT NULL,
    previous_hash text NOT NULL,
    current_hash text NOT NULL
);
