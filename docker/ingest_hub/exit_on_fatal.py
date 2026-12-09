"""supervisord event listener: stop supervisord when a program goes FATAL.

supervisord never restarts a FATAL program, and the rest keep the container
up, so a collector that gave up (say after a long database outage) would stay
down unseen. Stopping supervisord, PID 1 and this listener's parent, ends the
container and its restart policy starts everything afresh.
"""

import os
import signal
import sys


def main() -> None:
    while True:
        sys.stdout.write("READY\n")
        sys.stdout.flush()
        header = dict(token.split(":", 1) for token in sys.stdin.readline().split())
        payload = sys.stdin.read(int(header["len"]))
        if header["eventname"] == "PROCESS_STATE_FATAL":
            sys.stderr.write(f"exit-on-fatal: {payload}; stopping supervisord\n")
            sys.stderr.flush()
            os.kill(os.getppid(), signal.SIGTERM)
        sys.stdout.write("RESULT 2\nOK")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
