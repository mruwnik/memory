"""ingest-hub's programs must outlast a database that isn't up yet: supervisord
gives up on a program that keeps exiting during startsecs (FATAL, never
restarted) while beat keeps the container looking healthy."""

import configparser
import pathlib
import subprocess
import sys

import pytest

INGEST_HUB = pathlib.Path(__file__).parents[2] / "docker/ingest_hub"
CONF = configparser.ConfigParser(interpolation=None)
CONF.read(INGEST_HUB / "supervisor.conf")
PROGRAMS = sorted(s for s in CONF.sections() if s.startswith("program:"))


@pytest.mark.parametrize("program", PROGRAMS)
def test_a_program_failing_at_boot_is_retried_for_at_least_an_hour(program):
    retries = int(CONF[program].get("startretries", "3"))
    # supervisord waits 1 s more before each retry than before the last
    waited = retries * (retries + 1) // 2

    assert waited >= 3600


def event(name: str, payload: str) -> str:
    return f"ver:3.0 server:supervisor serial:1 pool:exit-on-fatal poolserial:1 eventname:{name} len:{len(payload)}\n{payload}"


def test_a_program_that_gives_up_stops_supervisord_so_the_container_restarts():
    assert CONF["eventlistener:exit-on-fatal"]["events"] == "PROCESS_STATE_FATAL"
    # The shell stands in for supervisord, the listener's parent; the trailing
    # command keeps it from exec-ing the listener in its place.
    supervisord = subprocess.run(
        ["sh", "-c", f'"{sys.executable}" "{INGEST_HUB / "exit_on_fatal.py"}"; sleep 5'],
        input=event("PROCESS_STATE_FATAL", "processname:beeper-collector groupname:beeper-collector from_state:BACKOFF"),
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert supervisord.returncode == -15
