import pathlib
import subprocess

import pytest

SCRIPT = pathlib.Path(__file__).parents[2] / "tools" / "backup_databases.sh"


@pytest.mark.parametrize(
    "env, missing",
    [
        ({}, "S3_BACKUP_BUCKET"),
        ({"BACKUP_ENCRYPTION_KEY": "k"}, "S3_BACKUP_BUCKET"),
        ({"S3_BACKUP_BUCKET": "b"}, "BACKUP_ENCRYPTION_KEY"),
    ],
)
def test_refuses_without_bucket_and_key(env, missing):
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env={"PATH": "/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode != 0
    assert missing in result.stderr


FAKE_AWS = """#!/usr/bin/env bash
echo "aws $*" >> "$FAKE_LOG"
case "$2" in
    ls) printf '2025-01-01 00:00:00 1 postgres-20250101.sql.gz.enc\\n2025-01-02 00:00:00 1 postgres-20250102.sql.gz.enc\\n'
        printf '2025-01-01 00:00:00 1 qdrant-20250101.snapshot.enc\\n2025-01-02 00:00:00 1 qdrant-20250102.snapshot.enc\\n' ;;
    cp) cat "$3" > "$FAKE_LOG.${4##*/}" ;;
esac
"""
FAKE_WGET = """#!/usr/bin/env bash
[[ $* == *--post-data* ]] && echo '{"result":{"name":"snap1"}}' || echo snapshot-bytes
"""


# Logs its arguments, then runs the real openssl.
FAKE_OPENSSL = """#!/usr/bin/env bash
echo "openssl $*" >> "$FAKE_LOG"
exec /usr/bin/openssl "$@"
"""
KEY = "backup-key-9d1e"


def backup(tmp_path, pg_dump="#!/bin/sh\necho SQL\n", wget=FAKE_WGET, **env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {
        "aws": FAKE_AWS,
        "wget": wget,
        "openssl": FAKE_OPENSSL,
        "pg_dump": pg_dump,
    }.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "pg").write_text("pw")
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "FAKE_LOG": str(tmp_path / "calls.log"),
            "S3_BACKUP_BUCKET": "b",
            "BACKUP_ENCRYPTION_KEY": KEY,
            "POSTGRES_PASSWORD_FILE": str(tmp_path / "pg"),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    uploads = sorted(path.name.removeprefix("calls.log.").split("-")[0] for path in tmp_path.glob("calls.log.*"))
    return result.returncode, result.stdout + result.stderr, uploads


def run_backup(tmp_path, **env):
    code, output, _ = backup(tmp_path, **env)
    assert code == 0, output
    return (tmp_path / "calls.log").read_text()


# A dump that dies part-way still leaves gzip and openssl a well-formed stream to publish.
@pytest.mark.parametrize(
    "fakes, uploaded, message",
    [
        (
            {"pg_dump": "#!/bin/sh\necho 'CREATE TABLE t ();'\necho 'pg_dump: error: connection lost' >&2\nexit 1\n"},
            ["qdrant"],
            "pg_dump: error: connection lost",
        ),
        (
            {"wget": FAKE_WGET.replace("echo snapshot-bytes", "{ echo partial; exit 4; }")},
            ["postgres"],
            "Qdrant backup failed",
        ),
    ],
)
def test_a_failed_dump_is_not_uploaded(tmp_path, fakes, uploaded, message):
    code, output, uploads = backup(tmp_path, **fakes)

    assert code != 0
    assert uploads == uploaded
    assert message in output


@pytest.mark.parametrize("max_backups, deleted", [("1", True), ("0", False)])
def test_max_backups_zero_never_prunes(tmp_path, max_backups, deleted):
    calls = run_backup(tmp_path, MAX_BACKUPS=max_backups)

    assert ("aws s3 rm" in calls) == deleted


def decrypt(path: pathlib.Path) -> bytes:
    return subprocess.run(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-pass", "env:KEY", "-in", str(path)],
        env={"PATH": "/usr/bin:/bin", "KEY": KEY},
        capture_output=True,
        check=True,
    ).stdout


def test_the_encryption_key_is_never_an_argument(tmp_path):
    calls = run_backup(tmp_path)
    uploads = {path.name.removeprefix("calls.log.").split("-")[0]: path for path in tmp_path.glob("calls.log.*")}

    assert calls.count("openssl enc") == 2
    assert KEY not in calls
    assert sorted(uploads) == ["postgres", "qdrant"]
    assert subprocess.run(["gunzip"], input=decrypt(uploads["postgres"]), capture_output=True).stdout == b"SQL\n"
    assert decrypt(uploads["qdrant"]) == b"snapshot-bytes\n"


# On EC2 the host uploads, so no AWS credentials enter the backup container.
def test_with_an_output_dir_the_dumps_are_written_there_and_nothing_touches_aws(tmp_path):
    out = tmp_path / "out"
    out.mkdir()

    code, output, uploads = backup(tmp_path, S3_BACKUP_BUCKET="", BACKUP_OUTPUT_DIR=str(out))

    assert code == 0, output
    assert uploads == []
    assert "aws" not in (tmp_path / "calls.log").read_text()
    names = sorted(p.name for p in out.iterdir())
    assert [n.split("-")[0] for n in names] == ["postgres", "qdrant"]
    assert subprocess.run(["gunzip"], input=decrypt(out / names[0]), capture_output=True).stdout == b"SQL\n"
