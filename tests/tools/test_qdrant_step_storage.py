"""docker/qdrant/step-storage.sh opens storage from Qdrant 1.14 or older with
1.15 once, before the newer Qdrant starts on it."""

import pathlib
import io
import socket
import subprocess
import sys
import tarfile

import pytest

SCRIPT = pathlib.Path(__file__).parents[2] / "docker" / "qdrant" / "step-storage.sh"
MARKER = "storage/.memory-past-qdrant-1.15"
COPY = "snapshots/pre-1.15-storage"

READY_QDRANT = f"""#!{sys.executable}
import http.server, os, pathlib, signal, sys
pathlib.Path("stepped").write_text(" ".join(sys.argv[1:]))
pathlib.Path("running").touch()
def stop(*_):
    pathlib.Path("running").unlink()
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
class Ready(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"all shards are ready")
    def log_message(self, *args):
        pass
address = (os.environ["QDRANT__SERVICE__HOST"], int(os.environ["QDRANT__SERVICE__HTTP_PORT"]))
http.server.HTTPServer(address, Ready).serve_forever()
"""
CRASHING_QDRANT = "#!/bin/sh\ntouch stepped\nexit 1\n"
ALTERING_CRASHING_QDRANT = "#!/bin/sh\ntouch storage/collections/c1/opened-by-1.15\nexit 1\n"
SLOW_QDRANT = READY_QDRANT.replace(
    "import http", "import time; time.sleep(2)\nimport http"
)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# The final command runs only once 1.15 has stopped.
FINAL_QDRANT = '#!/bin/sh\ntest ! -e running && echo "$*" > started\n'


def fake_df(free_kb):
    return (
        "#!/bin/sh\n"
        "echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'\n"
        f"echo 'fixture 100000000 0 {free_kb} 0% /'\n"
    )


def run_step(root, stub, *args, free_kb=50 * 1024 * 1024):
    (root / "bin").mkdir(exist_ok=True)
    for name, text in [
        ("qdrant-1.15", stub),
        ("qdrant", FINAL_QDRANT),
        ("bin/df", fake_df(free_kb)),
    ]:
        (root / name).write_text(text)
        (root / name).chmod(0o755)
    return subprocess.run(
        ["bash", str(SCRIPT), "./qdrant", *args],
        cwd=root,
        env={
            "PATH": f"{root / 'bin'}:/usr/bin:/bin",
            "QDRANT_STEP_PORT": str(free_port()),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    "files, stepped",
    [
        ([], False),
        (["storage/raft_state.json"], False),
        (["storage/collections/c1/config.json"], True),
        (["storage/collections/c1/config.json", MARKER], False),
    ],
    ids=["fresh", "no-collections", "old-storage", "already-stepped"],
)
def test_only_unmarked_storage_with_collections_is_opened_with_1_15_first(
    tmp_path, files, stepped
):
    for name in files:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).touch()

    result = run_step(tmp_path, READY_QDRANT)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "stepped").exists() is stepped
    assert (tmp_path / MARKER).exists()
    assert (tmp_path / "started").exists()
    assert (tmp_path / COPY / "collections/c1/config.json").exists() is stepped


def test_copy_holds_the_storage_from_before_any_1_15_step(tmp_path):
    (tmp_path / "storage/collections/c1").mkdir(parents=True)
    (tmp_path / "storage/collections/c1/config.json").touch()
    (tmp_path / COPY / "collections/from-an-earlier-update").mkdir(parents=True)

    crashes = [run_step(tmp_path, ALTERING_CRASHING_QDRANT) for _ in range(2)]
    result = run_step(tmp_path, READY_QDRANT)

    assert [crash.returncode for crash in crashes] == [1, 1]
    assert result.returncode == 0, result.stderr
    copied = sorted(p.relative_to(tmp_path / COPY).as_posix() for p in (tmp_path / COPY).rglob("*"))
    assert copied == ["collections", "collections/c1", "collections/c1/config.json"]


def test_storage_is_stepped_without_a_copy_when_the_disk_is_short(tmp_path):
    (tmp_path / "storage/collections/c1").mkdir(parents=True)
    (tmp_path / COPY / "collections/stale").mkdir(parents=True)

    result = run_step(tmp_path, READY_QDRANT, free_kb=4 * 1024 * 1024)

    assert result.returncode == 0, result.stderr
    assert "rolling back past this upgrade will be refused" in result.stderr
    assert (tmp_path / "stepped").exists()
    assert (tmp_path / MARKER).exists()
    assert not (tmp_path / COPY).exists()


def test_storage_stays_unmarked_when_1_15_fails(tmp_path):
    (tmp_path / "storage/collections/c1").mkdir(parents=True)

    result = run_step(tmp_path, CRASHING_QDRANT)

    assert result.returncode != 0
    assert (tmp_path / "stepped").exists()
    assert not (tmp_path / MARKER).exists()
    assert not (tmp_path / "started").exists()


@pytest.mark.parametrize(
    "files",
    [
        ["storage/collections/c1/half"],
        [MARKER, "storage/collections/c1/half"],
        [],
    ],
    ids=["mid-copy", "mid-delete", "emptied"],
)
def test_storage_with_an_unfinished_put_back_is_not_started(tmp_path, files):
    for name in [*files, "storage/.memory-putback-incomplete", f"{COPY}/collections/c1/old"]:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).touch()

    result = run_step(tmp_path, READY_QDRANT)

    assert result.returncode != 0
    assert "re-run tools/ops/rollback.sh" in result.stderr
    assert not (tmp_path / "stepped").exists()
    assert not (tmp_path / "started").exists()
    assert sorted(p.name for p in (tmp_path / COPY).rglob("*")) == ["c1", "collections", "old"]


def test_polls_before_1_15_listens_log_nothing(tmp_path):
    (tmp_path / "storage/collections/c1").mkdir(parents=True)

    result = run_step(tmp_path, SLOW_QDRANT)

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""


def tar_bytes(entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
                continue
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def segment(written_by):
    """An appendable segment with one keyword index, as that Qdrant snapshots it."""
    index = {
        "1.14": [("snapshot/payload_index_db_backup/", None)],
        "1.14-optimized": [("snapshot/files/payload_index/f-tag-map/values_to_points.bin", b"")],
        "1.16": [("snapshot/files/payload_index/f-tag-map/tracker.dat", b"")],
    }[written_by]
    return tar_bytes([("snapshot/", None), *index, ("snapshot/files/segment.json", b"{}")])


def full_snapshot(collections):
    """collections: per collection, the Qdrant that wrote each segment."""
    members = [
        (
            f"c{n}-1-2026.snapshot",
            tar_bytes(
                [("version.info", b"0.4.2")]
                + [
                    (f"0/segments/s{n}-{i}.tar", segment(by))
                    for i, by in enumerate(segments)
                ]
            ),
        )
        for n, segments in enumerate(collections)
    ]
    return tar_bytes([*members, ("config.json", b"{}")])


RESTORE = "--storage-snapshot full.snapshot --force-snapshot"


def text(path):
    return path.read_text().strip() if path.exists() else None


@pytest.mark.parametrize(
    "collections, args_1_15, args_final",
    [
        ([["1.14", "1.14-optimized"]], RESTORE, ""),
        ([["1.14"], ["1.14", "1.14-optimized"]], RESTORE, ""),
        ([["1.16", "1.14-optimized"]], None, RESTORE),
        ([["1.14"], ["1.16"]], None, RESTORE),
    ],
    ids=["1.14", "1.14-two-collections", "1.16", "1.16-collection"],
)
def test_full_snapshot_restores_with_1_15_only_when_written_before_1_16(
    tmp_path, collections, args_1_15, args_final
):
    (tmp_path / "full.snapshot").write_bytes(full_snapshot(collections))

    result = run_step(tmp_path, READY_QDRANT, *RESTORE.split())

    assert result.returncode == 0, result.stderr
    assert text(tmp_path / "stepped") == args_1_15
    assert text(tmp_path / "started") == args_final
    assert (tmp_path / MARKER).exists()
