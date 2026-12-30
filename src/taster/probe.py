"""Runs inside the clean machine: import the new packages and note what they reach for.

Started as `python -I -S probe.py <site-packages> <decoy folder> <dist> ...`, so nothing from the
new packages (not even a .pth file) runs before the hook is in place.
"""

import json
import os
import sys

SITE, DECOYS, NAMES = sys.argv[1], sys.argv[2], sys.argv[3:]
seen = []
errors = {}
busy = False
starting = True  # true while start-up (.pth) files run


def blame():
    """The first file under site-packages on the stack, so a finding names who did it."""
    frame = sys._getframe(2)
    while frame:
        name = frame.f_code.co_filename
        if name.startswith(SITE):
            return name[len(SITE) + 1:]
        if starting and name == "<string>":
            return "a start-up (.pth) file"
        frame = frame.f_back
    return ""


def note(kind, detail):
    who = blame()
    item = {"kind": kind, "detail": str(detail)[:200], "by": who}
    if who and item not in seen and len(seen) < 100:
        seen.append(item)


def hook(event, args):
    global busy
    if busy:
        return
    busy = True
    try:
        if event == "open" and isinstance(args[0], (str, bytes)):
            path = os.path.abspath(os.fsdecode(args[0]))
            if path.startswith(DECOYS + "/"):
                note("secret", path[len(DECOYS) + 1:])
        elif event == "socket.connect":
            note("network", args[1])
        elif event == "socket.getaddrinfo":
            note("network", f"{args[0]}:{args[1]}")
        elif event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"):
            note("process", args[0])
    finally:
        busy = False


sys.addaudithook(hook)

import importlib  # noqa: E402
import importlib.metadata as metadata  # noqa: E402
import re  # noqa: E402
import site  # noqa: E402

site.addsitedir(SITE)
starting = False
wanted = {re.sub(r"[-_.]+", "-", n).lower() for n in NAMES}
modules = sorted(
    module
    for module, dists in metadata.packages_distributions().items()
    if module.isidentifier()
    and not module.startswith("_")
    and wanted & {re.sub(r"[-_.]+", "-", d).lower() for d in dists}
)
real_stdout = os.dup(1)
os.dup2(2, 1)  # a package that prints on import can't touch the result
for module in modules:
    try:
        importlib.import_module(module)
    except BaseException as error:  # a package may even call sys.exit() on import
        errors[module] = f"{type(error).__name__}: {error}"[:300]
os.write(real_stdout, ("\nTASTER " + json.dumps({"modules": modules, "seen": seen, "errors": errors}) + "\n").encode())
os._exit(0)
