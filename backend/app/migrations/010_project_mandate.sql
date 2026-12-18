-- A project's 立项书: goal, reason, KPI, acceptance criteria (schema v10).
-- Empty text means the project is not mandated yet; the dispatcher holds its
-- first task until the boss (or the CEO relaying the boss's answer) fills them.
-- seed_projects only touches lead_id/name/updated_at, so mandates survive reseeding.
ALTER TABLE projects ADD COLUMN goal TEXT NOT NULL DEFAULT '';
ALTER TABLE projects ADD COLUMN reason TEXT NOT NULL DEFAULT '';
ALTER TABLE projects ADD COLUMN kpi TEXT NOT NULL DEFAULT '';
ALTER TABLE projects ADD COLUMN acceptance_criteria TEXT NOT NULL DEFAULT '';
