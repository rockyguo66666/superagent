-- Per-agent model whitelist and the model chosen per task / chat turn (v6).

ALTER TABLE agents ADD COLUMN models_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE tasks ADD COLUMN model TEXT;
ALTER TABLE position_turns ADD COLUMN model TEXT;
