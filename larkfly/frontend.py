"""
Larkfly frontend: indentation-aware lexer, Pratt parser, AST.

Grammar sketch (Python-flavoured, statically compiled):

program    := statement*
statement  := 'def' NAME '(' params ')' ':' suite
            | 'if' expr ':' suite ('elif' expr ':' suite)* ('else' ':' suite)?
            | 'while' expr ':' suite
            | 'for' NAME 'in' expr ':' suite
            | 'return' expr? | 'break' | 'continue' | 'pass'
            | target ('=' | '+=' | '-=' | '*=' | '/=' | '//=' | '%=' | '**=') expr
            | expr
suite      := NEWLINE INDENT statement+ DEDENT | simple_statement
"""

from dataclasses import dataclass, field

# ---------------------------------------------------------------------- AST
@dataclass
class Node:
    line: int = 0

@dataclass
class Int(Node):      v: int = 0
@dataclass
class Fix(Node):      v: int = 0   # fixed-point: value * 1000
@dataclass
class Str(Node):      v: str = ""
@dataclass
class Bool(Node):     v: bool = False
@dataclass
class NoneLit(Node):  pass
@dataclass
class Name(Node):     v: str = ""
@dataclass
class ListLit(Node):  elts: list = field(default_factory=list)

@dataclass
class DictLit(Node):  pairs: list = field(default_factory=list)
@dataclass
class ListComp(Node): elt: object = None; var: str = ""; it: object = None; cond: object = None
@dataclass
class Unary(Node):    op: str = ""; a: object = None
@dataclass
class Binary(Node):   op: str = ""; a: object = None; b: object = None
@dataclass
class BoolOp(Node):   op: str = ""; a: object = None; b: object = None
@dataclass
class Compare(Node):  op: str = ""; a: object = None; b: object = None
@dataclass
class Chain(Node):    a: object = None; items: list = field(default_factory=list)
@dataclass
class Assert(Node):   test: object = None
@dataclass
class Try(Node):      body: list = field(default_factory=list); handler: list = field(default_factory=list)
@dataclass
class Slice(Node):    a: object = None; lo: object = None; hi: object = None
@dataclass
class Call(Node):     fn: str = ""; args: list = field(default_factory=list)
@dataclass
class Index(Node):    a: object = None; i: object = None

@dataclass
class Assign(Node):   target: object = None; value: object = None; op: str = "="
@dataclass
class ExprStmt(Node): e: object = None
@dataclass
class Return(Node):   e: object = None
@dataclass
class Break(Node):    pass
@dataclass
class Continue(Node): pass
@dataclass
class Pass(Node):     pass
@dataclass
class If(Node):       test: object = None; body: list = field(default_factory=list); orelse: list = field(default_factory=list)
@dataclass
class While(Node):    test: object = None; body: list = field(default_factory=list)
@dataclass
class For(Node):      var: str = ""; it: object = None; body: list = field(default_factory=list)
@dataclass
class Func(Node):     name: str = ""; params: list = field(default_factory=list); body: list = field(default_factory=list)


KEYWORDS = {"assert", "try", "except", "def", "return", "if", "elif", "else", "while", "for", "in", "not",
            "and", "or", "True", "False", "None", "break", "continue", "pass"}

THREE_OPS = ["//=", "**="]
MULTI_OPS = ["==", "!=", "<=", ">=", "//", "+=", "-=", "*=", "/=", "%=", "**"]
SINGLE_OPS = set("+-*/%()[],:=<>{}")


class LarkflyError(Exception):
    def __init__(self, msg, line=0):
        super().__init__(f"line {line}: {msg}" if line else msg)
        self.line = line


@dataclass
class Tok:
    k: str
    v: object
    line: int


class Lexer:
    def __init__(self, src):
        self.src = src
        self.toks = []
        self._scan()

    def _emit(self, k, v, line):
        self.toks.append(Tok(k, v, line))

    def _scan(self):
        indents = [0]
        lines = self.src.splitlines()
        n = len(lines)
        i = 0
        while i < n:
            raw = lines[i]
            lineno = i + 1
            i += 1
            # count indentation
            col = 0
            while col < len(raw) and raw[col] in " \t":
                col += 4 if raw[col] == "\t" else 1
                # careful: col counts logical columns, not characters
            logical = 0
            pos = 0
            while pos < len(raw) and raw[pos] in " \t":
                logical += 4 if raw[pos] == "\t" else 1
                pos += 1
            content = raw[pos:]
            stripped = content.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if logical > indents[-1]:
                indents.append(logical)
                self._emit("INDENT", None, lineno)
            elif logical < indents[-1]:
                while logical < indents[-1]:
                    indents.pop()
                    self._emit("DEDENT", None, lineno)
                if logical != indents[-1]:
                    raise LarkflyError("inconsistent indentation", lineno)
            self._lex_line(content, lineno)
            self._emit("NEWLINE", None, lineno)
        while len(indents) > 1:
            indents.pop()
            self._emit("DEDENT", None, n + 1)
        self._emit("EOF", None, n + 1)

    def _lex_line(self, s, line):
        p, n = 0, len(s)
        while p < n:
            c = s[p]
            if c in " \t\r":
                p += 1
                continue
            if c == "#":
                break
            if c.isalpha() or c == "_":
                q = p + 1
                while q < n and (s[q].isalnum() or s[q] == "_"):
                    q += 1
                w = s[p:q]
                # "not in" is a single comparison operator, like Python
                if w == "not":
                    r = q
                    while r < n and s[r] in " \t":
                        r += 1
                    if s[r:r + 2] == "in" and (r + 2 == n or not (s[r + 2].isalnum() or s[r + 2] == "_")):
                        self._emit("OP", "not in", line)
                        p = r + 2
                        continue
                self._emit("KW" if w in KEYWORDS else "NAME", w, line)
                p = q
                continue
            if c.isdigit():
                q = p
                while q < n and s[q].isdigit():
                    q += 1
                if q + 1 < n and s[q] == "." and s[q+1].isdigit():
                    r = q + 1
                    while r < n and s[r].isdigit():
                        r += 1
                    frac = s[q+1:r]
                    if len(frac) > 3:
                        raise LarkflyError("fixed-point literals allow at most 3 decimals", line)
                    m = int(s[p:q]) * 1000 + int(frac.ljust(3, "0"))
                    self._emit("FIX", m, line)
                    p = r
                else:
                    self._emit("INT", int(s[p:q]), line)
                    p = q
                continue
            if c in "\"'":
                quote = c
                q = p + 1
                buf = []
                while q < n and s[q] != quote:
                    if s[q] == "\\":
                        q += 1
                        if q >= n:
                            raise LarkflyError("unterminated escape", line)
                        esc = s[q]
                        buf.append({"n": "\n", "t": "\t", "r": "\r", "0": "\0",
                                    "\\": "\\", "'": "'", '"': '"'}.get(esc, esc))
                        q += 1
                    else:
                        buf.append(s[q])
                        q += 1
                if q >= n:
                    raise LarkflyError("unterminated string literal", line)
                self._emit("STR", "".join(buf), line)
                p = q + 1
                continue
            three = s[p:p + 3]
            if three in THREE_OPS:
                self._emit("OP", three, line)
                p += 3
                continue
            two = s[p:p + 2]
            if two in MULTI_OPS:
                self._emit("OP", two, line)
                p += 2
                continue
            if c in SINGLE_OPS:
                self._emit("OP", c, line)
                p += 1
                continue
            raise LarkflyError(f"unexpected character {c!r}", line)


BP = {"or": 1, "and": 2,
      "==": 4, "!=": 4, "<": 4, "<=": 4, ">": 4, ">=": 4, "in": 4, "not in": 4,
      "+": 5, "-": 5, "*": 6, "/": 6, "//": 6, "%": 6, "**": 7}
CMP_OPS = {"==", "!=", "<", "<=", ">", ">=", "in", "not in"}
ASSIGN_OPS = {"=", "+=", "-=", "*=", "/=", "//=", "%=", "**="}


class Parser:
    def __init__(self, toks):
        self.t = toks
        self.p = 0

    def peek(self, k=0):
        return self.t[min(self.p + k, len(self.t) - 1)]

    def at(self, kind, val=None):
        t = self.peek()
        return t.k == kind and (val is None or t.v == val)

    def take(self):
        t = self.peek()
        self.p += 1
        return t

    def expect(self, kind, val=None):
        t = self.peek()
        if t.k != kind or (val is not None and t.v != val):
            raise LarkflyError(f"expected {kind if val is None else val!r}, got {t.k}:{t.v!r}", t.line)
        return self.take()

    def skip_newlines(self):
        while self.at("NEWLINE"):
            self.take()

    # ------------------------------------------------------------- statements
    def program(self):
        stmts = []
        self.skip_newlines()
        while not self.at("EOF"):
            stmts.append(self.statement())
            self.skip_newlines()
        return stmts

    def suite(self, line):
        if self.at("NEWLINE"):
            self.take()
            if not self.at("INDENT"):
                raise LarkflyError("expected indented block", line)
            self.take()
            body = []
            self.skip_newlines()
            while not self.at("DEDENT") and not self.at("EOF"):
                body.append(self.statement())
                self.skip_newlines()
            if self.at("DEDENT"):
                self.take()
            return body
        return [self.simple_statement()]

    def statement(self):
        t = self.peek()
        if t.k == "KW" and t.v == "def":
            return self.funcdef()
        if t.k == "KW" and t.v == "if":
            return self.ifstmt()
        if t.k == "KW" and t.v == "try":
            return self.trystmt()
        if t.k == "KW" and t.v == "while":
            return self.whilestmt()
        if t.k == "KW" and t.v == "for":
            return self.forstmt()
        return self.simple_statement()

    def simple_statement(self):
        t = self.peek()
        if t.k == "KW" and t.v == "return":
            self.take()
            e = None if (self.at("NEWLINE") or self.at("EOF") or self.at("DEDENT")) else self.expr()
            return Return(t.line, e)
        if t.k == "KW" and t.v == "break":
            self.take(); return Break(t.line)
        if t.k == "KW" and t.v == "continue":
            self.take(); return Continue(t.line)
        if t.k == "KW" and t.v == "assert":
            self.take()
            return Assert(t.line, self.expr())
        if t.k == "KW" and t.v == "pass":
            self.take(); return Pass(t.line)
        # Parse the left-hand side as an expression first: this allows both
        # `x = v` and `d[k] = v` (dict item assignment).
        e = self.expr()
        if self.peek().k == "OP" and self.peek().v in ASSIGN_OPS:
            op = self.take().v
            if not isinstance(e, (Name, Index)):
                raise LarkflyError("invalid assignment target", t.line)
            val = self.expr()
            return Assign(t.line, e, val, op)
        return ExprStmt(t.line, e)

    def funcdef(self):
        t = self.take()
        name = self.expect("NAME").v
        self.expect("OP", "(")
        params = []
        if not self.at("OP", ")"):
            while True:
                params.append(self.expect("NAME").v)
                if not self.at("OP", ","):
                    break
                self.take()
        self.expect("OP", ")")
        self.expect("OP", ":")
        body = self.suite(t.line)
        return Func(t.line, name, params, body)

    def trystmt(self):
        t = self.take()
        self.expect("OP", ":")
        body = self.suite(t.line)
        self.skip_newlines()
        if not (self.at("KW", "except")):
            raise LarkflyError("try requires an except block", t.line)
        self.take()
        self.expect("OP", ":")
        handler = self.suite(t.line)
        return Try(t.line, body, handler)

    def ifstmt(self):
        t = self.take()
        test = self.expr()
        self.expect("OP", ":")
        body = self.suite(t.line)
        orelse = []
        if self.at("KW", "elif"):
            orelse = [self.ifstmt()]
        elif self.at("KW", "else"):
            e = self.take()
            self.expect("OP", ":")
            orelse = self.suite(e.line)
        return If(t.line, test, body, orelse)

    def whilestmt(self):
        t = self.take()
        test = self.expr()
        self.expect("OP", ":")
        return While(t.line, test, self.suite(t.line))

    def forstmt(self):
        t = self.take()
        var = self.expect("NAME").v
        self.expect("KW", "in")
        it = self.expr()
        self.expect("OP", ":")
        return For(t.line, var, it, self.suite(t.line))

    # ------------------------------------------------------------ expressions
    def expr(self, minbp=0):
        t = self.peek()
        left = self.prefix()
        while True:
            t = self.peek()
            # postfix
            if t.k == "OP" and t.v == "(" and 8 >= minbp:
                args = []
                self.take()
                if not self.at("OP", ")"):
                    while True:
                        args.append(self.expr())
                        if not self.at("OP", ","):
                            break
                        self.take()
                        if self.at("OP", ")"):
                            break
                self.expect("OP", ")")
                if not isinstance(left, Name):
                    raise LarkflyError("only named function calls are supported", t.line)
                left = Call(t.line, left.v, args)
                continue
            if t.k == "OP" and t.v == "[" and 8 >= minbp:
                self.take()
                if self.at("OP", ":"):
                    lo = None
                else:
                    lo = self.expr()
                if self.at("OP", ":"):
                    self.take()
                    hi = None if self.at("OP", "]") else self.expr()
                    self.expect("OP", "]")
                    left = Slice(t.line, left, lo, hi)
                    continue
                self.expect("OP", "]")
                left = Index(t.line, left, lo)
                continue
            # 'and'/'or' are keywords but still ordinary precedence-bearing ops
            opname = t.v if t.k in ("OP", "KW") else None
            if opname is None or opname not in BP or BP[opname] < minbp:
                break
            op = self.take().v
            bp = BP[op]
            right = self.expr(bp if op == "**" else bp + 1)
            if op in CMP_OPS:
                # Python-style chained comparison: 1 < x <= 10
                nxt = self.peek()
                nop = nxt.v if nxt.k in ("OP", "KW") else None
                if nop in CMP_OPS:
                    items = [(op, right)]
                    while True:
                        nxt = self.peek()
                        nop = nxt.v if nxt.k in ("OP", "KW") else None
                        if nop not in CMP_OPS:
                            break
                        o = self.take().v
                        items.append((o, self.expr(BP[nop] + 1)))
                    left = Chain(t.line, left, items)
                else:
                    left = Compare(t.line, op, left, right)
            elif op in ("and", "or"):
                left = BoolOp(t.line, op, left, right)
            else:
                left = Binary(t.line, op, left, right)
        return left

    def prefix(self):
        t = self.take()
        if t.k == "INT":
            return Int(t.line, t.v)
        if t.k == "FIX":
            return Fix(t.line, t.v)
        if t.k == "STR":
            # implicit adjacent string concatenation
            v = t.v
            while self.peek().k == "STR":
                v += self.take().v
            return Str(t.line, v)
        if t.k == "NAME":
            return Name(t.line, t.v)
        if t.k == "KW" and t.v in ("True", "False"):
            return Bool(t.line, t.v == "True")
        if t.k == "KW" and t.v == "None":
            return NoneLit(t.line)
        if t.k == "OP" and t.v == "(":
            e = self.expr()
            self.expect("OP", ")")
            return e
        if t.k == "OP" and t.v == "[":
            return self.listexpr(t.line)
        if t.k == "OP" and t.v == "{":
            return self.dictexpr(t.line)
        if t.k == "KW" and t.v == "not":
            return Unary(t.line, "not", self.expr(3))
        if t.k == "OP" and t.v in ("-", "+"):
            return Unary(t.line, t.v, self.expr(7))
        raise LarkflyError(f"unexpected token {t.k}:{t.v!r} in expression", t.line)

    def listexpr(self, line):
        if self.at("OP", "]"):
            self.take()
            return ListLit(line, [])
        first = self.expr()
        if self.at("KW", "for"):
            self.take()
            var = self.expect("NAME").v
            self.expect("KW", "in")
            it = self.expr(3)     # stop before comparison/arithmetic binds too far
            cond = None
            if self.at("KW", "if"):
                self.take()
                cond = self.expr()
            self.expect("OP", "]")
            return ListComp(line, first, var, it, cond)
        elts = [first]
        while self.at("OP", ","):
            self.take()
            if self.at("OP", "]"):
                break
            elts.append(self.expr())
        self.expect("OP", "]")
        return ListLit(line, elts)


    def dictexpr(self, line):
        pairs = []
        if not self.at("OP", "}"):
            while True:
                k = self.expr()
                self.expect("OP", ":")
                v = self.expr()
                pairs.append((k, v))
                if not self.at("OP", ","):
                    break
                self.take()
                if self.at("OP", "}"):
                    break
        self.expect("OP", "}")
        return DictLit(line, pairs)


def parse(src):
    return Parser(Lexer(src).toks).program()
