"""Breaks one isolation control at a time, in a temporary copy, and requires the suite to fail."""
import pathlib, shutil, subprocess, sys, tempfile

ROOT = pathlib.Path(__file__).parent.parent
MUTANTS = [
 ("documents policy ignores tenant", "app/schema.sql", "tenant_id = (SELECT ctx_tenant()) AND (\n    visibility", "true AND (\n    visibility"),
 ("chunks policy open", "app/schema.sql", "CREATE POLICY p ON chunks USING (tenant_id = (SELECT ctx_tenant()) AND document_id IN (SELECT d.id FROM documents d))", "CREATE POLICY p ON chunks USING (true)"),
 ("users policy open", "app/schema.sql", "CREATE POLICY p ON users USING (tenant_id = (SELECT ctx_tenant()))", "CREATE POLICY p ON users USING (true)"),
 ("restricted visibility ignored", "app/schema.sql", "visibility = 'tenant' OR", "true OR"),
 ("context survives the transaction", "app/db.py", "set_config('app.tenant_id',%s,true)", "set_config('app.tenant_id',%s,false)"),
 ("JWT signature not checked", "app/auth.py", 'options={"require"', 'options={"verify_signature": False, "require"'),
]
bad = 0
for name, f, old, new in MUTANTS:
    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d) / "p"
        shutil.copytree(ROOT, d, ignore=shutil.ignore_patterns(".venv", "node_modules", "eval", "web", "__pycache__", ".pytest_cache"))
        s = (d / f).read_text()
        assert s.count(old) == 1, name
        (d / f).write_text(s.replace(old, new))
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x"], cwd=d, capture_output=True, text=True)
        caught = r.returncode == 1
        bad += not caught
        print("CAUGHT  " if caught else "SURVIVED", name, "|", r.stdout.strip().splitlines()[-1][:110], flush=True)
sys.exit(bad)
