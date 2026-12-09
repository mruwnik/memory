import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent


def test_run_slow_fails_when_database_unreachable(tmp_path):
    # A skip here would let the release gate and CI pass without running any DB test.
    (tmp_path / "test_needs_db.py").write_text("def test_needs_db(db_session):\n    pass\n")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.conftest", "--run-slow",
         "--rootdir", str(tmp_path), "-p", "no:cacheprovider", str(tmp_path)],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": "postgresql://x:y@127.0.0.1:1/z"},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, result.stdout
    assert "Failed to create test database" in result.stdout, result.stdout
