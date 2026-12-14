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
