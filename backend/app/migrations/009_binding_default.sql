-- A position binding may follow the configured default (schema v9).
-- use_default = 1 means the position follows its configured default
-- application; default_agent_id records what that default is so the API and
-- UI do not need the config at read time.  use_default = 0 is an explicit pick.
ALTER TABLE position_bindings ADD COLUMN use_default INTEGER NOT NULL DEFAULT 0;
ALTER TABLE position_bindings ADD COLUMN default_agent_id TEXT;
