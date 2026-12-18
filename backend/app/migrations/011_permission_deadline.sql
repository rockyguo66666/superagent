-- Permission cards carry a deadline: a pending request the boss does not
-- answer in time becomes a rejection (schema v11).
ALTER TABLE position_permissions ADD COLUMN expires_at TEXT;
