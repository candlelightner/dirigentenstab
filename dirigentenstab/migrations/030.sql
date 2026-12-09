CREATE TABLE queued_messages (
 id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
 created REAL NOT NULL, content BLOB NOT NULL
);
CREATE INDEX queued_messages_conversation ON queued_messages(conversation_id, created);
