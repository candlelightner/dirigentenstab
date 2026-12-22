-- One counter for everything the owner's escalation list shows, so tabs re-read it only after a change.
CREATE TABLE IF NOT EXISTS escalation_version(n INTEGER NOT NULL);
INSERT INTO escalation_version SELECT 0 WHERE NOT EXISTS(SELECT 1 FROM escalation_version);
CREATE TRIGGER IF NOT EXISTS escalation_added AFTER INSERT ON escalation_requests BEGIN UPDATE escalation_version SET n=n+1; END;
CREATE TRIGGER IF NOT EXISTS escalation_changed AFTER UPDATE ON escalation_requests BEGIN UPDATE escalation_version SET n=n+1; END;
CREATE TRIGGER IF NOT EXISTS escalation_removed AFTER DELETE ON escalation_requests BEGIN UPDATE escalation_version SET n=n+1; END;
CREATE TRIGGER IF NOT EXISTS escalation_agent_changed AFTER UPDATE OF name,domain_id ON agents BEGIN UPDATE escalation_version SET n=n+1; END;
ALTER TABLE agents ADD COLUMN max_output_tokens INTEGER;
