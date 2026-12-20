#!/usr/bin/env python3
"""Regression suite: compile each Larkfly program to a native executable and diff against a Python oracle."""

import atexit
import inspect
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from larkfly.codegen import compile_source, CompileError
from larkfly.frontend import LarkflyError

WIN = os.name == "nt"
# Build for the host platform: PE64 on Windows, ELF64 everywhere else.
TARGET = "windows" if WIN else "linux"

try:
    _compile_params = inspect.signature(compile_source).parameters
except (TypeError, ValueError):
    _compile_params = {}
_HAS_TARGET = "target" in _compile_params or any(
    p.kind is inspect.Parameter.VAR_KEYWORD for p in _compile_params.values())


def compile_target(src):
    """Compile *src* for TARGET, falling back for backends without a target selector."""
    if _HAS_TARGET:
        return compile_source(src, target=TARGET)
    return compile_source(src)


if WIN:
    # Scratch directory for the paths that the Lark programs themselves touch.
    LARK_TMP = tempfile.mkdtemp(prefix="larkflytest_")
    atexit.register(shutil.rmtree, LARK_TMP, ignore_errors=True)
else:
    LARK_TMP = None


def _win_path(name):
    """Forward-slash path under the Windows scratch directory."""
    return os.path.join(LARK_TMP, name).replace("\\", "/")


def _lark_string(text):
    """Render *text* as a double-quoted Larkfly string literal."""
    escapes = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}
    return '"' + "".join(escapes.get(ch, ch) for ch in text) + '"'


def _lark_trim(text):
    """Mirror Larkfly's strip(): trims spaces, tabs, LF and CR at both ends."""
    return text.strip(" \t\n\r")


def _cmd_capture(cmd):
    """Run *cmd* the way rt:run does on Windows and return (exit code, raw stdout).

    DEVNULL mirrors rt:run's NULL stdin: a console command that decides to read
    stdin (find/more/sort with a mangled argument) gets EOF instead of hanging
    the whole suite. The timeout turns any remaining shell deadlock into a
    visible failure rather than an infinite wait.
    """
    proc = subprocess.run("cmd.exe /c " + cmd, capture_output=True,
                          stdin=subprocess.DEVNULL, timeout=30)
    return proc.returncode, proc.stdout.decode("latin-1")


CASES = []


def case(name, src, oracle, argv=()):
    CASES.append((name, src, oracle, argv))


case("arith", """
print(2 + 3 * 4, (2 + 3) * 4, 10 - 3 - 2, 2 * 3 * 4)
print(-5 + 3, -(-7), +8, 7 % 3, 7 // 3)
print(1 < 2, 2 <= 2, 3 > 4, 3 >= 3, 3 == 3, 3 != 3)
print(2 + 3 == 5, 2 * 3 < 7)
""", lambda: "\n".join([
    "14 20 5 24", "-2 7 8 1 2",
    "True True False True True False", "True True"]) + "\n")

case("strings", r"""
s = "abc"
print(s + "def", len(s), s[0], s[-1])
print("a" < "b", "b" >= "b", "abc" == "abc", "abc" != "abd")
print("x\ty\n")
print("adj" "acent")
""", lambda: "\n".join([
    "abcdef 3 a c", "True True True True", "x\ty\n", "adjacent"]) + "\n")

case("lists", """
a = [1, 2, 3]
print(a, len(a), a[0], a[-1])
print(a + [4, 5], [] + [], [] == [])
print([1, 2] == [1, 2], [1, 2] == [1, 3])
nested = [[1, 2], [3, [4, 5]]]
print(nested, nested[1][1][0])
""", lambda: "\n".join([
    "[1, 2, 3] 3 1 3", "[1, 2, 3, 4, 5] [] True", "True False",
    "[[1, 2], [3, [4, 5]]] 4"]) + "\n")

case("comprehensions", """
xs = [x * x for x in range(10) if x % 2 == 0]
print(xs)
print([str(x) + "!" for x in xs])
print([x + 1 for x in [1, 2, 3]])
print([x for x in range(20) if x > 15])
print(len([1 for x in range(7)]))
""", lambda: "\n".join([
    "[0, 4, 16, 36, 64]", "['0!', '4!', '16!', '36!', '64!']".replace("'", ""),
    "[2, 3, 4]", "[16, 17, 18, 19]", "7"]) + "\n")
# Larkfly prints strings without quotes, so fix the oracle for the second line
CASES[-1] = ("comprehensions", CASES[-1][1], lambda: "\n".join([
    "[0, 4, 16, 36, 64]", "[0!, 4!, 16!, 36!, 64!]",
    "[2, 3, 4]", "[16, 17, 18, 19]", "7"]) + "\n", ())

case("truth", """
print(0 or 5, 3 and "yes", not [], not [1], not "", not "x")
print(None or "fallback", True and 42, False and 42, True or 99)
print(not None, not 0, not 1)
""", lambda: "\n".join([
    "5 yes True False True False", "fallback 42 False True",
    "True True False"]) + "\n")

case("control", """
def sign(n):
    if n < 0:
        return "neg"
    elif n == 0:
        return "zero"
    else:
        return "pos"
for n in [-2, 0, 7]:
    print(sign(n))
i = 0
total = 0
while i < 20:
    i += 1
    if i % 3 == 0:
        continue
    if i > 12:
        break
    total += i
print(total, i)
""", lambda: "neg\nzero\npos\n" + str(sum(x for x in range(1, 13) if x % 3 != 0)) + " 13\n")

case("functions", """
def add(a, b):
    return a + b
def fact(n):
    if n <= 1:
        return 1
    return n * fact(n - 1)
def nothing():
    pass
print(add(3, 4), add(-2, 9))
print(fact(10))
print(nothing())
print([fact(x) for x in range(6)])
""", lambda: "\n".join([
    "7 7", "3628800", "None", "[1, 1, 2, 6, 24, 120]"]) + "\n")

case("conversions", """
print(str(0) + str(1) + str(-42))
print(int("123") + 1, int("-7"), int(True), int(False))
print(len(str(100000)))
""", lambda: "\n".join(["01-42", "124 -7 1 0", "6"]) + "\n")

case("divmod", """
print(-7 // 2, -7 % 2, 7 // -2, 7 % -2)
print(8 // 3, 8 % 3, -8 // 3, -8 % 3, -8 // -3, -8 % -3)
""", lambda: "\n".join([
    "-4 1 -4 -1", "2 2 -3 1 2 -2"]) + "\n")

case("push", """
xs = []
i = 0
while i < 10:
    xs = push(xs, i * i)
    i += 1
print(xs, len(xs))
print(push(push([], "a"), "b"))
""", lambda: "\n".join([
    str([i * i for i in range(10)]) + " 10", "[a, b]"]) + "\n")

case("iteration", """
for ch in "Larkfly":
    print(ch)
s = ""
for x in [1, 2, 3]:
    s = s + str(x)
print(s)
for x in []:
    print("never")
""", lambda: "L\na\nr\nk\nf\nl\ny\n123\n")

case("sieve", """
def primes_upto(n):
    out = []
    for x in range(n + 1):
        if x < 2:
            continue
        prime = True
        d = 2
        while d * d <= x:
            if x % d == 0:
                prime = False
                break
            d += 1
        if prime:
            out = push(out, x)
    return out
p = primes_upto(50)
print(p, len(p))
print([x for x in p if x > 30])
""", lambda: (lambda p: str(p) + " " + str(len(p)) + "\n" + str([x for x in p if x > 30]) + "\n")(
    [x for x in range(2, 51) if all(x % d for d in range(2, int(x ** 0.5) + 1))]))

case("fizzbuzz", """
def fb(n):
    if n % 15 == 0:
        return "FizzBuzz"
    elif n % 3 == 0:
        return "Fizz"
    elif n % 5 == 0:
        return "Buzz"
    else:
        return n
print([fb(x) for x in range(1, 16)])
""", lambda: "[" + ", ".join(
    "FizzBuzz" if x % 15 == 0 else "Fizz" if x % 3 == 0 else "Buzz" if x % 5 == 0 else str(x)
    for x in range(1, 16)) + "]\n")

case("bigloop", """
i = 0
s = 0
while i < 100000:
    s += i
    i += 1
print(s)
""", lambda: str(sum(range(100000))) + "\n")

case("nested_calls", """
def gcd(a, b):
    if b == 0:
        return a
    return gcd(b, a % b)
def choose(n, k):
    if k == 0 or k == n:
        return 1
    return choose(n - 1, k - 1) + choose(n - 1, k)
print(gcd(1071, 462), choose(10, 5))
print([gcd(x, 12) for x in range(1, 9)])
""", lambda: "21 252\n[1, 2, 3, 4, 1, 6, 1, 4]\n")


case("membership", """
print(3 in [1, 2, 3], 9 in [1, 2, 3])
print("ar" in "Larkfly", "zz" in "Larkfly", "" in "abc")
print([1] in [[1], [2]], 7 not in [1, 2, 3])
print("x" in [1, 2, 3])
""", lambda: "True False\nTrue False True\nTrue True\nFalse\n")

case("numeric_builtins", """
print(abs(-7), abs(0), abs(42))
print(min(3, 8), max(3, 8), min(-1, 1), max(-1, 1))
print(abs(min(-7, 2)) + max(1, 4))
print([abs(x - 5) for x in range(8)])
""", lambda: "\n".join([
    "7 0 42", "3 8 -1 1", "11", "[5, 4, 3, 2, 1, 0, 1, 2]"]) + "\n")


case("dynamic_params", """
def plus1(x):
    return x + 1
print(plus1(5), plus1(-2))
print([plus1(x) for x in range(3)])
""", lambda: "6 -1\n[1, 2, 3]\n")


case("glue_strings", r'''
print(split(" a,b,c ", ","))
print(strip("  hi  "))
print(find("Larkfly Park", "ark"), startswith("Larkfly", "La"), startswith("Larkfly", "ar"))
print(replace("a-b-a", "a", "X"))
print(upper("Larkfly"), lower("LARKFLY"))
print(join("-", ["a", "b", "c"]))
print(lines("x\ny\nz"))
''', lambda: "\n".join([
    "[ a, b, c ]", "hi", "1 True False", "X-b-X", "LARKFLY larkfly", "a-b-c", "[x, y, z]"]) + "\n")

case("glue_dict", r'''
d = dict()
d["a"] = 1
d["b"] = "two"
print(d, len(d), keys(d))
print(d["a"], d["b"], d["missing"])
print("a" in d, "zz" in d, "zz" not in d)
for k in d:
    print(k, d[k])
''', lambda: "\n".join([
    '{"a": 1, "b": two} 2 [a, b]', "1 two None", "True False True",
    "a 1", "b two"]) + "\n")

_GLUE_FILE = "/tmp/larkfly_test_glue.txt" if not WIN else _win_path("larkfly_test_glue.txt")
_GLUE_FILE_MISSING = "/tmp/larkfly_no_such_zzz" if not WIN else _win_path("larkfly_no_such_zzz")
_GLUE_FILES_SRC = r'''
write(@@GLUE_FILE@@, "hello\n")
append(@@GLUE_FILE@@, "world\n")
print(read(@@GLUE_FILE@@))
print(exists(@@GLUE_FILE@@), exists(@@GLUE_FILE_MISSING@@))
print(read(@@GLUE_FILE_MISSING@@))
'''.replace("@@GLUE_FILE@@", _lark_string(_GLUE_FILE)).replace(
    "@@GLUE_FILE_MISSING@@", _lark_string(_GLUE_FILE_MISSING))
case("glue_files", _GLUE_FILES_SRC, lambda: "hello\nworld\n\nTrue False\nNone\n")

_RUN_CMD = "echo hi; echo bye" if not WIN else "echo hi & echo bye"
_RUN_EXIT_CMD = "exit 7"
_GLUE_RUN_SRC = r'''
r = run(@@RUN_CMD@@)
print(r["code"], strip(r["out"]))
r = run(@@RUN_EXIT_CMD@@)
print(r["code"], r["out"])
'''.replace("@@RUN_CMD@@", _lark_string(_RUN_CMD)).replace(
    "@@RUN_EXIT_CMD@@", _lark_string(_RUN_EXIT_CMD))


def _glue_run_expected():
    if WIN:
        # cmd.exe writes CRLF and "echo hi & echo bye" leaves the space before "&".
        code1, out1 = _cmd_capture(_RUN_CMD)
        code2, out2 = _cmd_capture(_RUN_EXIT_CMD)
        return "%d %s\n%d %s\n" % (code1, _lark_trim(out1), code2, out2)
    return "0 hi\nbye\n7 \n"


case("glue_run", _GLUE_RUN_SRC, _glue_run_expected)

case("glue_args", r'''
print(len(args()), args()[1], args()[2])
print(env("LARKFLY_GLUE_TEST"))
''', lambda: "3 X Y\nVALUE\n", argv=("X", "Y"))

_PIPE_FILE = "/tmp/larkfly_pipeline_t.txt" if not WIN else _win_path("larkfly_pipeline_t.txt")
_PIPE_REPORT = "/tmp/larkfly_pipeline_t_report.txt" if not WIN else _win_path("larkfly_pipeline_t_report.txt")
if WIN:
    # No wc in cmd; find /c /v "" prints the line count (the oracle runs the same command).
    _PIPE_CMD = 'find /c /v "" "' + _PIPE_FILE + '"'
else:
    _PIPE_CMD = "wc -l /tmp/larkfly_pipeline_t.txt"
_GLUE_PIPELINE_SRC = r'''
write(@@PIPE_FILE@@, "alpha\nbeta\nalpha\n")
text = read(@@PIPE_FILE@@)
freq = dict()
for line in lines(text):
    w = strip(line)
    if w == "":
        continue
    if w in freq:
        freq[w] = freq[w] + 1
    else:
        freq[w] = 1
print(freq, keys(freq))
r = run(@@PIPE_CMD@@)
print(strip(r["out"]), r["code"])
write(@@PIPE_REPORT@@, join("-", keys(freq)))
print(read(@@PIPE_REPORT@@))
'''.replace("@@PIPE_FILE@@", _lark_string(_PIPE_FILE)).replace(
    "@@PIPE_CMD@@", _lark_string(_PIPE_CMD)).replace(
    "@@PIPE_REPORT@@", _lark_string(_PIPE_REPORT))


def _glue_pipeline_expected():
    if WIN:
        code, out = _cmd_capture(_PIPE_CMD)
        return ('{"alpha": 2, "beta": 1} [alpha, beta]\n'
                + _lark_trim(out) + " " + str(code) + "\nalpha-beta\n")
    return ('{"alpha": 2, "beta": 1} [alpha, beta]\n'
            '3 /tmp/larkfly_pipeline_t.txt 0\nalpha-beta\n')


case("glue_pipeline", _GLUE_PIPELINE_SRC, _glue_pipeline_expected)


case("glue_lang", r'''
d = {"a": 1, "b": 2}
print(d["a"], d["b"], len(d), "a" in d, "c" in d)
xs = [1, 2, 3]
xs[1] = 9
xs[-1] = 7
print(xs)
print(pop(d, "a"), d, len(d))
print(time() > 0, sleep(1))
print(getcwd() != "")
''', lambda: "\n".join([
    "1 2 2 True False", "[1, 9, 7]", '1 {"b": 2} 1', "True None", "True"]) + "\n")

_FS_DIR = "/tmp/larkfly_test_fs" if not WIN else _win_path("larkfly_test_fs")
# rmdir needs the forward-slash path quoted on Windows, otherwise cmd treats it as a switch.
_RMDIR_EXPR = ('run("rmdir " + d)["code"]' if not WIN
               else 'run("rmdir \\"" + d + "\\"")["code"]')
_GLUE_FS_SRC = r'''
d = @@FS_DIR@@
print(mkdir(d))
print(write(d + "/a.txt", "A\n"), append(d + "/a.txt", "B\n"))
print(read(d + "/a.txt"))
print(rename(d + "/a.txt", d + "/b.txt"), exists(d + "/b.txt"))
print(len(listdir(d)), "b.txt" in listdir(d))
print(remove(d + "/b.txt"), exists(d + "/b.txt"))
print(@@RMDIR@@)
'''.replace("@@FS_DIR@@", _lark_string(_FS_DIR)).replace("@@RMDIR@@", _RMDIR_EXPR)
case("glue_fs", _GLUE_FS_SRC, lambda: "True\n2 2\nA\nB\n\nTrue True\n1 True\nTrue False\n0\n")

case("glue_net", r'''
print(dns("example.test", "127.0.0.1", 5354))
r = http_get("127.0.0.1", 18081, "/")
print(r["code"], r["body"])
fd = tcp_open("127.0.0.1", 18081)
print(tcp_send(fd, "GET / HTTP/1.0\r\n\r\n") > 0, len(tcp_recv(fd)) > 0, tcp_close(fd))
''', lambda: "1.2.3.4\n200 HELLO\nTrue True None\n")



def _glue_keep_expected():
    if WIN:
        _, out = _cmd_capture("echo hello")
        # The raw (CRLF-terminated) run() output is embedded in the list on the last line.
        return "200 HELLO\n" + _lark_trim(out) + "\n[" + out + ", HELLO]\n"
    return "200 HELLO\nhello\n[hello\n, HELLO]\n"


case("glue_keep", r'''
r = run("echo hello")
h = http_get("127.0.0.1", 18081, "/")
print(h["code"], h["body"])
print(strip(r["out"]))
x = [r["out"], h["body"]]
print(x)
''', _glue_keep_expected)


case("syntax_new", """
print(2 ** 10, 3 ** 3, 2 ** 3 ** 2, 2 ** 0)
x = 25
x //= 4
x %= 3
print(x)
y = 2
print(1 < y < 3, 1 <= y <= 2, 0 < y < 2, 3 > 2 > 1)
d = {"a": 7}
print(get(d, "a", 9), get(d, "zz", 9))
assert 2 + 2 == 4
assert 1 < y < 3
print("ok")
""", lambda: "\n".join(["1024 27 512 1", "0",
    "True True False True", "7 9", "ok"]) + "\n")

_HW_FILE = "/tmp/larkfly_hw_test.txt" if not WIN else _win_path("larkfly_hw_test.txt")
_HW_MISSING = "/tmp/no_such_zz_larkfly" if not WIN else _win_path("no_such_zz_larkfly")
_HW_FILES_SRC = r'''
fd = dev_open(@@HW_FILE@@, "w")
print(dev_write(fd, "ABCDE"))
dev_close(fd)
fd = dev_open(@@HW_FILE@@, "rw")
m = dev_mmap(fd, 0, 4096)
print("map:", m != None)
if m != None:
    print(peek(m, 0), peek(m, 1))
    poke(m, 0, 90)
    print("byte:", peek(m, 0))
    poke32(m, 0, 1145258586)
    print("word:", peek32(m, 0))
dev_close(fd)
fd = dev_open(@@HW_FILE@@, "r")
print("seek:", dev_seek(fd, 0), "read:", dev_read(fd, 3))
dev_close(fd)
print("missing:", dev_open(@@HW_MISSING@@, "r"))
'''.replace("@@HW_FILE@@", _lark_string(_HW_FILE)).replace(
    "@@HW_MISSING@@", _lark_string(_HW_MISSING))
case("hw_files", _HW_FILES_SRC, lambda: "\n".join(["5", "map: True", "65 66", "byte: 90", "word: 1145258586",
    "seek: 0 read: ZBC", "missing: None"]) + "\n")

case("net_server", """
s = tcp_listen(18091)
print("listen:", s != None)
c = tcp_accept(s)
print("accept:", c != None)
if c != None:
    print("got:", tcp_recv(c))
    print("sent:", tcp_send(c, "PONG"))
    tcp_close(c)
tcp_close(s)
""", lambda: "listen: True\naccept: True\ngot: PING\nsent: 4\n")

case("net_udp", """
u = udp_open(18092)
print("udp:", u != None, "tmo:", set_timeout(u, 3000))
r = udp_recv(u, 64)
print("1:", r["data"], r["host"])
r = udp_recv(u, 64)
print("2:", r["data"], r["host"])
print("send:", udp_send(u, "127.0.0.1", 18094, "OK"))
""", lambda: "udp: True tmo: True\n1: HELLO 127.0.0.1\n2: WORLD 127.0.0.1\nsend: 2\n")

case("http_more", """
r = http_post("127.0.0.1", 18081, "/submit", "hello")
print("post:", r["code"], r["body"])
x = http_raw("127.0.0.1", 18081, "/")
print("raw:", len(x) > 20, find(x, "Content-Length") >= 0)
y = http_get("127.0.0.1", 18081, "/")
print("get:", y["code"], y["body"])
""", lambda: "post: 200 POST:hello\nraw: True True\nget: 200 HELLO\n")


case("syntax_sugar", """
print("ab" * 3, 3 * "xy", "z" * 0, "q" * 1)
s = "-"
s *= 4
print(s)
print(1 < 2 < 3 and 3 > 2 > 1)
""", lambda: "ababab xyxyxy  q\n----\nTrue\n")

case("try_except", """
try:
    print(1 // 0)
    print("unreachable")
except:
    print("caught:", error())
try:
    print([1][9])
except:
    print("caught2")
    try:
        print("a" + 1)
    except:
        print("nested")
x = 0
try:
    x = 7
except:
    pass
print("x:", x)
""", lambda: "caught: Larkfly runtime error: division by zero\n\ncaught2\nnested\nx: 7\n")

case("slices", """
a = [1, 2, 3, 4, 5]
print(a[1:3], a[:2], a[3:], a[-2:], a[2:2], a[9:])
s = "Larkfly!"
print(s[1:4], s[:2], s[-1:], s[9:12])
n = 2
print(a[n:n+2], s[n:])
""", lambda: "[2, 3] [1, 2] [4, 5] [4, 5] [] []\nark La ! \n[3, 4] rkfly!\n")

case("heap_reset", """
m = heap_used()
x = str(1234)
print(heap_used() > m)
heap_reset(m)
print(heap_used() == m)
print("still ok")
""", lambda: "True\nTrue\nstill ok\n")

case("http_redirect", """
r = http_raw("127.0.0.1", 18081, "/start")
print("302:", find(r, "302") >= 0)
p = find(r, "Location: ")
rest = r[p+10:]
q = find(rest, "\\r\\n")
path = rest[:q]
print("go:", path)
r2 = http_raw("127.0.0.1", 18081, path)
print("200:", find(r2, "200") >= 0, "body:", r2[find(r2, "\\r\\n\\r\\n")+4:])
""", lambda: "302: True\ngo: /final\n200: True body: ARRIVED\n")

case("fixed_basic", """
x = 1.5
y = 2.25
print(x, y, -0.25, 12.345, 0.001)
print(x + y, y - x, x + 1, 3 + x, str(y))
print(-1.5 + 0.5, 0.5 - 1.0)
""", lambda: "1.5 2.25 -0.25 12.345 0.001\n3.75 0.75 2.5 4.5 2.25\n-1.0 -0.5\n")

case("fixed_compare", """
x = 1.5
print(x < 2.0, x > 2, x == 1.5, not x, not 0.0)
print(2.0 < 3, 1 < 2.0, 2.0 >= 2.0, 2.0 <= 1.9)
""", lambda: "True False True False True\nTrue True True False\n")

case("fixed_loop", """
x = 1.5
if x:
    print("truthy")
while x < 3.0:
    x = x + 0.5
print(x)
d = {"a": 1}
print(d, len(str(2.5)))
""", lambda: "truthy\n3.0\n{\"a\": 1} 3\n")


# ------------------------------------------------- v1.0: exception semantics
case("try_propagates", """
def boom():
    return 1 // 0

try:
    try:
        boom()
    except:
        print("inner handler")
        print(1 // 0)
except:
    print("outer caught:", error())
print("after")
""", lambda: "inner handler\n"
            "outer caught: Larkfly runtime error: division by zero\n\n"
            "after\n")

case("try_control", """
def findx(xs, bad):
    for x in xs:
        try:
            if x == bad:
                continue
            if x > 100:
                break
            print("ok", x)
        except:
            print("never")
    return "done"

def first_even():
    i = 0
    while True:
        try:
            if i % 2 == 0:
                return i
            i += 1
        except:
            return -1

i = 0
while i < 5:
    try:
        i += 1
        if i == 3:
            break
    except:
        pass
print(findx([1, 2, 3, 200, 4], 2), first_even(), i)
""", lambda: "ok 1\nok 3\ndone 0 3\n")

# ------------------------------------------------------ v1.0: integer bounds
case("int_edges", """
big = 1152921504606846975
small = -1152921504606846975
mn = -1152921504606846976
print(big, small, big - 1, small + 1)
print(-small, big // 1, big % 7, small // 7, small % 7)
print(2 ** 59, 2 ** 0, 2 ** 1, (-2) ** 3, 0 ** 0)
print(big + 0, small - 0, 0 - big, abs(small))
print(mn, mn + 1, mn // 2, mn % 2)
print(mn // 7, mn % 7, abs(mn + 1))
""", lambda: "1152921504606846975 -1152921504606846975 1152921504606846974 -1152921504606846974\n"
            "1152921504606846975 1152921504606846975 0 -164703072086692425 0\n"
            "576460752303423488 1 2 -8 1\n"
            "1152921504606846975 -1152921504606846975 -1152921504606846975 1152921504606846975\n"
            "-1152921504606846976 -1152921504606846975 -576460752303423488 0\n"
            "-164703072086692426 6 1152921504606846975\n")

case("int_overflow", """
big = 1152921504606846975
mn = -1152921504606846976
try:
    print(big + 1)
except:
    print("add:", error())
try:
    print(mn - 1)
except:
    print("sub:", error())
try:
    print(big * 2)
except:
    print("mul:", error())
try:
    print(big * big)
except:
    print("mul2:", error())
try:
    print(2 ** 60)
except:
    print("pow:", error())
try:
    print(mn // -1)
except:
    print("div:", error())
try:
    print(abs(mn))
except:
    print("abs:", error())
try:
    print(-mn)
except:
    print("neg:", error())
try:
    print(int("1152921504606846976"))
except:
    print("int:", error())
print("still alive")
""", lambda: "".join(
                "%s: Larkfly runtime error: integer overflow\n\n" % k
                for k in ("add", "sub", "mul", "mul2", "pow", "div", "abs", "neg", "int"))
            + "still alive\n")

case("fixed_overflow", """
x = 1.5
big = 1152921504606846975
y = 1152921504606846.975
print(y)
try:
    print(y + y)
except:
    print("fixbig:", error())
try:
    print(x + big)
except:
    print("fixadd:", error())
try:
    print(big + x)
except:
    print("fixadd2:", error())
print("cmp:", x < big, x > big, big > x, big < x, x <= big, big >= x)
""", lambda: "1152921504606846.975\n"
            "fixbig: Larkfly runtime error: integer overflow\n\n"
            "fixadd: Larkfly runtime error: integer overflow\n\n"
            "fixadd2: Larkfly runtime error: integer overflow\n\n"
            "cmp: True False True False True True\n")


def _gen_arith(seed=20260101, n=80):
    """Seeded integer-expression program over variables, plus its Python output."""
    import random
    rnd = random.Random(seed)
    edges = [0, 1, -1, 2, 3, 7, -7, 12345, -98765, 2 ** 40, -(2 ** 40),
             2 ** 59, 2 ** 60 - 1, -(2 ** 60 - 1), -(2 ** 60)]
    vals = {}
    lines = []
    for i in range(16):
        v = rnd.choice(edges) if rnd.random() < 0.4 else rnd.randint(-10 ** 9, 10 ** 9)
        vals["v%d" % i] = v
        lines.append("v%d = %d" % (i, v))
    outs = []
    while len(outs) < n:
        i, j = rnd.randrange(16), rnd.randrange(16)
        if i == j:
            continue
        op = rnd.choice(["+", "-", "*", "//", "%"])
        a, b = vals["v%d" % i], vals["v%d" % j]
        if op in ("//", "%") and b == 0:
            continue
        r = eval("(%d) %s (%d)" % (a, op, b))
        if not (-(2 ** 60) <= r <= 2 ** 60 - 1):
            continue
        lines.append("print(v%d %s v%d)" % (i, op, j))
        outs.append(str(r))
    return "\n".join(lines) + "\n", "\n".join(outs) + "\n"


_ARITH_SRC, _ARITH_WANT = _gen_arith()
case("arith_random", _ARITH_SRC, lambda: _ARITH_WANT)

# ------------------------------------------- v1.0: calling convention / ABI
case("many_params", """
def sum7(a, b, c, d, e, f, g):
    return a + b + c + d + e + f + g

def mix9(a, b, c, d, e, f, g, h, i):
    return a * 1000000 + b * 100000 + c * 10000 + d * 1000 + e * 100 + f * 10 + g + h - i

def six(a, b, c, d, e, f):
    return a - b - c - d - e - f

print(sum7(1, 2, 3, 4, 5, 6, 7), sum7(10, 20, 30, 40, 50, 60, 70))
print(mix9(1, 2, 3, 4, 5, 6, 7, 8, 9), mix9(9, 8, 7, 6, 5, 4, 3, 2, 1))
print(six(1, 2, 3, 4, 5, 6))
""", lambda: "28 280\n1234566 9876544\n-19\n")

case("resident_safety", """
def cat():
    return "a" + "b"

def sl(s):
    return s[1:]

def num(s):
    return int(s)

def rep(s):
    return s * 2

def deep():
    return cat() + sl("xyz")

acc = ""
i = 0
while i < 200:
    acc = acc + cat()
    acc = acc + sl("xyz")
    acc = acc + str(num("7"))
    acc = acc + rep("q")
    acc = acc + deep()
    i += 1
print(len(acc), acc[0:11], i)
""", lambda: "2200 abyz7qqabyz 200\n")

case("dict_stress", """
d = dict()
for i in range(200):
    d["k" + str(i)] = i * i
total = 0
for k in d:
    total += d[k]
print(len(d), total)
for i in range(100):
    pop(d, "k" + str(i * 2))
print(len(d), "k0" in d, "k1" in d, "k100" in d, "k198" in d, "k199" in d)
print(d["k1"], d["k3"], d["k99"], d["k199"], d["k0"], d["k198"])
d["k0"] = 42
print(len(d), "k0" in d, d["k0"], d["k1"])
""", lambda: "\n".join([
    "200 %d" % sum(i * i for i in range(200)),
    "100 False True False False True",
    "1 9 9801 39601 None None",
    "101 True 42 1"]) + "\n")

# ------------------------------------ v1.0 fix-3: static-audit regressions
case("try_return_value", """
def f():
    try:
        return 42
    except:
        return -1

def g():
    try:
        return "abc"
    except:
        return "x"

def h():
    i = 0
    while True:
        try:
            i += 1
            if i == 3:
                return i
        except:
            return -1

def k():
    try:
        return
    except:
        return 1

print(f(), g(), h(), k())
""", lambda: "42 abc 3 None\n")

case("try_return_caller_handler", """
def f():
    try:
        return 7
    except:
        return -1

try:
    print(f())
    print(1 // 0)
except:
    print("caught:", error())
""", lambda: "7\ncaught: Larkfly runtime error: division by zero\n\n")

case("fixed_mixed_large", """
x = 1.5
a = 144115188075855
b = 144115188075856
print(x + a, a + x)
print(x + b, b + x)
try:
    print(x + 1152921504606847)
except:
    print("ovf:", error())
""", lambda: "144115188075856.5 144115188075856.5\n"
            "144115188075857.5 144115188075857.5\n"
            "ovf: Larkfly runtime error: integer overflow\n\n")

case("fixed_cmp_equal", """
print(2 < 2.0, 2 > 2.0, 2 <= 2.0, 2 >= 2.0)
print(2.0 < 2, 2.0 > 2, 2.0 <= 2, 2.0 >= 2)
print(2 < 2.5, 2.5 > 2, 2 <= 2.5, 2.5 >= 2)
print(1 < 1.5, 1.5 > 1, 1 <= 1.5, 1.5 >= 1)
""", lambda: "False False True True\n"
            "False False True True\n"
            "True True True True\n"
            "True True True True\n")

case("fold_hidden_overflow", """
try:
    print((1152921504606846975 + 1) - 1)
except:
    print("a:", error())
try:
    print((1152921504606846975 + 1) * 0)
except:
    print("b:", error())
try:
    print(-2 ** 60)
except:
    print("c:", error())
print("ok")
""", lambda: "a: Larkfly runtime error: integer overflow\n\n"
            "b: Larkfly runtime error: integer overflow\n\n"
            "c: Larkfly runtime error: integer overflow\n\n"
            "ok\n")

case("int_parse_edges", """
print(int("1152921504606846975"), int("-1152921504606846975"))
print(int("-1152921504606846976"))
try:
    print(int("1152921504606846976"))
except:
    print("pos:", error())
try:
    print(int("-1152921504606846977"))
except:
    print("neg:", error())
""", lambda: "1152921504606846975 -1152921504606846975\n"
            "-1152921504606846976\n"
            "pos: Larkfly runtime error: integer overflow\n\n"
            "neg: Larkfly runtime error: integer overflow\n\n")

case("many_params_order", """
def seven(a, b, c, d, e, f, g):
    return a * 1000000 + b * 100000 + c * 10000 + d * 1000 + e * 100 + f * 10 + g

def note(x):
    print(x)
    return x

print(seven(note(1), note(2), note(3), note(4), note(5), note(6), note(7)))
""", lambda: "1\n2\n3\n4\n5\n6\n7\n1234567\n")

case("fixed_min_literal", """
y = -1152921504606846.976
print(y)
print(y + 0.0)
print(y == -1152921504606846.976, y < -1152921504606846.0)
try:
    print(y - 0.001)
except:
    print("ovf:", error())
""", lambda: "-1152921504606846.976\n-1152921504606846.976\nTrue True\n"
            "ovf: Larkfly runtime error: integer overflow\n\n")

ERROR_CASES = [
    ("divzero", "print(1 // 0)\n", b"division by zero"),
    ("typeerror", "print(1 + \"a\")\n", b"type mismatch"),
    ("indexerror", "print([1,2][9])\n", b"index out of range"),
    ("mixedparam", "def plus1(x):\n    return x + 1\nprint(plus1(\"s\"))\n", b"type mismatch"),
    ("assertfail", "assert 1 > 2\n", b"assertion failed"),
    ("overflow", "print(1152921504606846975 + 1)\n", b"integer overflow"),
    ("overflow_folded", "print(1152921504606846975 * 2)\n", b"integer overflow"),
    ("overflow_pow", "print(2 ** 60)\n", b"integer overflow"),
    # A handler left behind by return / break must never be used afterwards.
    ("stale_handler_return", "def f():\n    try:\n        return 1\n    except:\n        return 2\nf()\nprint(1 // 0)\n",
     b"division by zero"),
    ("stale_handler_break", "i = 0\nwhile i < 3:\n    try:\n        i += 1\n        break\n    except:\n        pass\nprint(1 // 0)\n",
     b"division by zero"),
]

COMPILE_ERROR_CASES = [
    ("lit_too_big", "print(1152921504606846976)\n", "61-bit"),
    ("lit_too_small", "print(-1152921504606846977)\n", "61-bit"),
    ("fixed_too_big", "print(1152921504606847.0)\n", "fixed-point literal out of range"),
    ("return_outside", "return 1\n", "outside a function"),
    ("break_outside", "break\n", "outside loop"),
    ("continue_outside", "continue\n", "outside loop"),
    ("unknown_fn", "nosuch()\n", "unknown function"),
    ("arg_count", "def f(a):\n    return a\nf(1, 2)\n", "expects 1 argument"),
    ("nested_def", "def f():\n    def g():\n        return 1\n", "nested function"),
    ("undefined_var", "print(nope)\n", "undefined variable"),
    ("bad_indent", "x = 1\nif x:\n    y = 2\n  z = 3\n", "inconsistent indentation"),
    ("redefine_builtin", "def len(x):\n    return x\n", "cannot redefine builtin"),
]


def start_net_servers():
    """In-process fake DNS + HTTP servers so glue_net is self-contained."""
    import socket as _s, threading as _t, struct as _st, time as _time
    def dns_srv():
        s = _s.socket(_s.AF_INET, _s.SOCK_DGRAM)
        try:
            s.bind(("127.0.0.1", 5354))
        except OSError:
            return
        while True:
            q, addr = s.recvfrom(1024)
            r = bytearray(q)
            r[2] = 0x81; r[3] = 0x80
            r[6] = 0; r[7] = 1
            r += b'\xc0\x0c' + _st.pack('>HHIH', 1, 1, 60, 4) + bytes([1, 2, 3, 4])
            s.sendto(bytes(r), addr)
    def http_srv():
        s = _s.socket()
        s.setsockopt(_s.SOL_SOCKET, _s.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", 18081)); s.listen(8)
        except OSError:
            return
        while True:
            c, _ = s.accept()
            req = c.recv(4096)
            if req.startswith(b'POST '):
                n = 0
                head = req.split(b'\r\n\r\n')[0]
                for line in head.split(b'\r\n'):
                    if line.lower().startswith(b'content-length:'):
                        n = int(line.split(b':', 1)[1])
                body = req.split(b'\r\n\r\n', 1)[1][:n]
                out = b'POST:' + body
                c.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: ' +
                          str(len(out)).encode() + b'\r\n'
                          b'Connection: close\r\n\r\n' + out)
            elif req.startswith(b'GET /start '):
                c.sendall(b'HTTP/1.1 302 Found\r\nLocation: /final\r\n'
                          b'Content-Length: 0\r\nConnection: close\r\n\r\n')
            elif req.startswith(b'GET /final '):
                c.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 7\r\n'
                          b'Connection: close\r\n\r\nARRIVED')
            else:
                c.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 5\r\n'
                          b'Connection: close\r\n\r\nHELLO')
            c.close()
    _t.Thread(target=dns_srv, daemon=True).start()
    _t.Thread(target=http_srv, daemon=True).start()
    _time.sleep(0.2)


def start_partner(name):
    """One-shot side threads for the socket-server / UDP test cases."""
    import socket as _s, threading as _t, time as _time
    if name == "net_server":
        def partner():
            for _ in range(50):
                _time.sleep(0.1)
                try:
                    c = _s.create_connection(("127.0.0.1", 18091), timeout=1)
                    c.sendall(b"PING")
                    c.recv(64)
                    c.close()
                    return
                except OSError:
                    continue
        _t.Thread(target=partner, daemon=True).start()
    elif name == "net_udp":
        def partner():
            u = _s.socket(_s.AF_INET, _s.SOCK_DGRAM)
            for _ in range(20):
                _time.sleep(0.1)
                u.sendto(b"HELLO", ("127.0.0.1", 18092))
                u.sendto(b"WORLD", ("127.0.0.1", 18092))
        _t.Thread(target=partner, daemon=True).start()


def main():
    start_net_servers()
    tmp = tempfile.mkdtemp(prefix="larkflytest_")
    if WIN:
        atexit.register(shutil.rmtree, tmp, ignore_errors=True)
    print(f"target={TARGET} tmp={tmp}" + (f" larktmp={LARK_TMP}" if WIN else ""))
    passed = failed = 0
    for name, src, oracle, argv in CASES:
        start_partner(name)
        path = os.path.join(tmp, name + (".exe" if WIN else ""))
        try:
            elf = compile_target(src)
        except Exception as exc:
            print(f"FAIL {name}: compile error: {exc}")
            failed += 1
            continue
        with open(path, "wb") as f:
            f.write(elf)
        os.chmod(path, 0o755)
        r = subprocess.run([path] + list(argv), capture_output=True, timeout=30,
                           env={**os.environ, "LARKFLY_GLUE_TEST": "VALUE"})
        want = oracle().encode()
        if r.returncode == 0 and r.stdout == want:
            print(f"PASS {name}  ({len(elf)} bytes)")
            passed += 1
        else:
            print(f"FAIL {name}: exit={r.returncode}")
            print("  expected:", want[:300])
            print("  actual  :", r.stdout[:300], r.stderr[:200])
            failed += 1
    for name, src, needle in ERROR_CASES:
        path = os.path.join(tmp, name + (".exe" if WIN else ""))
        with open(path, "wb") as f:
            f.write(compile_target(src))
        os.chmod(path, 0o755)
        r = subprocess.run([path], capture_output=True, timeout=10)
        if r.returncode == 1 and needle in r.stderr:
            print(f"PASS {name} (diagnostic)")
            passed += 1
        else:
            print(f"FAIL {name}: exit={r.returncode} stderr={r.stderr[:200]!r}")
            failed += 1
    for name, src, needle in COMPILE_ERROR_CASES:
        try:
            compile_target(src)
        except (CompileError, LarkflyError) as exc:
            if needle in str(exc):
                print(f"PASS {name} (compile diagnostic)")
                passed += 1
            else:
                print(f"FAIL {name}: wrong diagnostic: {exc}")
                failed += 1
        except Exception as exc:               # an internal crash is a failure
            print(f"FAIL {name}: compiler crashed: {exc!r}")
            failed += 1
        else:
            print(f"FAIL {name}: compiled without error")
            failed += 1
    print(f"\n{passed} passed, {failed} failed, {passed + failed} total")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
