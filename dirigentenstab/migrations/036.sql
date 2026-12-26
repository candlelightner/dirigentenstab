-- A name identifies a subgroup below its parent. An agent added to an existing domain is identified by that domain,
-- so several of them may have the same name and parent. SQLite cannot drop a UNIQUE constraint, so the table is
-- rebuilt; no other table, index or trigger refers to it.
CREATE TABLE provisioning_new (
 id TEXT PRIMARY KEY, parent_id TEXT REFERENCES agents(id), name TEXT NOT NULL,
 model TEXT NOT NULL, instructions TEXT NOT NULL, phase TEXT NOT NULL DEFAULT 'pending',
 domain_id TEXT, account_id TEXT, user_id TEXT, credentials BLOB, error TEXT,
 updated REAL NOT NULL, provider_id TEXT REFERENCES providers(id),
 existing_domain INTEGER NOT NULL DEFAULT 0
);
-- Up to now only an agent added to an existing domain could lack a parent, apart from Main Agent and Global Admin.
-- Those with a parent cannot be told from subgroups and keep their name reserved below it.
INSERT INTO provisioning_new(id,parent_id,name,model,instructions,phase,domain_id,account_id,user_id,credentials,error,
  updated,provider_id,existing_domain)
 SELECT id,parent_id,name,model,instructions,phase,domain_id,account_id,user_id,credentials,error,updated,provider_id,
  parent_id IS NULL AND domain_id IS NOT NULL
  AND id NOT IN ('00000000000000000000000000000001','00000000000000000000000000000002')
 FROM provisioning ORDER BY rowid;
DROP TABLE provisioning;
ALTER TABLE provisioning_new RENAME TO provisioning;
CREATE UNIQUE INDEX provisioning_subgroup ON provisioning(parent_id,name) WHERE existing_domain=0;
