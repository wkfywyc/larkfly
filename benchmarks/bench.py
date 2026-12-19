#!/usr/bin/env python3
"""Benchmark: Larkfly native binary vs CPython vs gcc -O2 (gcc used only as a baseline)."""

import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from larkfly.codegen import compile_source

BUILD = os.path.join(ROOT, "benchmarks", "bin")
os.makedirs(BUILD, exist_ok=True)

LARKFLY_FIB = """
def fib(n):
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)
print(fib(32))
"""
PY_FIB = """
def fib(n):
    if n <= 1:
        return n
    return fib(n-1) + fib(n-2)
print(fib(32))
"""
C_FIB = """
#include <stdio.h>
#include <stdlib.h>
long fib(long n){ if(n<=1) return n; return fib(n-1)+fib(n-2); }
int main(int argc, char**argv){ long n = argc>1 ? atol(argv[1]) : 32; printf("%ld\\n", fib(n)); return 0; }
"""
LARKFLY_LOOP = """
i = 0
s = 0
while i < 10000000:
    s += i
    i += 1
print(s)
"""
PY_LOOP = """
i = 0
s = 0
while i < 10000000:
    s += i
    i += 1
print(s)
"""
C_LOOP = """
#include <stdio.h>
int main(){ volatile long s=0; for(long i=0;i<10000000;i++) s+=i; printf("%ld\\n", s); return 0; }
"""


def build_larkfly(name, src):
    p = os.path.join(BUILD, name)
    with open(p, "wb") as f:
        f.write(compile_source(src))
    os.chmod(p, 0o755)
    return p


def build_c(name, src):
    c = os.path.join(BUILD, name + ".c")
    p = os.path.join(BUILD, name)
    with open(c, "w") as f:
        f.write(src)
    subprocess.run(["gcc", "-O2", "-o", p, c], check=True)
    return p


def run(cmd, reps=3):
    best, out = 1e9, b""
    for _ in range(reps):
        t = time.perf_counter()
        r = subprocess.run(cmd, capture_output=True)
        dt = time.perf_counter() - t
        best = min(best, dt)
        out = r.stdout.strip()
    return best, out.decode()


def main():
    lf = build_larkfly("fib_larkfly", LARKFLY_FIB)
    cf = build_c("fib_c", C_FIB)
    ll = build_larkfly("loop_larkfly", LARKFLY_LOOP)
    cl = build_c("loop_c", C_LOOP)
    pyf = os.path.join(BUILD, "fib.py")
    pyl = os.path.join(BUILD, "loop.py")
    open(pyf, "w").write(PY_FIB)
    open(pyl, "w").write(PY_LOOP)

    results = {}
    for label, cmd in [
        ("fib(32) / Larkfly native", [lf]),
        ("fib(32) / CPython", [sys.executable, pyf]),
        ("fib(32) / C -O2", [cf, "32"]),
        ("loop 1e7 / Larkfly native", [ll]),
        ("loop 1e7 / CPython", [sys.executable, pyl]),
        ("loop 1e7 / C -O2", [cl]),
    ]:
        t, out = run(cmd)
        results[label] = {"seconds": round(t, 4), "output": out}
        print(f"{label:28s} {t*1000:9.1f} ms   -> {out}")

    with open(os.path.join(ROOT, "benchmarks", "results.json"), "w") as f:
        json.dump(results, f, indent=2)
    print("\nSpeedups (Larkfly native vs CPython):")
    for task in ("fib(32)", "loop 1e7"):
        a = results[task + " / Larkfly native"]["seconds"]
        b = results[task + " / CPython"]["seconds"]
        print(f"  {task}: {b/a:.2f}x")


if __name__ == "__main__":
    main()
