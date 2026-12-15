"""Database access. `tenant_tx` is the only way request code reaches tenant data."""
import json
import os
from contextlib import contextmanager
from pathlib import Path

import psycopg
from dotenv import dotenv_values
from pgvector.psycopg import register_vector
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import settings


def migrate():
    pw = os.environ.get("APP_DB_PASSWORD") or dotenv_values(".env")["APP_DB_PASSWORD"]
    with psycopg.connect(settings.owner_dsn) as c:
        if not c.execute("SELECT 1 FROM pg_roles WHERE rolname='eip_app'").fetchone():
            c.execute("CREATE ROLE eip_app LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE")
        c.execute(sql.SQL("ALTER ROLE eip_app PASSWORD {}").format(sql.Literal(pw)))
        c.execute(Path(__file__).with_name("schema.sql").read_text().replace("{DIM}", str(settings.embedding_dim)))


pool = ConnectionPool(settings.app_dsn, min_size=1, max_size=10, open=False,
                      kwargs={"row_factory": dict_row}, configure=lambda c: (register_vector(c), c.commit()))


@contextmanager
def tenant_tx(ctx):
    """Transaction with the caller's identity. set_config(..., true) is transaction-local,
    so a pooled connection can never carry one tenant's identity into another request."""
    with pool.connection() as c:
        c.execute("SELECT set_config('app.tenant_id',%s,true), set_config('app.user_id',%s,true), set_config('app.role',%s,true)",
                  (str(ctx.tenant_id), str(ctx.user_id), ctx.role))
        yield c


def audit(c, ctx, action, **detail):
    c.execute("INSERT INTO audit_log (tenant_id,user_id,action,detail) VALUES (%s,%s,%s,%s)",
              (ctx.tenant_id, ctx.user_id, action, json.dumps(detail, default=str)))


if __name__ == "__main__":
    migrate()
    print("migrated")
