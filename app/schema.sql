-- Run by eip_owner. Requests run as eip_app, which owns nothing and cannot bypass RLS.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS tenants (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  slug text UNIQUE NOT NULL CHECK (slug ~ '^[a-z0-9][a-z0-9-]{1,62}$'),
  name text NOT NULL,
  config jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS users (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenants ON DELETE CASCADE,
  email text NOT NULL,
  password_hash text NOT NULL,
  role text NOT NULL CHECK (role IN ('admin','editor','viewer')),
  active boolean NOT NULL DEFAULT true,
  UNIQUE (tenant_id, email), UNIQUE (tenant_id, id)
);
CREATE TABLE IF NOT EXISTS documents (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenants ON DELETE CASCADE,
  owner_id uuid NOT NULL,
  title text NOT NULL,
  visibility text NOT NULL DEFAULT 'tenant' CHECK (visibility IN ('tenant','restricted')),
  tags text[] NOT NULL DEFAULT '{}',
  current_version int NOT NULL DEFAULT 1,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, owner_id) REFERENCES users (tenant_id, id)
);
CREATE TABLE IF NOT EXISTS document_versions (
  tenant_id uuid NOT NULL, document_id uuid NOT NULL, version int NOT NULL,
  filename text NOT NULL, sha256 text NOT NULL, metadata jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (document_id, version),
  FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS document_acl (
  tenant_id uuid NOT NULL, document_id uuid NOT NULL, user_id uuid NOT NULL,
  PRIMARY KEY (document_id, user_id),
  FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id) ON DELETE CASCADE,
  FOREIGN KEY (tenant_id, user_id) REFERENCES users (tenant_id, id) ON DELETE CASCADE
);
-- Only current-version chunks are kept here; document_versions keeps the history.
CREATE TABLE IF NOT EXISTS chunks (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL, document_id uuid NOT NULL, version int NOT NULL,
  ordinal int NOT NULL, content text NOT NULL, n_terms int NOT NULL,
  metadata jsonb NOT NULL DEFAULT '{}',
  embedding vector({DIM}) NOT NULL,
  FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS chunks_tenant ON chunks (tenant_id);
CREATE INDEX IF NOT EXISTS chunks_doc ON chunks (document_id);
CREATE INDEX IF NOT EXISTS chunks_hnsw ON chunks USING hnsw (embedding vector_cosine_ops);
-- BM25 postings. Statistics are computed per tenant, so one tenant's vocabulary
-- never influences (or is inferable from) another tenant's scores.
CREATE TABLE IF NOT EXISTS postings (
  tenant_id uuid NOT NULL, term text NOT NULL,
  chunk_id uuid NOT NULL REFERENCES chunks ON DELETE CASCADE, tf int NOT NULL,
  PRIMARY KEY (tenant_id, term, chunk_id)
);
CREATE INDEX IF NOT EXISTS postings_chunk ON postings (chunk_id);
CREATE TABLE IF NOT EXISTS audit_log (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id uuid NOT NULL, user_id uuid, action text NOT NULL,
  detail jsonb NOT NULL DEFAULT '{}', at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_tenant ON audit_log (tenant_id, at DESC);

CREATE OR REPLACE FUNCTION ctx_tenant() RETURNS uuid LANGUAGE sql STABLE AS
  $$ SELECT nullif(current_setting('app.tenant_id', true), '')::uuid $$;
CREATE OR REPLACE FUNCTION ctx_user() RETURNS uuid LANGUAGE sql STABLE AS
  $$ SELECT nullif(current_setting('app.user_id', true), '')::uuid $$;
CREATE OR REPLACE FUNCTION ctx_role() RETURNS text LANGUAGE sql STABLE AS
  $$ SELECT coalesce(current_setting('app.role', true), '') $$;

DO $$ DECLARE t text; BEGIN
  FOREACH t IN ARRAY ARRAY['tenants','users','documents','document_versions','document_acl','chunks','postings','audit_log'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS p ON %I', t);
  END LOOP;
END $$;
-- With no context set, ctx_tenant() is NULL and every policy denies.
CREATE POLICY p ON tenants USING (id = (SELECT ctx_tenant()));
CREATE POLICY p ON users USING (tenant_id = (SELECT ctx_tenant()));
CREATE POLICY p ON document_acl USING (tenant_id = (SELECT ctx_tenant()));
CREATE POLICY p ON documents USING (
  tenant_id = (SELECT ctx_tenant()) AND (
    visibility = 'tenant' OR owner_id = (SELECT ctx_user()) OR (SELECT ctx_role()) = 'admin'
    OR EXISTS (SELECT 1 FROM document_acl a WHERE a.document_id = documents.id AND a.user_id = (SELECT ctx_user()))));
-- documents' own policy applies inside these subqueries, so permissions are defined once.
CREATE POLICY p ON document_versions USING (tenant_id = (SELECT ctx_tenant()) AND EXISTS (SELECT 1 FROM documents d WHERE d.id = document_id));
CREATE POLICY p ON chunks USING (tenant_id = (SELECT ctx_tenant()) AND document_id IN (SELECT d.id FROM documents d));
CREATE POLICY p ON postings USING (tenant_id = (SELECT ctx_tenant()));
CREATE POLICY p ON audit_log USING (tenant_id = (SELECT ctx_tenant()));

-- The only two operations that run before a tenant context exists.
CREATE OR REPLACE FUNCTION auth_lookup(p_slug text, p_email text)
RETURNS TABLE (user_id uuid, tenant_id uuid, password_hash text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT u.id, u.tenant_id, u.password_hash FROM users u JOIN tenants t ON t.id = u.tenant_id
  WHERE t.slug = p_slug AND u.email = lower(p_email) AND u.active $$;
CREATE OR REPLACE FUNCTION create_org(p_slug text, p_name text, p_email text, p_hash text) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE t uuid; BEGIN
  INSERT INTO tenants (slug, name) VALUES (p_slug, p_name) RETURNING id INTO t;
  INSERT INTO users (tenant_id, email, password_hash, role) VALUES (t, lower(p_email), p_hash, 'admin');
  RETURN t; END $$;
REVOKE ALL ON FUNCTION auth_lookup, create_org FROM PUBLIC;

GRANT USAGE ON SCHEMA public TO eip_app;
GRANT EXECUTE ON FUNCTION auth_lookup, create_org TO eip_app;
GRANT SELECT ON tenants TO eip_app;
GRANT UPDATE (config) ON tenants TO eip_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON users, documents, document_versions, document_acl, chunks, postings TO eip_app;
GRANT SELECT, INSERT ON audit_log TO eip_app;  -- append-only for the application
