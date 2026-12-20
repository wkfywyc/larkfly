#!/usr/bin/env python3
"""larkflyc -- the Larkfly compiler (source -> standalone ELF64 / PE64 x86-64 executable)."""

import argparse
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from larkfly.codegen import compile_with_report          # noqa: E402
from larkfly.frontend import LarkflyError              # noqa: E402


def main():
    ap = argparse.ArgumentParser(
        description="Compile Larkfly source to a native x86-64 executable: "
                    "ELF64 on Linux, PE64 (.exe) on Windows")
    ap.add_argument("source", help="path to a .larkfly source file")
    ap.add_argument("-o", "--output", help="output executable path")
    ap.add_argument("--target", choices=["auto", "linux", "windows"], default="auto",
                    help="output format: auto=host platform (ELF64 on Linux, PE64 on Windows), "
                         "linux=ELF64, windows=PE64")
    ap.add_argument("--run", action="store_true", help="execute the generated binary and show its output")
    ap.add_argument("--size", action="store_true", help="print the size of the generated binary")
    ap.add_argument("--flavor", choices=["auto", "compat", "float"], default="auto",
                    help="tag scheme: auto=tailored to this program, compat=base tags only, float=force fixed-point tag")
    ap.add_argument("--tags", action="store_true", help="print the optional value tags enabled for this program")
    args = ap.parse_args()

    target = args.target
    if target == "auto":
        target = "windows" if sys.platform == "win32" else "linux"

    out = args.output
    if not out:
        out = os.path.splitext(args.source)[0]
        if target == "windows":
            out += ".exe"
    elif target == "windows" and not os.path.splitext(out)[1]:
        out += ".exe"

    try:
        with open(args.source, "r", encoding="utf-8") as f:
            src = f.read()
        image, tags = compile_with_report(src, args.flavor, target=target)
    except (LarkflyError, OSError) as exc:
        print("compile error: " + str(exc), file=sys.stderr)
        return 1
    except Exception as exc:                       # compiler-internal failure
        print("compile error: " + str(exc), file=sys.stderr)
        return 1

    with open(out, "wb") as f:
        f.write(image)
    os.chmod(out, 0o755)
    if args.size:
        print(f"{out}: {len(image)} bytes")
    if args.tags:
        print(f"{out}: tags = int, ptr, bool, none" + ("".join(", " + t for t in tags)))
    if args.run:
        # A bare output name like "hello" is not on PATH; make it explicit.
        exe = out if os.path.dirname(out) else os.path.join(".", out)
        r = subprocess.run([exe], capture_output=True)
        sys.stdout.write(r.stdout.decode("utf-8", "replace"))
        sys.stderr.write(r.stderr.decode("utf-8", "replace"))
        return r.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
