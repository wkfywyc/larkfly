"""
Larkfly backend: AST -> x86-64 machine code (direct emission, no IR text step).
"""

import os
import struct
import sys

from .asm import *
from .frontend import *
from .runtime import (emit_runtime, emit_std_data, FIX_TAG, FIX_SCALE, TRUE, FALSE, NONE,
                      TYPE_STR, TYPE_DICT, OBJ_HDR, OP_ADD, OP_SUB, OP_MUL, OP_DIV, OP_MOD,
                      C_LT, C_LE, C_GT, C_GE, OP_POW)

ARITH_OPS = {"+": OP_ADD, "-": OP_SUB, "*": OP_MUL, "/": OP_DIV,
             "//": OP_DIV, "%": OP_MOD, "**": OP_POW}
CMP_OPS = {"==": E, "!=": NE, "<": L, "<=": LE, ">": G, ">=": GE}
CMP_RT = {"<": C_LT, "<=": C_LE, ">": C_GT, ">=": C_GE}
MASK = 0xFFFFFFFFFFFFFFFF
# A tagged integer is n << 3, so the payload is 61 bits, not 62.
INT_MIN = -(1 << 60)
INT_MAX = (1 << 60) - 1
TMP_SLOTS = 24
STD_STRINGS_ASSERT = "Larkfly runtime error: assertion failed\n"
ARG_REGS = [RDI, RSI, RDX, RCX, R8, R9]   # first 6 args go in registers
# Locals that live in registers instead of stack slots (callee-saved style:
# prologue pushes them, rt-calls protect them, epilogue pops them).
RESIDENT_REGS = [R13, R14, R15]


class CompileError(Exception):
    pass


class Frame:
    def __init__(self, name, params):
        self.name = name
        self.params = params
        self.slots = {}
        self.nslots = 0
        self.epi = "fn:" + name + ".epi"
        self.tmp = 0
        self.int_vars = set()
        self.regmap = {}          # local name -> resident register
        self.resident = []

    def slot(self, name):
        if name not in self.slots:
            self.slots[name] = self.nslots
            self.nslots += 1
        return self.slots[name]

    def new_tmp(self):
        i = self.tmp
        self.tmp += 1
        if self.tmp > TMP_SLOTS:
            raise CompileError("expression nesting too deep (temporary slots exhausted)")
        return "__tmp%d" % i


def disp(slot):
    return -8 * (slot + 1)


def collect_expr_names(e, out, lines=None, defs=None):
    """Every name appearing anywhere in an expression becomes a local slot.

    When `lines` is given, record the first source line of each Name read.
    When `defs` is given, also collect names bound inside the expression
    (currently only list-comprehension loop variables).
    """
    if isinstance(e, Name):
        out.add(e.v)
        if lines is not None and e.v not in lines:
            lines[e.v] = e.line
    elif isinstance(e, (Unary,)):
        collect_expr_names(e.a, out, lines, defs)
    elif isinstance(e, (Binary, Compare, BoolOp)):
        collect_expr_names(e.a, out, lines, defs)
        collect_expr_names(e.b, out, lines, defs)
    elif isinstance(e, Chain):
        collect_expr_names(e.a, out, lines, defs)
        for _, rhs in e.items:
            collect_expr_names(rhs, out, lines, defs)
    elif isinstance(e, Slice):
        collect_expr_names(e.a, out, lines, defs)
        if e.lo is not None: collect_expr_names(e.lo, out, lines, defs)
        if e.hi is not None: collect_expr_names(e.hi, out, lines, defs)
    elif isinstance(e, Call):
        for x in e.args:
            collect_expr_names(x, out, lines, defs)
    elif isinstance(e, Index):
        collect_expr_names(e.a, out, lines, defs)
        collect_expr_names(e.i, out, lines, defs)
    elif isinstance(e, ListLit):
        for x in e.elts:
            collect_expr_names(x, out, lines, defs)
    elif isinstance(e, DictLit):
        for k, v in e.pairs:
            collect_expr_names(k, out, lines, defs); collect_expr_names(v, out, lines, defs)
    elif isinstance(e, ListComp):
        if defs is not None:
            defs.add(e.var)
        out.add(e.var)
        collect_expr_names(e.elt, out, lines, defs)
        collect_expr_names(e.it, out, lines, defs)
        if e.cond is not None:
            collect_expr_names(e.cond, out, lines, defs)
    return out


def count_expr_uses(e, out):
    if isinstance(e, Name):
        out[e.v] = out.get(e.v, 0) + 1
    elif isinstance(e, Unary):
        count_expr_uses(e.a, out)
    elif isinstance(e, (Binary, Compare, BoolOp)):
        count_expr_uses(e.a, out); count_expr_uses(e.b, out)
    elif isinstance(e, Chain):
        count_expr_uses(e.a, out)
        for _, rhs in e.items: count_expr_uses(rhs, out)
    elif isinstance(e, Slice):
        count_expr_uses(e.a, out)
        if e.lo is not None: count_expr_uses(e.lo, out)
        if e.hi is not None: count_expr_uses(e.hi, out)
    elif isinstance(e, Call):
        for x in e.args: count_expr_uses(x, out)
    elif isinstance(e, Index):
        count_expr_uses(e.a, out); count_expr_uses(e.i, out)
    elif isinstance(e, ListLit):
        for x in e.elts: count_expr_uses(x, out)
    elif isinstance(e, DictLit):
        for k, v in e.pairs: count_expr_uses(k, out); count_expr_uses(v, out)
    elif isinstance(e, ListComp):
        count_expr_uses(e.elt, out); count_expr_uses(e.it, out)
        if e.cond is not None: count_expr_uses(e.cond, out)


def count_uses(stmts, out):
    for s in stmts:
        if isinstance(s, Assign):
            out[s.target.v if isinstance(s.target, Name) else ""] = \
                out.get(s.target.v if isinstance(s.target, Name) else "", 0) + 2
            count_expr_uses(s.value, out)
            if isinstance(s.target, Index): count_expr_uses(s.target.i, out)
        elif isinstance(s, (ExprStmt, Assert)):
            count_expr_uses(s.e if isinstance(s, ExprStmt) else s.test, out)
        elif isinstance(s, Return):
            if s.e is not None: count_expr_uses(s.e, out)
        elif isinstance(s, (If, While)):
            count_expr_uses(s.test, out); count_uses(s.body, out)
            if hasattr(s, "orelse"): count_uses(s.orelse, out)
        elif isinstance(s, Try):
            count_uses(s.body, out); count_uses(s.handler, out)
        elif isinstance(s, For):
            count_expr_uses(s.it, out); count_uses(s.body, out)


def contains_try(stmts):
    for st in stmts:
        if isinstance(st, Try): return True
        if isinstance(st, If) and (contains_try(st.body) or contains_try(st.orelse)): return True
        if isinstance(st, While) and contains_try(st.body): return True
        if isinstance(st, For) and contains_try(st.body): return True
    return False


def collect_names(stmts, out):
    for s in stmts:
        if isinstance(s, Assign):
            if isinstance(s.target, Name):
                out.add(s.target.v)
            collect_expr_names(s.value, out)
        elif isinstance(s, (ExprStmt, Assert)):
            collect_expr_names(s.e if isinstance(s, ExprStmt) else s.test, out)
        elif isinstance(s, Return):
            if s.e is not None:
                collect_expr_names(s.e, out)
        elif isinstance(s, For):
            out.add(s.var)
            collect_expr_names(s.it, out)
            collect_names(s.body, out)
        elif isinstance(s, If):
            collect_expr_names(s.test, out)
            collect_names(s.body, out)
            collect_names(s.orelse, out)
        elif isinstance(s, While):
            collect_expr_names(s.test, out)
            collect_names(s.body, out)
        elif isinstance(s, Try):
            collect_names(s.body, out)
            collect_names(s.handler, out)
    return out


def collect_frame_info(stmts, used, lines, defs):
    """Collect what one frame reads and what it binds.

    `used` receives every Name read by an expression in the frame, `lines`
    maps each such name to the first source line it appears on, and `defs`
    receives every name the frame binds: assignment targets (including
    augmented assignment), for-loop variables and list-comprehension loop
    variables.  Parameters are added by the caller.  Nested blocks are
    walked recursively so a binding anywhere in the frame counts.
    """
    for s in stmts:
        if isinstance(s, Assign):
            if isinstance(s.target, Name):
                defs.add(s.target.v)
            else:
                # An item-assignment target also reads its container and index.
                collect_expr_names(s.target, used, lines, defs)
            collect_expr_names(s.value, used, lines, defs)
        elif isinstance(s, ExprStmt):
            collect_expr_names(s.e, used, lines, defs)
        elif isinstance(s, Assert):
            collect_expr_names(s.test, used, lines, defs)
        elif isinstance(s, Return):
            if s.e is not None:
                collect_expr_names(s.e, used, lines, defs)
        elif isinstance(s, For):
            defs.add(s.var)
            collect_expr_names(s.it, used, lines, defs)
            collect_frame_info(s.body, used, lines, defs)
        elif isinstance(s, If):
            collect_expr_names(s.test, used, lines, defs)
            collect_frame_info(s.body, used, lines, defs)
            collect_frame_info(s.orelse, used, lines, defs)
        elif isinstance(s, While):
            collect_expr_names(s.test, used, lines, defs)
            collect_frame_info(s.body, used, lines, defs)
        elif isinstance(s, Try):
            collect_frame_info(s.body, used, lines, defs)
            collect_frame_info(s.handler, used, lines, defs)
    return used, lines, defs


def infer_int(e, int_vars=frozenset()):
    """Conservative: expressions provably producing a tagged integer.

    int_vars holds locals proven (by a whole-function assignment analysis) to
    hold integers only; it lets Name nodes use the direct integer fast paths.
    """
    if isinstance(e, Int):
        return True
    if isinstance(e, Name):
        return e.v in int_vars
    if isinstance(e, Unary):
        return e.op in ("-", "+") and infer_int(e.a, int_vars)
    if isinstance(e, Binary):
        return e.op in ARITH_OPS and infer_int(e.a, int_vars) and infer_int(e.b, int_vars)
    if isinstance(e, Call) and e.fn == "len" and len(e.args) == 1:
        return True
    if isinstance(e, Call) and e.fn == "int" and len(e.args) == 1:
        return True
    if isinstance(e, Call) and e.fn == "find" and len(e.args) == 2:
        return True
    if isinstance(e, Call) and e.fn in ("abs", "min", "max") and e.args:
        return all(infer_int(x, int_vars) for x in e.args)
    return False


def collect_assign_info(stmts, vals, loopvars):
    """Gather assignment values per local name and the set of for-loop vars."""
    for s in stmts:
        if isinstance(s, Assign) and isinstance(s.target, Name):
            vals.setdefault(s.target.v, []).append(s.value)
        elif isinstance(s, For):
            loopvars.add(s.var)
            collect_assign_info(s.body, vals, loopvars)
        elif isinstance(s, If):
            collect_assign_info(s.body, vals, loopvars)
            collect_assign_info(s.orelse, vals, loopvars)
        elif isinstance(s, While):
            collect_assign_info(s.body, vals, loopvars)
        elif isinstance(s, Try):
            collect_assign_info(s.body, vals, loopvars)
            collect_assign_info(s.handler, vals, loopvars)


def infer_int_locals(body, param_set):
    """Whole-function monotone fixpoint over assignment values."""
    vals, loopvars = {}, set()
    collect_assign_info(body, vals, loopvars)
    iv = set()
    while True:
        nxt = {v for v, vs in vals.items()
               if all(infer_int(x, iv) for x in vs)} - param_set - loopvars
        if nxt == iv:
            return iv
        iv = nxt


def collect_calls_expr(e, out):
    if isinstance(e, Call):
        out.append(e)
        for x in e.args:
            collect_calls_expr(x, out)
    elif isinstance(e, Unary):
        collect_calls_expr(e.a, out)
    elif isinstance(e, (Binary, Compare, BoolOp)):
        collect_calls_expr(e.a, out)
        collect_calls_expr(e.b, out)
    elif isinstance(e, Index):
        collect_calls_expr(e.a, out)
        collect_calls_expr(e.i, out)
    elif isinstance(e, ListLit):
        for x in e.elts:
            collect_calls_expr(x, out)
    elif isinstance(e, ListComp):
        collect_calls_expr(e.elt, out)
        collect_calls_expr(e.it, out)
        if e.cond is not None:
            collect_calls_expr(e.cond, out)
    elif isinstance(e, Chain):
        collect_calls_expr(e.a, out)
        for _, rhs in e.items:
            collect_calls_expr(rhs, out)
    elif isinstance(e, Slice):
        collect_calls_expr(e.a, out)
        if e.lo is not None: collect_calls_expr(e.lo, out)
        if e.hi is not None: collect_calls_expr(e.hi, out)
    elif isinstance(e, DictLit):
        for k, v in e.pairs:
            collect_calls_expr(k, out); collect_calls_expr(v, out)


def collect_calls_stmts(stmts, out):
    for s in stmts:
        if isinstance(s, Assign):
            collect_calls_expr(s.value, out)
        elif isinstance(s, ExprStmt):
            collect_calls_expr(s.e, out)
        elif isinstance(s, Return) and s.e is not None:
            collect_calls_expr(s.e, out)
        elif isinstance(s, If):
            collect_calls_expr(s.test, out)
            collect_calls_stmts(s.body, out)
            collect_calls_stmts(s.orelse, out)
        elif isinstance(s, While):
            collect_calls_expr(s.test, out)
            collect_calls_stmts(s.body, out)
        elif isinstance(s, For):
            collect_calls_expr(s.it, out)
            collect_calls_stmts(s.body, out)
        elif isinstance(s, Try):
            collect_calls_stmts(s.body, out)
            collect_calls_stmts(s.handler, out)
        elif isinstance(s, Assert):
            collect_calls_expr(s.test, out)


def infer_bool(e):
    """Expressions provably returning a tagged boolean (0x02/0x0A).

    Note: BoolOp is intentionally excluded -- Python's and/or return one of
    their operands, not a boolean.
    """
    if isinstance(e, (Compare, Chain, Bool, NoneLit)):
        return True
    if isinstance(e, Call) and e.fn in ("exists", "startswith") and e.args:
        return True
    if isinstance(e, Unary) and e.op == "not":
        return True
    return False


def fold(e):
    """Very small constant folder for integer arithmetic.

    Every intermediate step must stay a valid 61-bit integer.  A step that
    leaves [INT_MIN, INT_MAX] returns None, which abandons folding for the
    whole expression: the subexpressions are then emitted normally and the
    overflow is raised (and stays catchable) at run time.  This also rejects
    out-of-range integer literals, which expr(Int) reports at compile time.
    """
    if isinstance(e, Int):
        return e.v if INT_MIN <= e.v <= INT_MAX else None
    if isinstance(e, Unary) and e.op == "-":
        v = fold(e.a)
        if v is None:
            return None
        return -v if INT_MIN <= -v <= INT_MAX else None
    if isinstance(e, Unary) and e.op == "+":
        return fold(e.a)
    if isinstance(e, Binary):
        a, b = fold(e.a), fold(e.b)
        if a is None or b is None or e.op not in ("+", "-", "*", "//", "/", "%"):
            return None
        try:
            if e.op == "+": v = a + b
            elif e.op == "-": v = a - b
            elif e.op == "*": v = a * b
            elif e.op in ("//", "/"): v = a // b if b else None
            else: v = a % b if b else None
        except (ZeroDivisionError, OverflowError):
            return None
        if v is None or not (INT_MIN <= v <= INT_MAX):
            return None
        return v
    return None


class Compiler:
    def __init__(self, tree, features=frozenset(), target="linux"):
        self.tree = tree
        self.features = features
        self.target = _resolve_target(target)
        header = PE_HEADER_SIZE if self.target == "windows" else CODE_START
        self.a = Asm(header_size=header, target=self.target)
        self.funcs = {}
        self.main_stmts = []
        for s in tree:
            if isinstance(s, Func):
                if s.name in self.funcs:
                    raise CompileError(f"line {s.line}: duplicate function {s.name}")
                if s.name in self.BUILTIN_NAMES:
                    raise CompileError(f"line {s.line}: cannot redefine builtin {s.name!r}")
                self.funcs[s.name] = s
            else:
                self.main_stmts.append(s)
        self.f = None
        self.param_int = set()
        self.strings = {}       # text -> label
        self.uid = 0
        self.break_stack = []
        self.cont_stack = []
        self.try_stack = []     # loop depth at the entry of each active try
        self.use_residents = True

    def uniq(self, prefix):
        self.uid += 1
        return "%s.%d" % (prefix, self.uid)

    def is_int(self, e):
        return infer_int(e, self.f.int_vars)

    # -------------------------------------------------------------- helpers
    def load_slot(self, reg, slot):
        self.a.mov_rm(reg, RBP, disp(slot))

    def store_slot(self, slot, reg):
        self.a.mov_mr(RBP, disp(slot), reg)

    def emit_call(self, label):
        """Call a runtime routine, saving resident locals across it.

        Larkfly functions save their own residents in the prologue, so user-to-user
        calls need no extra work here.  Runtime routines are free to clobber
        r13-r15, and a frame may hold fewer residents than one of its callers,
        so every runtime call protects all three whenever the program keeps
        locals in registers at all.
        """
        if label.startswith("fn:"):
            self.a.call(label)
        elif self.use_residents:
            for r in RESIDENT_REGS:
                self.a.push_r(r)
            self.a.call(label)
            for r in reversed(RESIDENT_REGS):
                self.a.pop_r(r)
        else:
            self.a.call(label)

    def var_load(self, reg, name):
        r = self.f.regmap.get(name)
        if r is not None:
            self.a.mov_rr(reg, r)
        else:
            self.a.mov_rm(reg, RBP, disp(self.get_slot(name)))

    def var_store(self, name, reg=RAX):
        r = self.f.regmap.get(name)
        if r is not None:
            self.a.mov_rr(r, reg)
        else:
            self.a.mov_mr(RBP, disp(self.get_slot(name)), reg)

    def get_slot(self, name):
        if name not in self.f.slots:
            raise CompileError(f"undefined variable {name!r} in {self.f.name}")
        return self.f.slots[name]

    def tmp(self):
        return self.f.slot(self.f.new_tmp())

    def tmp_pair(self):
        name = self.f.new_tmp()
        return name, self.f.slot(name)

    def str_label(self, text):
        if text not in self.strings:
            self.strings[text] = "d:str:%d" % len(self.strings)
        return self.strings[text]

    # ----------------------------------------------------------- entry point
    def infer_param_ints(self):
        """Optimistic whole-program analysis: assume every parameter is an
        integer, then drop those with any non-integer call site (greatest
        fixpoint).  Lets recursive functions use direct integer arithmetic.
        """
        calls, local_int = {}, {}
        for name, fn in self.funcs.items():
            c = []
            collect_calls_stmts(fn.body, c)
            calls[name] = c
            local_int[name] = infer_int_locals(fn.body, set(fn.params))
        c = []
        collect_calls_stmts(self.main_stmts, c)
        calls["__main__"] = c
        local_int["__main__"] = infer_int_locals(self.main_stmts, set())

        P = {(f, i) for f, fn in self.funcs.items() for i in range(len(fn.params))}
        while True:
            nxt = set()
            for f, i in P:
                ok = True
                for caller, cs in calls.items():
                    fn = self.funcs.get(caller)
                    iv = set(local_int[caller])
                    if fn is not None:
                        iv |= {fn.params[j] for (g, j) in P if g == caller}
                    for c in cs:
                        if c.fn == f and i < len(c.args) and not infer_int(c.args[i], iv):
                            ok = False
                            break
                    if not ok:
                        break
                if ok:
                    nxt.add((f, i))
            if nxt == P:
                self.param_int = P
                return
            P = nxt

    def compile(self):
        a = self.a
        self.infer_param_ints()
        # A longjmp-style handler restores only rsp/rbp, and an error can unwind
        # through any frame between the raise site and the handler.  A program
        # that uses try/except therefore keeps every local in a stack slot;
        # without try/except a runtime error just terminates the process, so
        # register residents are safe.
        self.use_residents = not (contains_try(self.main_stmts)
                                  or any(contains_try(fn.body) for fn in self.funcs.values()))
        emit_runtime(a, self.features, target=self.target)
        for name, fn in self.funcs.items():
            self.emit_function(fn)
        self.emit_main()
        emit_std_data(a, self.features, target=self.target)
        self.emit_strings()
        if self.target == "windows":
            return a.pe("_start")
        return a.elf("_start")

    def prologue(self, frame, body):
        a = self.a
        self.f = frame
        self.break_stack = []
        self.cont_stack = []
        self.try_stack = []
        names = collect_names(body, set())
        param_set = set(frame.params)
        # Compile-time definition check: a name read anywhere in this frame
        # must be bound somewhere in the same frame (parameter, assignment
        # target, for-loop or comprehension variable).  Reads that happen
        # before the binding are still allowed -- slots start out as None.
        used, use_lines, defined = set(), {}, set(param_set)
        collect_frame_info(body, used, use_lines, defined)
        for n in sorted(used - defined):
            raise CompileError(f"line {use_lines[n]}: undefined variable {n!r}")
        # integer-local inference, plus whole-program parameter inference
        frame.int_vars = infer_int_locals(body, param_set)
        for i, p in enumerate(frame.params):
            if (frame.name, i) in self.param_int:
                frame.int_vars.add(p)
        for p in frame.params:
            frame.slot(p)
        for n in sorted(names - param_set):
            frame.slot(n)
        # temps are allocated during emission; reserve them up front.
        for i in range(TMP_SLOTS):
            frame.slot("__tmp%d" % i)
        # Register promotion: keep the most frequently used locals in registers.
        hot = {}
        count_uses(body, hot)
        order = sorted(names | param_set, key=lambda n: (-hot.get(n, 0), n))
        frame.resident = RESIDENT_REGS[:len(order)] if self.use_residents else []
        for name, reg in zip(order, frame.resident):
            frame.regmap[name] = reg
        a.push_r(RBP)
        a.mov_rr(RBP, RSP)
        a.sub_ri(RSP, 8 * frame.nslots)
        for r in frame.resident:
            a.push_r(r)
        p = len(frame.params)
        # Spill incoming arguments before anything clobbers the arg registers.
        if p <= len(ARG_REGS):
            for i, name in enumerate(frame.params):
                self.var_store(name, ARG_REGS[i])
        else:
            # The caller pushes every argument in source order (args[0] first,
            # so args[0] ends up at the highest address) before the call, so
            # argument i (0-based) sits at rbp + 16 + 8*(p - 1 - i).  The
            # callee's own resident pushes live below rbp and do not move it.
            for i, name in enumerate(frame.params):
                a.mov_rm(RAX, RBP, 16 + 8 * (p - 1 - i))
                self.var_store(name)
        # Initialise resident locals that are not parameters.
        for name in frame.regmap:
            if name not in param_set:
                a.mov_ri(RAX, NONE)
                self.var_store(name)
        # Bulk-initialise local (non-param, non-temp) slots to None.  Temporary
        # slots live in the lowest 24 qwords and are always written before
        # being read; param slots are already spilled above.
        nlocal = frame.nslots - TMP_SLOTS - p
        if nlocal:
            a.emit(0xFC)                   # cld
            a.mov_ri(RAX, NONE)
            a.mov_rr(RDI, RSP)
            a.add_ri(RDI, 8 * TMP_SLOTS)
            a.mov_ri(RCX, nlocal)
            a.emit(0xF3, 0x48, 0xAB)      # rep stosq

    def emit_function(self, fn):
        a = self.a
        frame = Frame(fn.name, fn.params)
        a.label("fn:" + fn.name)
        self.prologue(frame, fn.body)
        self.emit_block(fn.body)
        a.mov_ri(RAX, NONE)               # implicit return None on fallthrough
        a.label(frame.epi)
        for r in reversed(frame.resident):
            a.pop_r(r)
        a.leave()
        a.ret()
        self.f = None

    def emit_main(self):
        a = self.a
        frame = Frame("__main__", [])
        a.label("main")
        self.prologue(frame, self.main_stmts)
        self.emit_block(self.main_stmts)
        a.mov_ri(RAX, NONE)
        for r in reversed(frame.resident):
            a.pop_r(r)
        a.leave()
        a.ret()
        self.f = None

    def emit_block(self, stmts):
        for s in stmts:
            self.stmt(s)

    def emit_strings(self):
        a = self.a
        for text, label in self.strings.items():
            a.align(8)
            a.label(label)
            b = text.encode("utf-8")
            start = a.here()
            a.emit(struct.pack("<QQQQ", TYPE_STR, len(b), len(b), start + OBJ_HDR))
            a.emit(b)
            a.align(8)

    # ----------------------------------------------------------- statements
    def stmt(self, s):
        a = self.a
        if isinstance(s, Assign):
            self.assign(s)
        elif isinstance(s, ExprStmt):
            self.expr(s.e)
        elif isinstance(s, Try):
            self.try_stmt(s)
        elif isinstance(s, Assert):
            lbl = self.uniq("assert.ok")
            self.truthy_jump(s.test, lbl, when_false=False)
            a.mov_ri_label(RSI, "d:msg_assert")
            a.mov_ri(RDX, len(STD_STRINGS_ASSERT))
            self.emit_call("rt:die")
            a.label(lbl)
        elif isinstance(s, Return):
            if self.f.name == "__main__":
                raise CompileError(f"line {s.line}: 'return' outside a function")
            if s.e is None:
                a.mov_ri(RAX, NONE)
            else:
                self.expr(s.e)
            self.emit_handler_unwind(len(self.try_stack))
            a.jmp(self.f.epi)
        elif isinstance(s, Break):
            if not self.break_stack:
                raise CompileError(f"line {s.line}: 'break' outside loop")
            self.emit_handler_unwind(self.handlers_to_unwind())
            a.jmp(self.break_stack[-1])
        elif isinstance(s, Continue):
            if not self.cont_stack:
                raise CompileError(f"line {s.line}: 'continue' outside loop")
            self.emit_handler_unwind(self.handlers_to_unwind())
            a.jmp(self.cont_stack[-1])
        elif isinstance(s, Pass):
            pass
        elif isinstance(s, If):
            self.if_stmt(s)
        elif isinstance(s, While):
            self.while_stmt(s)
        elif isinstance(s, For):
            self.for_iter(s.it, [s.var], lambda: self.emit_block(s.body))
        elif isinstance(s, Func):
            raise CompileError(f"line {s.line}: nested function definitions are not supported")
        else:
            raise CompileError(f"unknown statement {s!r}")

    def assign(self, s):
        a = self.a
        if isinstance(s.target, Index):
            if not isinstance(s.target.a, Name):
                raise CompileError(f"line {s.line}: item assignment needs a named container")
            if s.op != "=":
                raise CompileError(f"line {s.line}: augmented item assignment is not supported")
            cname = s.target.a.v
            self.expr(s.target.i)
            a.push_r(RAX)               # key / index
            self.expr(s.value)
            a.mov_rr(RDX, RAX)         # value
            a.pop_r(RSI)               # key / index
            self.var_load(RDI, cname)
            self.emit_call("rt:item_set")
            self.var_store(cname, RAX)
            return
        if not isinstance(s.target, Name):
            raise CompileError(f"line {s.line}: only simple name assignment is supported")
        name = s.target.v
        if s.op == "=":
            self.expr(s.value)
            self.var_store(name)
            return
        op = ARITH_OPS.get(s.op[:-1])
        if op is None:
            raise CompileError(f"line {s.line}: unsupported assignment operator {s.op}")
        # fast path when the local is statically integer-only
        if (op in (OP_ADD, OP_SUB, OP_MUL) and self.is_int(s.value)
                and s.target.v in self.f.int_vars):
            self.expr(s.value)
            a.mov_rr(RBX, RAX)
            self.var_load(RAX, name)
            if op == OP_ADD:
                a.add_rr(RAX, RBX)
            elif op == OP_SUB:
                a.sub_rr(RAX, RBX)
            else:
                a.sar_ri(RAX, 3)
                a.imul_rr(RAX, RBX)
            a.jcc(O, "rt:err_ovf")
            self.var_store(name)
            return
        # dynamic dispatch: the slot may hold a string/list, exactly like Python
        self.expr(s.value)
        a.push_r(RAX)
        self.var_load(RSI, name)
        a.pop_r(RDX)
        a.mov_ri(RDI, op)
        self.emit_call("rt:arith")
        self.var_store(name)

    def emit_handler_unwind(self, n):
        """Pop the saved handler triples of the n innermost active try blocks
        back into the global handler cells (stack top is the innermost).

        RDX is the scratch pop target, not RAX: a `return` value is in RAX
        when this runs, and store_global only clobbers R11."""
        a = self.a
        for _ in range(n):
            for cell in ("d:err_rbp", "d:err_rsp", "d:err_pc"):
                a.pop_r(RDX); store_global(a, cell, RDX)

    def emit_handler_activate_outer(self):
        """Make the enclosing handler current without popping its saved triple.

        The longjmp lands with rsp exactly where the triple was pushed:
        [rsp] = rbp, [rsp+8] = rsp, [rsp+16] = pc of the outer handler.
        """
        a = self.a
        a.mov_rm(RAX, RSP, 16); store_global(a, "d:err_pc", RAX)
        a.mov_rm(RAX, RSP, 8); store_global(a, "d:err_rsp", RAX)
        a.mov_rm(RAX, RSP, 0); store_global(a, "d:err_rbp", RAX)

    def handlers_to_unwind(self):
        """Active try blocks that were entered inside the innermost loop."""
        depth = len(self.break_stack)
        n = 0
        for d in reversed(self.try_stack):
            if d < depth:
                break
            n += 1
        return n

    def try_stmt(self, s):
        a = self.a
        lh = self.uniq("try.handler")
        le = self.uniq("try.end")
        # Save the previous handler triple on the machine stack.  A longjmp
        # restores rsp to exactly this point, so nested try blocks work.
        for cell in ("d:err_pc", "d:err_rsp", "d:err_rbp"):
            load_global(a, RAX, cell)
            a.push_r(RAX)
        a.mov_ri_label(RAX, lh); store_global(a, "d:err_pc", RAX)
        a.mov_rr(RAX, RSP); store_global(a, "d:err_rsp", RAX)
        a.mov_rr(RAX, RBP); store_global(a, "d:err_rbp", RAX)
        self.try_stack.append(len(self.break_stack))
        self.emit_block(s.body)
        a.jmp(le)
        a.label(lh)
        # An error raised inside the handler must propagate to the enclosing
        # handler (or terminate the program), not jump back here forever.
        self.emit_handler_activate_outer()
        self.emit_block(s.handler)
        a.label(le)
        self.try_stack.pop()
        self.emit_handler_unwind(1)

    def truthy_jump(self, test, target, when_false=True):
        """Jump to target depending on truthiness of test.

        Statically known integer/boolean values skip the runtime truthiness
        call entirely: ZF=1 means falsy after the emitted flag-setting step.
        """
        a = self.a
        # Integer comparison in a condition position: emit native cmp + jcc,
        # skipping tagged-bool construction and the truthiness test entirely.
        if (isinstance(test, Compare) and test.op in CMP_OPS
                and self.is_int(test.a) and self.is_int(test.b)):
            self.expr(test.a)
            a.push_r(RAX)
            self.expr(test.b)
            a.mov_rr(RBX, RAX)
            a.pop_r(RAX)
            a.cmp_rr(RAX, RBX)
            cc = CMP_OPS[test.op]
            a.jcc(cc ^ 1 if when_false else cc, target)
            return
        self.expr(test)
        if self.is_int(test):
            a.cmp_ri(RAX, 0)
        elif infer_bool(test):
            a.and_ri(RAX, 8)               # TRUE=0x0A, FALSE=0x02 differ in bit 3
        else:
            a.mov_rr(RDI, RAX)
            self.emit_call("rt:truthy")
            a.cmp_ri(RAX, 0)
        a.jcc(E if when_false else NE, target)

    def if_stmt(self, s):
        a = self.a
        lelse = self.uniq("if.else")
        lend = self.uniq("if.end")
        self.truthy_jump(s.test, lelse, when_false=True)
        self.emit_block(s.body)
        a.jmp(lend)
        a.label(lelse)
        self.emit_block(s.orelse)
        a.label(lend)

    def while_stmt(self, s):
        a = self.a
        lstart = self.uniq("while.start")
        lend = self.uniq("while.end")
        a.label(lstart)
        self.truthy_jump(s.test, lend, when_false=True)
        self.break_stack.append(lend)
        self.cont_stack.append(lstart)
        self.emit_block(s.body)
        self.break_stack.pop()
        self.cont_stack.pop()
        a.jmp(lstart)
        a.label(lend)

    def for_iter(self, it_node, var_names, body_fn):
        """Emit a general iterator loop over a list/string, binding var_names[0]."""
        a = self.a
        var = var_names[0]
        s_obj = self.tmp()
        s_idx = self.tmp()
        lstart = self.uniq("for.start")
        lend = self.uniq("for.end")
        llist = self.uniq("for.list")
        lstr = self.uniq("for.str")
        lassign = self.uniq("for.assign")
        self.expr(it_node)
        # iterating a dict yields its keys
        lnotdict = self.uniq("for.notdict")
        a.mov_rr(RDI, RAX)
        a.and_ri(RDI, 7)
        a.cmp_ri(RDI, 1)
        a.jcc(NE, lnotdict)
        a.mov_rr(RBX, RAX)
        a.and_ri(RBX, -8)
        a.mov_rm(RCX, RBX, 0)
        a.cmp_ri(RCX, TYPE_DICT)
        a.jcc(NE, lnotdict)
        a.mov_rr(RDI, RAX)
        self.emit_call("rt:dict_keys")
        a.label(lnotdict)
        a.mov_mr(RBP, disp(s_obj), RAX)
        a.mov_mi32(RBP, disp(s_idx), 0)
        a.label(lstart)
        a.mov_rm(RAX, RBP, disp(s_obj))
        a.and_ri(RAX, 7)
        a.cmp_ri(RAX, 1)
        a.jcc(NE, "rt:err_type")
        a.mov_rm(RBX, RBP, disp(s_obj))
        a.and_ri(RBX, -8)
        a.mov_rm(RCX, RBX, 0)
        a.cmp_ri(RCX, TYPE_STR)
        a.jcc(E, lstr)
        a.cmp_ri(RCX, 2)
        a.jcc(NE, "rt:err_type")
        a.mov_rm(RDX, RBX, 8)
        a.mov_rm(R11, RBX, 24)
        a.mov_rm(R12, RBP, disp(s_idx))
        a.cmp_rr(R12, RDX)
        a.jcc(GE, lend)
        a.mov_rs(RAX, R11, R12, 8)
        a.jmp(lassign)
        a.label(lstr)
        a.mov_rm(RDX, RBX, 8)
        a.mov_rm(R12, RBP, disp(s_idx))
        a.cmp_rr(R12, RDX)
        a.jcc(GE, lend)
        a.mov_rm(RDI, RBP, disp(s_obj))
        a.mov_rr(RAX, R12)
        a.shl_ri(RAX, 3)
        a.mov_rr(RSI, RAX)
        self.emit_call("rt:index")
        a.label(lassign)
        self.var_store(var, RAX)
        a.mov_rm(RAX, RBP, disp(s_idx))
        a.add_ri(RAX, 1)
        a.mov_mr(RBP, disp(s_idx), RAX)
        self.break_stack.append(lend)
        self.cont_stack.append(lstart)
        body_fn()
        self.break_stack.pop()
        self.cont_stack.pop()
        a.jmp(lstart)
        a.label(lend)

    # ---------------------------------------------------------- expressions
    def expr(self, e):
        a = self.a
        if isinstance(e, Fix):
            if "fixed" not in self.features:
                raise CompileError(f"line {e.line}: fixed-point tag is not enabled for this program")
            # The tagged payload m is a 61-bit signed integer: a fixed-point
            # literal may span the full [INT_MIN, INT_MAX] range, so both
            # m = -2**60 (-1152921504606846.976) and m = 2**60-1 are legal.
            if not (INT_MIN <= e.v <= INT_MAX):
                raise CompileError(f"line {e.line}: fixed-point literal out of range")
            a.mov_ri(RAX, (e.v << 3) | FIX_TAG)
        elif isinstance(e, Int):
            if not (INT_MIN <= e.v <= INT_MAX):
                raise CompileError(f"line {e.line}: integer literal out of 61-bit range")
            a.mov_ri(RAX, (e.v << 3) & MASK)
        elif isinstance(e, Str):
            a.mov_ri_label(RAX, self.str_label(e.v))
            a.or_ri(RAX, 1)
        elif isinstance(e, Bool):
            a.mov_ri(RAX, TRUE if e.v else FALSE)
        elif isinstance(e, NoneLit):
            a.mov_ri(RAX, NONE)
        elif isinstance(e, Name):
            self.var_load(RAX, e.v)
        elif isinstance(e, ListLit):
            self.list_lit(e)
        elif isinstance(e, DictLit):
            self.dict_lit(e)
        elif isinstance(e, ListComp):
            self.list_comp(e)
        elif isinstance(e, Unary):
            self.unary(e)
        elif isinstance(e, Binary):
            self.binary(e)
        elif isinstance(e, Compare):
            self.compare(e)
        elif isinstance(e, Chain):
            self.chain(e)
        elif isinstance(e, Slice):
            self.slice(e)
        elif isinstance(e, BoolOp):
            self.boolop(e)
        elif isinstance(e, Call):
            self.call(e)
        elif isinstance(e, Index):
            self.expr(e.a)
            a.push_r(RAX)
            self.expr(e.i)
            a.mov_rr(RSI, RAX)
            a.pop_r(RDI)
            self.emit_call("rt:index")
        else:
            raise CompileError(f"unknown expression {e!r}")

    def dict_lit(self, e):
        a = self.a
        a.mov_ri(RDI, max(8, 1 << (len(e.pairs) * 2).bit_length()))
        self.emit_call("rt:make_dict")
        for k, v in e.pairs:
            a.push_r(RAX)                  # dict (may be replaced by growth)
            self.expr(k)
            a.push_r(RAX)
            self.expr(v)
            a.mov_rr(RDX, RAX)
            a.pop_r(RSI)
            a.pop_r(RDI)
            self.emit_call("rt:dict_set")
        return

    def list_lit(self, e):
        a = self.a
        n = len(e.elts)
        s = self.tmp()
        a.mov_ri(RDI, n)
        self.emit_call("rt:make_list")
        a.mov_mr(RBP, disp(s), RAX)
        for i, elt in enumerate(e.elts):
            self.expr(elt)
            a.mov_rr(R11, RAX)
            a.mov_rm(RBX, RBP, disp(s))
            a.and_ri(RBX, -8)
            a.mov_rm(RCX, RBX, 24)
            a.mov_mr(RCX, 8 * i, R11)
        a.mov_rm(RBX, RBP, disp(s))
        a.and_ri(RBX, -8)
        a.mov_mi32(RBX, 8, n)
        a.mov_rm(RAX, RBP, disp(s))

    def list_comp(self, e):
        a = self.a
        s_res = self.tmp()
        a.mov_ri(RDI, 0)
        self.emit_call("rt:make_list")
        a.mov_mr(RBP, disp(s_res), RAX)
        lskip = self.uniq("lc.skip")

        def body():
            if e.cond is not None:
                self.truthy_jump(e.cond, lskip, when_false=True)
            self.expr(e.elt)
            a.mov_rr(RSI, RAX)
            a.mov_rm(RDI, RBP, disp(s_res))
            self.emit_call("rt:list_push")
            a.mov_mr(RBP, disp(s_res), RAX)
            if e.cond is not None:
                a.label(lskip)

        self.for_iter(e.it, [e.var], body)
        a.mov_rm(RAX, RBP, disp(s_res))

    def unary(self, e):
        a = self.a
        if e.op == "not":
            self.expr(e.a)
            a.mov_rr(RDI, RAX)
            self.emit_call("rt:truthy")
            a.xor_ri(RAX, 1)
            a.shl_ri(RAX, 3)
            a.add_ri(RAX, 2)          # 10 = True, 2 = False
            return
        if e.op == "-" and isinstance(e.a, Int) and not (INT_MIN <= e.a.v <= INT_MAX):
            # The literal -1152921504606846976 (i.e. -2**60) is representable
            # even though the positive literal 1152921504606846976 is not.
            # Only a negated integer literal gets this exemption: the
            # expression -2 ** 60 is a Unary over a Binary, is not folded, and
            # still raises integer overflow at run time.
            v = -e.a.v
            if not (INT_MIN <= v <= INT_MAX):
                raise CompileError(f"line {e.line}: integer literal out of 61-bit range")
            a.mov_ri(RAX, (v << 3) & MASK)
            return
        if (e.op == "-" and isinstance(e.a, Fix) and "fixed" in self.features
                and not (INT_MIN <= e.a.v <= INT_MAX)):
            # The literal -1152921504606846.976 (m = -2**60) is representable
            # even though the positive literal 1152921504606846.976 (m = 2**60)
            # is not.  Only a negated fixed-point literal gets this exemption.
            v = -e.a.v
            if not (INT_MIN <= v <= INT_MAX):
                raise CompileError(f"line {e.line}: fixed-point literal out of range")
            a.mov_ri(RAX, (v << 3) | FIX_TAG)
            return
        if isinstance(e.a, Fix) and "fixed" in self.features:
            self.expr(e.a)
            if e.op == "-":
                a.and_ri(RAX, -8)
                a.neg_r(RAX)
                a.jcc(O, "rt:err_ovf")
                a.or_ri(RAX, FIX_TAG)
            return
        if not self.is_int(e.a):
            raise CompileError(f"line {e.line}: unary {e.op!r} requires an integer")
        self.expr(e.a)
        if e.op == "-":
            a.neg_r(RAX)
            a.jcc(O, "rt:err_ovf")

    def binary(self, e):
        a = self.a
        v = fold(e)
        # Fold only in-range results: an out-of-range constant must still fail
        # at run time (and stay catchable), exactly like a non-constant one.
        if v is not None and INT_MIN <= v <= INT_MAX:
            self.expr(Int(e.line, v))
            return
        op = ARITH_OPS[e.op]
        if self.is_int(e.a) and self.is_int(e.b) and op in (OP_ADD, OP_SUB, OP_MUL):
            self.expr(e.a)
            a.push_r(RAX)
            self.expr(e.b)
            a.mov_rr(RBX, RAX)
            a.pop_r(RAX)
            if op == OP_ADD:
                a.add_rr(RAX, RBX)
            elif op == OP_SUB:
                a.sub_rr(RAX, RBX)
            else:
                a.sar_ri(RAX, 3)
                a.imul_rr(RAX, RBX)
            a.jcc(O, "rt:err_ovf")
            return
        self.expr(e.a)
        a.push_r(RAX)
        self.expr(e.b)
        a.mov_rr(RDX, RAX)
        a.pop_r(RSI)
        a.mov_ri(RDI, op)
        self.emit_call("rt:arith")

    def compare(self, e):
        a = self.a
        if e.op in ("in", "not in"):
            self.expr(e.b)                 # container
            a.push_r(RAX)
            self.expr(e.a)                 # item
            a.mov_rr(RSI, RAX)
            a.pop_r(RDI)
            self.emit_call("rt:contains")
            if e.op == "not in":
                a.xor_ri(RAX, 8)          # swap True(10) <-> False(2)
            return
        if self.is_int(e.a) and self.is_int(e.b):
            self.expr(e.a)
            a.push_r(RAX)
            self.expr(e.b)
            a.mov_rr(RBX, RAX)
            a.pop_r(RAX)
            a.cmp_rr(RAX, RBX)
            a.setcc_r(CMP_OPS[e.op], RAX)
            a.movzx8_rr(RAX, RAX)
            a.shl_ri(RAX, 3)
            a.add_ri(RAX, 2)
            return
        if e.op in ("==", "!="):
            self.expr(e.a)
            a.push_r(RAX)
            self.expr(e.b)
            a.mov_rr(RSI, RAX)
            a.pop_r(RDI)
            self.emit_call("rt:eq")
            if e.op == "!=":
                a.xor_ri(RAX, 8)      # swap True(10) <-> False(2)
            return
        self.expr(e.a)
        a.push_r(RAX)
        self.expr(e.b)
        a.push_r(RAX)
        a.mov_ri(RDI, CMP_RT[e.op])
        a.pop_r(RDX)
        a.pop_r(RSI)
        self.emit_call("rt:cmp")

    def slice(self, e):
        a = self.a
        self.expr(e.a)
        a.push_r(RAX)
        if e.lo is None:
            a.mov_ri(RAX, NONE)
        else:
            self.expr(e.lo)
        a.push_r(RAX)
        if e.hi is None:
            a.mov_ri(RAX, NONE)
        else:
            self.expr(e.hi)
        a.mov_rr(RDX, RAX)
        a.pop_r(RSI)
        a.pop_r(RDI)
        self.emit_call("rt:slice")

    def chain(self, e):
        """Python-style chained comparison: each middle operand is evaluated
        exactly once, and the whole expression short-circuits like `and`."""
        a = self.a
        lname, lhs_slot = self.tmp_pair()
        self.expr(e.a)
        a.mov_mr(RBP, disp(lhs_slot), RAX)
        lend = self.uniq("chain.end")
        for op, rhs in e.items:
            rname, rhs_slot = self.tmp_pair()
            self.expr(rhs)
            a.mov_mr(RBP, disp(rhs_slot), RAX)
            self.compare(Compare(e.line, op, Name(e.line, lname), Name(e.line, rname)))
            a.and_ri(RAX, 8)             # TRUE=0x0A has bit 3 set
            a.mov_ri(RAX, FALSE)         # mov does not touch flags
            a.jcc(E, lend)
            a.mov_rm(RAX, RBP, disp(rhs_slot))
            a.mov_mr(RBP, disp(lhs_slot), RAX)
        a.mov_ri(RAX, TRUE)
        a.label(lend)

    def boolop(self, e):
        a = self.a
        lshort = self.uniq("bool.short")
        lend = self.uniq("bool.end")
        self.expr(e.a)
        a.push_r(RAX)                      # save the operand (and/or return it)
        if self.is_int(e.a):
            a.cmp_ri(RAX, 0)
        elif infer_bool(e.a):
            a.and_ri(RAX, 8)
        else:
            a.mov_rr(RDI, RAX)
            self.emit_call("rt:truthy")
            a.cmp_ri(RAX, 0)
        a.jcc(NE if e.op == "or" else E, lshort)
        a.pop_r(RAX)
        self.expr(e.b)
        a.jmp(lend)
        a.label(lshort)
        a.pop_r(RAX)
        a.label(lend)

    GLUE_BUILTINS = {
        # name: (arity, runtime entry)
        "args":       (0, "rt:args"),
        "env":        (1, "rt:getenv"),
        "exit":       (1, "rt:do_exit"),
        "read":       (1, "rt:read_file"),
        "exists":     (1, "rt:exists"),
        "run":        (1, "rt:run"),
        "strip":      (1, "rt:strip"),
        "keys":       (1, "rt:dict_keys"),
        "split":      (2, "rt:split"),
        "join":       (2, "rt:join"),
        "find":       (2, "rt:find"),
        "startswith": (2, "rt:startswith"),
        "replace":    (3, "rt:replace"),
        "pop":        (2, "rt:dict_pop"),
        "stdin":      (0, "rt:stdin"),
        "time":       (0, "rt:time"),
        "sleep":      (1, "rt:sleep"),
        "getcwd":     (0, "rt:getcwd"),
        "listdir":    (1, "rt:listdir"),
        "remove":     (1, "rt:remove"),
        "mkdir":      (1, "rt:mkdir"),
        "rename":     (2, "rt:rename"),
        "tcp_open":   (2, "rt:tcp_open"),
        "tcp_send":   (2, "rt:tcp_send"),
        "tcp_recv":   (1, "rt:tcp_recv"),
        "tcp_close":  (1, "rt:tcp_close"),
        "dns":        (3, "rt:dns_query"),
        "heap_used":  (0, "rt:heap_used"),
        "get":        (3, "rt:dict_get"),
        "error":      (0, "rt:error_msg"),
        "heap_reset": (1, "rt:heap_reset"),
        "http_get":   (3, "rt:http_get"),
        "dev_open":   (2, "rt:dev_open"),
        "dev_read":   (2, "rt:dev_read"),
        "dev_write":  (2, "rt:dev_write"),
        "dev_close":  (1, "rt:dev_close"),
        "dev_seek":   (2, "rt:dev_seek"),
        "dev_ioctl":  (3, "rt:dev_ioctl"),
        "dev_mmap":   (3, "rt:dev_mmap"),
        "peek":       (2, "rt:peek"),
        "poke":       (3, "rt:poke"),
        "peek32":     (2, "rt:peek32"),
        "poke32":     (3, "rt:poke32"),
        "port_access": (2, "rt:port_access"),
        "port_in":    (1, "rt:port_in"),
        "port_out":   (2, "rt:port_out"),
        "set_timeout": (2, "rt:set_timeout"),
        "tcp_listen": (1, "rt:tcp_listen"),
        "tcp_accept": (1, "rt:tcp_accept"),
        "udp_open":   (1, "rt:udp_open"),
        "udp_send":   (4, "rt:udp_send"),
        "udp_recv":   (2, "rt:udp_recv"),
        "http_post":  (4, "rt:http_post"),
        "http_raw":   (3, "rt:http_raw"),
    }

    # Builtins handled by explicit branches in call() instead of the
    # GLUE_BUILTINS table.  Kept as a table so the full builtin-name set is
    # derived in one place (BUILTIN_NAMES) and cannot drift from call().
    SPECIAL_BUILTINS = frozenset({
        "print", "write", "append", "upper", "lower", "dict", "lines",
        "abs", "min", "max", "len", "str", "int", "range", "push",
    })
    BUILTIN_NAMES = frozenset(GLUE_BUILTINS) | SPECIAL_BUILTINS

    def call(self, e):
        a = self.a
        name, args = e.fn, e.args
        # User-defined functions shadow builtins, as in Python.
        if name in self.funcs:
            fn = self.funcs[name]
            if len(args) != len(fn.params):
                raise CompileError(f"line {e.line}: {name}() expects {len(fn.params)} argument(s), got {len(args)}")
            if len(args) <= len(ARG_REGS):
                # evaluate into the stack (survives nested calls), then pop
                # straight into the argument registers
                for arg in args:
                    self.expr(arg)
                    a.push_r(RAX)
                for i in reversed(range(len(args))):
                    a.pop_r(ARG_REGS[i])
            else:
                # Evaluate left to right, like the register-argument path and
                # Python.  The first argument is pushed first, so it lands at
                # the highest address; prologue() reads them in that layout.
                for arg in args:
                    self.expr(arg)
                    a.push_r(RAX)
            self.emit_call("fn:" + name)
            if len(args) > len(ARG_REGS):
                a.add_ri(RSP, 8 * len(args))
            return
        if name == "print":
            for i, arg in enumerate(args):
                if i:
                    self.emit_call("rt:space")
                self.expr(arg)
                a.mov_rr(RDI, RAX)
                self.emit_call("rt:print_val")
            self.emit_call("rt:newline")
            a.mov_ri(RAX, NONE)
            return
        if name in self.GLUE_BUILTINS:
            want, target = self.GLUE_BUILTINS[name]
            if len(args) != want:
                raise CompileError(f"line {e.line}: {name}() expects {want} argument(s)")
            for arg in args:
                self.expr(arg)
                a.push_r(RAX)
            for i in reversed(range(want)):
                a.pop_r(ARG_REGS[i])
            self.emit_call(target)
            return
        if name in ("write", "append"):
            if len(args) != 2:
                raise CompileError(f"line {e.line}: {name}() expects 2 arguments")
            for arg in args:
                self.expr(arg)
                a.push_r(RAX)
            a.mov_ri(RDX, 1 if name == "append" else 0)
            a.pop_r(RSI)
            a.pop_r(RDI)
            self.emit_call("rt:write_file")
            return
        if name in ("upper", "lower"):
            if len(args) != 1:
                raise CompileError(f"line {e.line}: {name}() expects 1 argument")
            self.expr(args[0])
            a.mov_rr(RDI, RAX)
            a.mov_ri(RSI, 1 if name == "upper" else 0)
            self.emit_call("rt:case")
            return
        if name == "dict":
            if args:
                raise CompileError(f"line {e.line}: dict() expects 0 arguments")
            a.mov_ri(RDI, 4)
            self.emit_call("rt:make_dict")
            return
        if name == "lines":
            if len(args) != 1:
                raise CompileError(f"line {e.line}: lines() expects 1 argument")
            self.expr(args[0])
            a.push_r(RAX)
            a.mov_ri_label(RSI, self.str_label("\n"))
            a.or_ri(RSI, 1)
            a.pop_r(RDI)
            self.emit_call("rt:split")
            return
        if name == "abs":
            if len(args) != 1:
                raise CompileError(f"line {e.line}: abs() expects 1 argument")
            self.expr(args[0])
            a.mov_rr(RDI, RAX)
            self.emit_call("rt:abs")
            return
        if name in ("min", "max"):
            if len(args) != 2:
                raise CompileError(f"line {e.line}: {name}() expects 2 arguments")
            self.expr(args[0])
            a.push_r(RAX)
            self.expr(args[1])
            a.mov_rr(RDX, RAX)
            a.pop_r(RSI)
            a.mov_ri(RDI, 0 if name == "min" else 1)
            self.emit_call("rt:minmax")
            return
        if name in ("len", "str", "int", "range", "push"):
            if name == "range":
                if not 1 <= len(args) <= 3:
                    raise CompileError(f"line {e.line}: range() expects 1-3 arguments")
            elif len(args) != (2 if name == "push" else 1):
                raise CompileError(f"line {e.line}: {name}() expects {2 if name == 'push' else 1} argument(s)")
            if name == "push":
                self.expr(args[0])
                a.push_r(RAX)
                self.expr(args[1])
                a.mov_rr(RSI, RAX)
                a.pop_r(RDI)
                self.emit_call("rt:list_push")
                return
            self.expr(args[0])
            a.mov_rr(RDI, RAX)
            if name == "len":
                self.emit_call("rt:len")
            elif name == "str":
                self.emit_call("rt:to_str")
            elif name == "int":
                self.emit_call("rt:to_int")
            else:                       # range(start[, stop[, step]])
                if len(args) == 1:
                    self.emit_call("rt:to_int")
                    a.sar_ri(RAX, 3)
                    a.mov_rr(RDI, RAX)
                    self.emit_call("rt:range")
                    return
                for arg in args:
                    self.expr(arg)
                    a.mov_rr(RDI, RAX)
                    self.emit_call("rt:to_int")
                    a.sar_ri(RAX, 3)
                    a.push_r(RAX)
                if len(args) == 3:
                    a.pop_r(RDX)
                else:
                    a.mov_ri(RDX, 1)
                a.pop_r(RSI)
                a.pop_r(RDI)
                self.emit_call("rt:range2")
            return
        raise CompileError(f"line {e.line}: unknown function {name!r}")


def program_features(tree, flavor="auto"):
    """Per-program tag scheme: scan the whole AST, then decide which optional
    value tags this particular binary needs.  An unused tag code is literally
    absent from the emitted runtime.
    """
    found = set()

    def walk(o):
        if isinstance(o, Fix):
            found.add("fixed")
        if hasattr(o, "__dataclass_fields__"):
            for k in o.__dataclass_fields__:
                if k != "line":
                    walk(getattr(o, k))
        elif isinstance(o, (list, tuple)):
            for x in o:
                walk(x)

    walk(tree)
    if flavor == "compat":
        if "fixed" in found:
            raise CompileError("fixed-point literals are disabled in compat flavor")
        return frozenset()
    if flavor == "float":
        return frozenset({"fixed"})
    if flavor != "auto":
        raise CompileError(f"unknown flavor {flavor!r}")
    return frozenset(found)


def _resolve_target(target):
    """None means the host platform; only "linux" and "windows" are valid."""
    if target is None:
        target = "windows" if sys.platform == "win32" else "linux"
    if target not in ("linux", "windows"):
        raise CompileError("unknown target %r (expected 'linux' or 'windows')" % (target,))
    return target


def compile_source(src, flavor="auto", target=None):
    tree = parse(src)
    return Compiler(tree, program_features(tree, flavor), target=target).compile()


def compile_with_report(src, flavor="auto", target=None):
    tree = parse(src)
    features = program_features(tree, flavor)
    return Compiler(tree, features, target=target).compile(), sorted(features)


def compile_file(src_path, out_path):
    with open(src_path, "r", encoding="utf-8") as f:
        src = f.read()
    elf = compile_source(src)
    with open(out_path, "wb") as f:
        f.write(elf)
    os.chmod(out_path, 0o755)
    return elf
