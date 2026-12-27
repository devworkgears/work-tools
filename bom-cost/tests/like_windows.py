"""On Linux, make the tests fail where the Windows release run would (imported by the tests; does nothing on Windows).

- A file this process still holds open cannot be removed or replaced.
- A started Python does not find modules through the current folder (the embeddable Python works that way).
"""

import os
import sys
from pathlib import Path


def _refuse_open_files(event: str, args: tuple) -> None:
    if event not in ("os.remove", "os.rename"):
        return
    names = [(args[0], args[1])] if event == "os.remove" else [(args[0], args[2]), (args[1], args[3])]
    held = {os.path.realpath(f"/proc/self/fd/{fd}") for fd in os.listdir("/proc/self/fd")}
    for name, folder in names:
        path = os.path.realpath(os.path.join(f"/proc/self/fd/{folder}" if folder != -1 else "", os.fspath(name)))
        if path in held and not os.path.isdir(path):
            raise PermissionError(13, "still open in this process (Windows refuses this)", path)


if sys.platform == "linux":
    sys.addaudithook(_refuse_open_files)
    os.environ.update(PYTHONSAFEPATH="1", PYTHONPATH=str(Path(__file__).resolve().parent.parent))
