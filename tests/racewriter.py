"""Child process of the live apply race (issue #42): a writer that is not self-improve.

``python -I racewriter.py MODE TARGET TEXT``, controlled over standard input, one request per line
and one answer line each (nothing else is ever printed):

* ``rename``: prints ``ready``. ``go [DELAY]`` sleeps DELAY seconds, writes TEXT to a new file in
  the target's directory and renames it over TARGET (what an editor that saves atomically does),
  then prints ``done``.
* ``fd``: opens TARGET for writing and keeps the descriptor, prints ``ready``. ``save`` writes TEXT
  through that descriptor (truncating first) and prints ``done`` (an editor that holds the old
  file open).

The parent records this process's PID and ends exactly that PID; the writer touches no other path.
"""

from __future__ import annotations

import os
import sys
import time


def main(mode: str, target: str, text: str) -> int:
    handle = open(target, "r+") if mode == "fd" else None  # noqa: SIM115 - kept open on purpose
    print("ready", flush=True)
    for line in sys.stdin:
        words = line.split()
        if mode == "rename" and words[:1] == ["go"]:
            time.sleep(float(words[1]) if len(words) > 1 else 0.0)
            temp = os.path.join(os.path.dirname(target), f".writer-{os.getpid()}")
            with open(temp, "w") as out:
                out.write(text)
            os.rename(temp, target)
            print("done", flush=True)
        elif mode == "fd" and words[:1] == ["save"] and handle is not None:
            handle.seek(0)
            handle.truncate()
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            print("done", flush=True)
        else:
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2], sys.argv[3]))
