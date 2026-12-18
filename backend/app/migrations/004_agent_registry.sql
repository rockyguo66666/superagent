-- Split org positions from the callable agent registry (schema v4).

ALTER TABLE agents ADD COLUMN is_position INTEGER NOT NULL DEFAULT 1;
ALTER TABLE agents ADD COLUMN bindable INTEGER NOT NULL DEFAULT 0;
