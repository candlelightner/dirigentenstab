CREATE INDEX IF NOT EXISTS audit_actor_created ON audit(actor, created);
CREATE INDEX IF NOT EXISTS audit_target_created ON audit(target, created);
CREATE INDEX IF NOT EXISTS escalation_requests_human_status ON escalation_requests(human_id, status);
CREATE INDEX IF NOT EXISTS escalation_requests_conversation ON escalation_requests(conversation_id);
CREATE INDEX IF NOT EXISTS chat_runs_updated ON chat_runs(updated);
CREATE INDEX IF NOT EXISTS chat_runs_agent_status ON chat_runs(agent_id, status);
CREATE TABLE IF NOT EXISTS inflight_deploys (id TEXT PRIMARY KEY, expires REAL NOT NULL);
