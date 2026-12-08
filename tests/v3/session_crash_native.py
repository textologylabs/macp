"""Native side of the managed child-process crash fixture."""

import signal
import sys


def native():
    # The service controls only the child it launched. The alarm bounds a failed test.
    signal.alarm(45)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if sys.argv[1:] == ["hold"]:
        sys.stdout.buffer.write(b"R")
        sys.stdout.buffer.flush()
        while True:
            signal.pause()
    if sys.stdin.buffer.readline().strip():
        sys.stdout.buffer.write(b"AP")
        sys.stdout.buffer.flush()
    for command in sys.stdin.buffer:
        if command == b"die\n":
            return 3
        if command == b"interrupt\n":
            # Confirm receipt, but keep running until the Host enforces grace.
            sys.stdout.buffer.write(b"I")
            sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(native())
