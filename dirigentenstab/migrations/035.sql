-- Allow the protocol 'anthropic'. SQLite cannot change a CHECK, so the table is rebuilt under its own name:
-- a rename would rewrite the references in agents and provisioning. Foreign keys stay on; their check is
-- deferred to the commit, when every referenced row is back.
PRAGMA defer_foreign_keys=ON;
CREATE TEMP TABLE providers_copy AS SELECT * FROM providers ORDER BY rowid;
DROP TABLE main.providers;
CREATE TABLE main.providers (
 id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE,
 protocol TEXT NOT NULL CHECK(protocol IN ('chat','responses','anthropic')),
 base_url TEXT NOT NULL, api_key BLOB NOT NULL, default_model TEXT NOT NULL DEFAULT '',
 extra_headers BLOB, timeout_seconds INTEGER
);
INSERT INTO main.providers(id,name,protocol,base_url,api_key,default_model,extra_headers,timeout_seconds)
 SELECT id,name,protocol,base_url,api_key,default_model,extra_headers,timeout_seconds FROM providers_copy;
DROP TABLE temp.providers_copy;
