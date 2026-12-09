import pathlib
import shutil
import subprocess
import tempfile

import pytest

REPO_ROOT = pathlib.Path(__file__).parents[2]


def trusted_apt_key_function() -> str:
    text = (REPO_ROOT / "deploy" / "aws" / "bootstrap.sh").read_text()
    body = text.split("trusted_apt_key() {\n", 1)[1].split("\n}\n", 1)[0]
    return "trusted_apt_key() {\n" + body.replace("$${", "${") + "\n}\n"


def make_key(home: pathlib.Path, name: str) -> tuple[str, bytes]:
    home.mkdir(mode=0o700)
    gpg = ["gpg", "--homedir", str(home), "--batch", "--pinentry-mode", "loopback", "--passphrase", ""]
    subprocess.run(
        [*gpg, "--quick-gen-key", f"{name} <{name}@example.com>", "ed25519", "sign", "never"],
        check=True,
        capture_output=True,
    )
    colons = subprocess.run([*gpg, "--with-colons", "--list-keys"], check=True, capture_output=True, text=True).stdout
    fingerprint = next(line.split(":")[9] for line in colons.splitlines() if line.startswith("fpr"))
    return fingerprint, subprocess.run([*gpg, "--armor", "--export"], check=True, capture_output=True).stdout


@pytest.fixture(scope="module")
def keys():
    # gpg-agent's socket lives in the homedir, and macOS caps socket paths near
    # 104 bytes, which pytest's tmp_path exceeds.
    root = pathlib.Path(tempfile.mkdtemp(dir="/tmp"))
    yield make_key(root / "vendor", "vendor"), make_key(root / "attacker", "attacker")
    for home in ("vendor", "attacker"):
        subprocess.run(["gpgconf", "--homedir", str(root / home), "--kill", "gpg-agent"], capture_output=True)
    shutil.rmtree(root)


@pytest.mark.parametrize(
    "served, trusted",
    [("vendor", True), ("attacker", False), ("vendor+attacker", False)],
)
def test_an_apt_key_is_trusted_only_if_it_is_the_pinned_key_alone(tmp_path, keys, served, trusted):
    (vendor_fpr, vendor), (_, attacker) = keys
    files = {"vendor": vendor, "attacker": attacker, "vendor+attacker": vendor + attacker}
    (tmp_path / "served").write_bytes(files[served])
    dest = tmp_path / "keyring.gpg"
    script = "\n".join(
        [
            "set -Eeuo pipefail",
            'log() { echo "==> $*"; }',
            f'curl() {{ cp {tmp_path / "served"} "$3"; }}',
            trusted_apt_key_function(),
            f"trusted_apt_key https://vendor.example/key {vendor_fpr} {dest}",
        ]
    )

    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)

    assert (result.returncode == 0, dest.exists()) == (trusted, trusted)
