#!/usr/bin/env python3
"""Unit tests for the x86-64 encoder and the ELF64 writer.

These need no Linux and no compiler toolchain: every case checks emitted bytes
against an independently derived encoding, and a round-trip section decodes
every instruction the encoder can emit with capstone and compares the decoded
mnemonic / register / displacement / immediate with the request.

Run with `python3 tests/test_asm.py`.

The fixed-vector / ELF checks need only Python and run on any platform.  The
round-trip section needs the optional development dependency capstone:

    pip install -r requirements-dev.txt

Without capstone the round-trip section is skipped (the fixed checks still run
and the script exits 0).  LARKFLY_CAPSTONE_PATH may point at a directory holding a
capstone install to override the normal import.
"""

import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from larkfly.asm import (Asm, BASE, CODE_START, EHDR_SIZE, PHDR_SIZE,
                      RAX, RCX, RDX, RBX, RSP, RBP, RSI, RDI,
                      R8, R9, R10, R11, R12, R13, R14, R15,
                      O, E, NE, L, GE, LE, G, S)
from larkfly.codegen import compile_source

FAILED = []
PASSED = 0


def check(name, got, want):
    global PASSED
    if got == want:
        PASSED += 1
    else:
        FAILED.append(f"{name}\n    got  {got!r}\n    want {want!r}")


def enc(fn):
    """Bytes emitted by fn(asm), without the reserved ELF header area."""
    a = Asm()
    fn(a)
    return bytes(a.buf[CODE_START:])


def hx(b):
    return bytes(b).hex()


# ----------------------------------------------------------------- encodings
# Each vector is derived by hand from the Intel encoding rules
# (REX.W = 0x48, ModRM = mod<<6 | reg<<3 | rm, SIB = scale<<6 | index<<3 | base).
# Every vector has been re-checked against capstone.
VECTORS = [
    # mov
    ("mov rax, rbx",            lambda a: a.mov_rr(RAX, RBX),              "4889d8"),
    ("mov r8, rax",             lambda a: a.mov_rr(R8, RAX),               "4989c0"),
    ("mov rax, r13",            lambda a: a.mov_rr(RAX, R13),              "4c89e8"),
    ("mov rax, [rbp-8]",        lambda a: a.mov_rm(RAX, RBP, -8),          "488b45f8"),
    ("mov rax, [rsp]",          lambda a: a.mov_rm(RAX, RSP, 0),           "488b0424"),
    ("mov rax, [r12]",          lambda a: a.mov_rm(RAX, R12, 0),           "498b0424"),
    ("mov rax, [rbx+0x100]",    lambda a: a.mov_rm(RAX, RBX, 0x100),       "488b8300010000"),
    ("mov [rbp-8], rax",        lambda a: a.mov_mr(RBP, -8, RAX),          "488945f8"),
    ("mov [rsp], rax",          lambda a: a.mov_mr(RSP, 0, RAX),           "48890424"),
    # 0x89 /r: ModRM = 01 111 101 = 0x7d for reg=r15, rm=rbp.  0x45 would be reg=rax.
    ("mov [rbp-8], r15",        lambda a: a.mov_mr(RBP, -8, R15),          "4c897df8"),
    # xor r32, r32: REX.W=0, 0x31 /r with reg=rm=dst.  0x40 is a (valid) bare REX.
    ("mov rax, 0 (xor)",        lambda a: a.mov_ri(RAX, 0),                "4031c0"),
    ("mov rax, 1 (imm32)",      lambda a: a.mov_ri(RAX, 1),                "48c7c001000000"),
    ("mov rax, -1 (imm32)",     lambda a: a.mov_ri(RAX, -1),               "48c7c0ffffffff"),
    # movabs: B8+rd.  For r9 (dst&7 == 1) the opcode is 0xB9, not 0xB8.
    ("mov r9, 0x123456789",     lambda a: a.mov_ri(R9, 0x123456789),       "49b98967452301000000"),
    ("mov qword [rbp-8], 7",    lambda a: a.mov_mi32(RBP, -8, 7),          "48c745f807000000"),
    ("mov rax, [rbx+rcx*8]",    lambda a: a.mov_rs(RAX, RBX, RCX, 8),      "488b04cb"),
    ("mov [rbx+rcx*8], rax",    lambda a: a.mov_sr(RBX, RCX, RAX, 8),      "488904cb"),
    ("movzx rax, bl",           lambda a: a.movzx8_rr(RAX, RBX),            "480fb6c3"),
    ("movzx rax, byte [rbx+rcx]", lambda a: a.movzx8_rs(RAX, RBX, RCX, 1),  "480fb6040b"),
    ("movzx rax, byte [rbp-1]", lambda a: a.movzx8_rm(RAX, RBP, -1),        "480fb645ff"),
    # 0x88 /r, ModRM = 00 010 000 = 0x10 (dl, [rax]).  The encoder emits a REX
    # prefix with W=0 (0x40) so that spl/bpl/sil/dil are addressable; REX.W=1
    # (0x48) would be ignored for a byte move but is not what the encoder does.
    ("mov byte [rax], dl",      lambda a: a.mov8_mr(RAX, 0, RDX),          "408810"),
    ("mov byte [rbx+rcx], dl",  lambda a: a.mov8_sr(RBX, RCX, RDX, 1),      "4888140b"),
    # ALU
    ("add rax, rbx",            lambda a: a.add_rr(RAX, RBX),              "4801d8"),
    ("sub rax, rbx",            lambda a: a.sub_rr(RAX, RBX),              "4829d8"),
    ("and rax, rbx",            lambda a: a.and_rr(RAX, RBX),              "4821d8"),
    ("or  rax, rbx",            lambda a: a.or_rr(RAX, RBX),               "4809d8"),
    ("xor rax, rbx",            lambda a: a.xor_rr(RAX, RBX),              "4831d8"),
    ("cmp rax, rbx",            lambda a: a.cmp_rr(RAX, RBX),              "4839d8"),
    ("test rax, rax",           lambda a: a.test_rr(RAX, RAX),             "4885c0"),
    ("add r14, r15",            lambda a: a.add_rr(R14, R15),              "4d01fe"),
    ("add rax, 1 (imm8)",       lambda a: a.add_ri(RAX, 1),                "4883c001"),
    ("add rax, 1000 (imm32)",   lambda a: a.add_ri(RAX, 1000),             "4881c0e8030000"),
    ("and rax, -8 (imm8)",      lambda a: a.and_ri(RAX, -8),               "4883e0f8"),
    ("cmp rax, -4095 (imm32)",  lambda a: a.cmp_ri(RAX, -4095),            "4881f801f0ffff"),
    ("imul rax, rbx",           lambda a: a.imul_rr(RAX, RBX),             "480fafc3"),
    ("idiv rbx",                lambda a: a.idiv_r(RBX),                   "48f7fb"),
    # F7 /6 = div, F7 /7 = idiv: ModRM = 11 110 010 = 0xf2 for r10.
    ("div r10",                 lambda a: a.div_r(R10),                    "49f7f2"),
    ("cqo",                     lambda a: a.cqo(),                         "4899"),
    ("neg rax",                 lambda a: a.neg_r(RAX),                    "48f7d8"),
    ("not rax",                 lambda a: a.not_r(RAX),                    "48f7d0"),
    ("shl rax, 3",              lambda a: a.shl_ri(RAX, 3),                "48c1e003"),
    ("shr rax, 1",              lambda a: a.shr_ri(RAX, 1),                "48c1e801"),
    ("sar rax, 63",             lambda a: a.sar_ri(RAX, 63),               "48c1f83f"),
    ("sar r15, 3",              lambda a: a.sar_ri(R15, 3),                "49c1ff03"),
    ("setl al",                 lambda a: a.setcc_r(L, RAX),               "0f9cc0"),
    ("sete r9b",                lambda a: a.setcc_r(E, R9),                "410f94c1"),
    ("cmovl rax, rbx",          lambda a: a.cmovcc_rr(L, RAX, RBX),        "480f4cc3"),
    ("cmovs rax, r11",          lambda a: a.cmovcc_rr(S, RAX, R11),        "490f48c3"),
    # stack / control
    ("push rax",                lambda a: a.push_r(RAX),                   "50"),
    ("push r13",                lambda a: a.push_r(R13),                   "4155"),
    ("pop rbp",                 lambda a: a.pop_r(RBP),                    "5d"),
    ("pop r15",                 lambda a: a.pop_r(R15),                    "415f"),
    ("push imm32",              lambda a: a.push_i32(0x11223344),          "6844332211"),
    ("ret",                     lambda a: a.ret(),                         "c3"),
    ("leave",                   lambda a: a.leave(),                       "c9"),
    ("syscall",                 lambda a: a.syscall(),                     "0f05"),
    ("nop",                     lambda a: a.nop(),                         "90"),
    ("ud2",                     lambda a: a.ud2(),                         "0f0b"),
    ("call rel32",              lambda a: a.call("L"),                     "e800000000"),
    ("jmp rel32",               lambda a: a.jmp("L"),                      "e900000000"),
    ("jo rel32",                lambda a: a.jcc(O, "L"),                   "0f8000000000"),
    ("jne rel32",               lambda a: a.jcc(NE, "L"),                  "0f8500000000"),
    ("jge rel32",               lambda a: a.jcc(GE, "L"),                  "0f8d00000000"),
]

for name, fn, want in VECTORS:
    a = Asm()
    a.label("L")
    fn(a)
    check(name, hx(a.buf[CODE_START:]), want)

# ------------------------------------------------------------ label fixups
# fixups are only patched by resolve() (elf() calls it); the raw buffer still
# holds the zero placeholders until then.
a = Asm()
a.jmp("fwd")
a.emit(b"\x90\x90\x90")
a.label("fwd")
a.resolve()
# rel32 is relative to the end of the field: target 0x80 - (0x79 + 4) = 3.
check("rel32 forward", hx(a.buf[CODE_START:]), "e903000000" + "909090")

a = Asm()
a.label("back")
a.emit(b"\x90")
a.jmp("back")
a.resolve()
# target 0x78 - (0x7a + 4) = -6 = 0xfffffffa.
check("rel32 backward", hx(a.buf[CODE_START:]), "90" + "e9faffffff")

a = Asm()
a.mov_ri_label(RAX, "tgt")
a.label("tgt")
a.resolve()
want = "b8" + struct.pack("<I", BASE + CODE_START + 5).hex()
check("abs32 label", hx(a.buf[CODE_START:]), want)

a = Asm()
a.fix64("tgt")
a.label("tgt")
a.resolve()
want = struct.pack("<Q", BASE + CODE_START + 8).hex()
check("abs64 label", hx(a.buf[CODE_START:]), want)

# --------------------------------------------------------------- ELF writer
# Field offsets below are the ELF64 layout from the ELF specification
# (Elf64_Ehdr and Elf64_Phdr), not the order of a local unpack tuple.
def u16(data, off):
    return struct.unpack_from("<H", data, off)[0]


def u32(data, off):
    return struct.unpack_from("<I", data, off)[0]


def u64(data, off):
    return struct.unpack_from("<Q", data, off)[0]


a = Asm()
a.label("_start")
a.emit(b"\x90" * 16)
elf = a.elf("_start")
check("elf ident", elf[:16], b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 8)
check("elf EI_CLASS", elf[4], 2)            # ELFCLASS64
check("elf EI_DATA", elf[5], 1)             # ELFDATA2LSB
check("elf EI_VERSION", elf[6], 1)          # EV_CURRENT
check("elf EI_OSABI", elf[7], 0)            # ELFOSABI_NONE
check("elf EI_ABIVERSION", elf[8], 0)
check("elf EI_PAD", elf[9:16], b"\x00" * 7)
check("elf type", u16(elf, 16), 2)                 # ET_EXEC
check("elf machine", u16(elf, 18), 62)             # EM_X86_64
check("elf version", u32(elf, 20), 1)
check("elf entry", u64(elf, 24), BASE + CODE_START)
check("elf phoff", u64(elf, 32), EHDR_SIZE)
check("elf shoff", u64(elf, 40), 0)
check("elf flags", u32(elf, 48), 0)
check("elf ehsize", u16(elf, 52), EHDR_SIZE)
check("elf phentsize", u16(elf, 54), PHDR_SIZE)
check("elf phnum", u16(elf, 56), 1)
check("elf shentsize", u16(elf, 58), 0)
check("elf shnum", u16(elf, 60), 0)
check("elf shstrndx", u16(elf, 62), 0)
ph = EHDR_SIZE
check("ph type", u32(elf, ph + 0), 1)              # PT_LOAD
check("ph flags", u32(elf, ph + 4), 7)             # PF_R | PF_W | PF_X
check("ph offset", u64(elf, ph + 8), 0)
check("ph vaddr", u64(elf, ph + 16), BASE)
check("ph paddr", u64(elf, ph + 24), BASE)
check("ph filesz", u64(elf, ph + 32), len(elf))
check("ph memsz", u64(elf, ph + 40), len(elf))
check("ph align", u64(elf, ph + 48), 0x1000)
check("ph vaddr/offset congruent mod align",
      u64(elf, ph + 16) % u64(elf, ph + 48),
      u64(elf, ph + 8) % u64(elf, ph + 48))
check("elf size", len(elf), CODE_START + 16)

# --------------------------------------------- a real program image is sane
elf = compile_source('print("hi")\n', target="linux")
check("prog magic", elf[:4], b"\x7fELF")
check("prog class", elf[4], 2)                  # ELFCLASS64
check("prog type", u16(elf, 16), 2)              # ET_EXEC
check("prog machine", u16(elf, 18), 62)          # EM_X86_64
entry = u64(elf, 24)
phoff = u64(elf, 32)
phnum = u16(elf, 56)
check("prog phnum", phnum, 1)
check("prog first ph is PT_LOAD", u32(elf, phoff), 1)
p_vaddr = u64(elf, phoff + 16)
p_filesz = u64(elf, phoff + 32)
p_memsz = u64(elf, phoff + 40)
check("prog entry in segment", p_vaddr <= entry < p_vaddr + p_memsz, True)
check("prog entry in file image", p_vaddr <= entry < p_vaddr + p_filesz, True)
check("prog filesz == size", p_filesz, len(elf))
check("prog memsz == filesz", p_memsz, p_filesz)
check("prog no PT_INTERP",
      any(u32(elf, phoff + i * PHDR_SIZE) == 3 for i in range(phnum)), False)
check("prog no dynamic section", b".dynamic" in elf, False)
check("prog no interpreter", b"/lib64/ld" in elf or b"/lib/ld" in elf, False)
check("prog no section headers",
      (u64(elf, 40), u16(elf, 58), u16(elf, 60)), (0, 0, 0))


# ------------------------------------------------------ round-trip tests
# A fixed byte vector proves one hand-derived encoding; a round trip covers the
# whole register / displacement / immediate space.  Every emitted instruction
# is decoded with capstone and its mnemonic, register names, memory
# base/index/scale/disp and immediate are compared with the request.  The
# encoding *choice* is deliberately not asserted (mov_ri may use
# xor r32,r32, C7 /0 or movabs; any is accepted if it computes the value).
#
# Notes on x86-64 limits that are not encoder bugs:
#   * rsp cannot be an index register: index field 4 means "no index", so the
#     idx loop below skips RSP (R12, which has the same low 3 bits, is legal
#     because REX.X=1 selects r12).
#   * movzx8_rm is documented as disp8-only and asserts on larger offsets, so
#     it is tested with in-range displacements and the rejection is checked.
#   * alu_ri / mov_mi32 encode a sign-extended imm32; only values in
#     [-2**31, 2**31-1] can be represented and are tested.

MASK64 = (1 << 64) - 1
REGS64 = ["rax", "rcx", "rdx", "rbx", "rsp", "rbp", "rsi", "rdi",
          "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15"]
REGS32 = ["eax", "ecx", "edx", "ebx", "esp", "ebp", "esi", "edi",
          "r8d", "r9d", "r10d", "r11d", "r12d", "r13d", "r14d", "r15d"]
REGS8 = ["al", "cl", "dl", "bl", "spl", "bpl", "sil", "dil",
         "r8b", "r9b", "r10b", "r11b", "r12b", "r13b", "r14b", "r15b"]
CC_NAMES = ["o", "no", "b", "ae", "e", "ne", "be", "a",
            "s", "ns", "p", "np", "l", "ge", "le", "g"]
DISP_BOUNDS = [0, 1, -1, 127, -127, 128, -128, 4096, -4096]
MOVZX8_RM_DISPS = [0, 1, -1, 127, -127, -128]
IMM64_BOUNDS = [0, 1, -1, 127, 128, -128, -129, 0x7fffffff, 0x80000000,
                -0x80000000, 0xffffffff80000000, 2 ** 63, -(2 ** 63),
                0xffffffffffffffff, 0x7fffffffffffffff, 0xffffffff]
IMM32_BOUNDS = [0, 1, -1, 127, -127, 128, -128, -129,
                0x7fffffff, -0x80000000]
ALU_RR = [(0x01, "add"), (0x09, "or"), (0x21, "and"), (0x29, "sub"),
          (0x31, "xor"), (0x39, "cmp"), (0x85, "test")]
ALU_RI = [(0, "add"), (1, "or"), (4, "and"), (5, "sub"), (6, "xor"),
          (7, "cmp")]
SHIFTS = [(4, "shl"), (5, "shr"), (7, "sar")]
SHIFT_COUNTS = [0, 1, 3, 63, 64, 127, 255]


def _import_capstone():
    path = os.environ.get("LARKFLY_CAPSTONE_PATH")
    if path:
        path = os.path.abspath(path)
        if os.path.isdir(path) and path not in sys.path:
            sys.path.insert(0, path)
    import capstone
    return capstone


_CAP_ERROR = None
try:
    _cap = _import_capstone()
    from capstone import Cs, CS_ARCH_X86, CS_MODE_64
    from capstone.x86_const import X86_OP_REG, X86_OP_IMM, X86_OP_MEM
    _MD = Cs(CS_ARCH_X86, CS_MODE_64)
    _MD.detail = True
except Exception as _exc:                        # pragma: no cover
    _cap = None
    _MD = None
    _CAP_ERROR = repr(_exc)

RT_TOTAL = 0
RT_OK = 0


def _regname(reg):
    return _MD.reg_name(reg) if reg else None


def _check_mnemonic(want):
    def f(ins):
        if ins.mnemonic != want:
            return f"mnemonic {ins.mnemonic!r}, want {want!r}"
        return None
    return f


def _check_operand_count(n):
    def f(ins):
        if len(ins.operands) != n:
            return f"{len(ins.operands)} operands, want {n}"
        return None
    return f


def _check_reg(idx, want):
    def f(ins):
        if len(ins.operands) <= idx:
            return f"only {len(ins.operands)} operands, want register {want}"
        op = ins.operands[idx]
        if op.type != X86_OP_REG:
            return f"operand {idx} is not a register"
        got = _MD.reg_name(op.reg)
        if got != want:
            return f"operand {idx} register {got}, want {want}"
        return None
    return f


def _check_imm(idx, want):
    def f(ins):
        if len(ins.operands) <= idx:
            return f"only {len(ins.operands)} operands, want immediate {want:#x}"
        op = ins.operands[idx]
        if op.type != X86_OP_IMM:
            return f"operand {idx} is not an immediate"
        got = op.imm & MASK64
        if got != (want & MASK64):
            return f"operand {idx} immediate {got:#x}, want {want & MASK64:#x}"
        return None
    return f


def _check_mem(idx, base, index, scale, disp, size=None):
    def f(ins):
        if len(ins.operands) <= idx:
            return f"only {len(ins.operands)} operands, want memory operand"
        op = ins.operands[idx]
        if op.type != X86_OP_MEM:
            return f"operand {idx} is not memory"
        m = op.mem
        got_base = _regname(m.base)
        got_index = _regname(m.index)
        if got_base != base:
            return f"operand {idx} base {got_base}, want {base}"
        if got_index != index:
            return f"operand {idx} index {got_index}, want {index}"
        if m.scale != scale:
            return f"operand {idx} scale {m.scale}, want {scale}"
        if m.disp != disp:
            return f"operand {idx} disp {m.disp}, want {disp}"
        if size is not None and op.size != size:
            return f"operand {idx} size {op.size}, want {size}"
        return None
    return f


def _all(*checks):
    def f(ins):
        for c in checks:
            err = c(ins)
            if err:
                return err
        return None
    return f


def _decode(code, addr):
    """Decode exactly one instruction that accounts for every given byte."""
    insns = list(_MD.disasm(bytes(code), addr))
    if len(insns) != 1:
        return None, f"{len(insns)} instructions decoded from {bytes(code).hex()}"
    ins = insns[0]
    if ins.size != len(code):
        return None, (f"decoded size {ins.size}, want {len(code)}, "
                      f"bytes {bytes(code).hex()}")
    return ins, None


def _one(fn):
    """A case builder that runs fn(asm) and returns the emitted bytes."""
    def build():
        a = Asm()
        fn(a)
        return bytes(a.buf[CODE_START:])
    return build


def rt(method, cases):
    global RT_TOTAL, RT_OK
    total = 0
    bad = []
    for desc, build, verify in cases:
        total += 1
        try:
            r = build()
        except Exception as exc:
            bad.append((desc, f"emitting raised {type(exc).__name__}: {exc}"))
            continue
        if isinstance(r, tuple):
            addr, code = r
        else:
            addr, code = BASE + CODE_START, r
        ins, err = _decode(code, addr)
        if ins is None:
            bad.append((desc, err))
            continue
        err = verify(ins)
        if err:
            bad.append((desc, f"{err} [bytes {bytes(code).hex()}"
                              f" -> {ins.mnemonic} {ins.op_str}]"))
    RT_TOTAL += total
    RT_OK += total - len(bad)
    if bad:
        shown = "; ".join(f"{d}: {e}" for d, e in bad[:4])
        more = f" (+{len(bad) - 4} more)" if len(bad) > 4 else ""
        FAILED.append(f"round-trip {method}: {len(bad)}/{total} combinations "
                      f"wrong: {shown}{more}")


# ---- per-method case generators -------------------------------------------

def _cases_mov_rr():
    for d in range(16):
        for s in range(16):
            yield (f"mov_rr({REGS64[d]}, {REGS64[s]})",
                   _one(lambda a, d=d, s=s: a.mov_rr(d, s)),
                   _all(_check_mnemonic("mov"), _check_operand_count(2),
                        _check_reg(0, REGS64[d]), _check_reg(1, REGS64[s])))


def _cases_mov_rm():
    for d in range(16):
        for b in range(16):
            for disp in DISP_BOUNDS:
                yield (f"mov_rm({REGS64[d]}, {REGS64[b]}{disp:+d})",
                       _one(lambda a, d=d, b=b, disp=disp:
                            a.mov_rm(d, b, disp)),
                       _all(_check_mnemonic("mov"), _check_operand_count(2),
                            _check_reg(0, REGS64[d]),
                            _check_mem(1, REGS64[b], None, 1, disp, 8)))


def _cases_mov_mr():
    for b in range(16):
        for disp in DISP_BOUNDS:
            for s in range(16):
                yield (f"mov_mr({REGS64[b]}{disp:+d}, {REGS64[s]})",
                       _one(lambda a, b=b, disp=disp, s=s:
                            a.mov_mr(b, disp, s)),
                       _all(_check_mnemonic("mov"), _check_operand_count(2),
                            _check_mem(0, REGS64[b], None, 1, disp, 8),
                            _check_reg(1, REGS64[s])))


def _check_mov_ri(dst, value):
    """Accept any of the three legal encodings that yields the value."""
    def f(ins):
        if ins.mnemonic == "xor":
            if (value & MASK64) != 0:
                return f"xor used for nonzero value {value:#x}"
            return _all(_check_operand_count(2),
                        _check_reg(0, REGS32[dst]),
                        _check_reg(1, REGS32[dst]))(ins)
        if ins.mnemonic in ("mov", "movabs"):
            return _all(_check_operand_count(2),
                        _check_reg(0, REGS64[dst]),
                        _check_imm(1, value))(ins)
        return (f"mnemonic {ins.mnemonic!r}; want mov/movabs, or xor "
                f"r32,r32 for the value 0")
    return f


def _cases_mov_ri():
    for d in range(16):
        for v in IMM64_BOUNDS:
            yield (f"mov_ri({REGS64[d]}, {v:#x})",
                   _one(lambda a, d=d, v=v: a.mov_ri(d, v)),
                   _check_mov_ri(d, v))


def _cases_mov_mi32():
    for b in range(16):
        for disp in DISP_BOUNDS:
            for v in IMM32_BOUNDS:
                yield (f"mov_mi32({REGS64[b]}{disp:+d}, {v})",
                       _one(lambda a, b=b, disp=disp, v=v:
                            a.mov_mi32(b, disp, v)),
                       _all(_check_mnemonic("mov"), _check_operand_count(2),
                            _check_mem(0, REGS64[b], None, 1, disp, 8),
                            _check_imm(1, v)))


def _cases_mov_rs():
    for d in range(16):
        for b in range(16):
            for idx in range(16):
                if idx == RSP:
                    continue                 # index field 4 == no index
                for scale in (1, 2, 4, 8):
                    yield (f"mov_rs({REGS64[d]}, [{REGS64[b]}+"
                           f"{REGS64[idx]}*{scale}])",
                           _one(lambda a, d=d, b=b, idx=idx, scale=scale:
                                a.mov_rs(d, b, idx, scale)),
                           _all(_check_mnemonic("mov"),
                                _check_operand_count(2),
                                _check_reg(0, REGS64[d]),
                                _check_mem(1, REGS64[b], REGS64[idx],
                                           scale, 0, 8)))


def _cases_mov_sr():
    for b in range(16):
        for idx in range(16):
            if idx == RSP:
                continue
            for scale in (1, 2, 4, 8):
                for s in range(16):
                    yield (f"mov_sr([{REGS64[b]}+{REGS64[idx]}*{scale}], "
                           f"{REGS64[s]})",
                           _one(lambda a, b=b, idx=idx, scale=scale, s=s:
                                a.mov_sr(b, idx, s, scale)),
                           _all(_check_mnemonic("mov"),
                                _check_operand_count(2),
                                _check_mem(0, REGS64[b], REGS64[idx],
                                           scale, 0, 8),
                                _check_reg(1, REGS64[s])))


def _cases_movzx8_rr():
    for d in range(16):
        for s in range(16):
            yield (f"movzx8_rr({REGS64[d]}, {REGS8[s]})",
                   _one(lambda a, d=d, s=s: a.movzx8_rr(d, s)),
                   _all(_check_mnemonic("movzx"), _check_operand_count(2),
                        _check_reg(0, REGS64[d]), _check_reg(1, REGS8[s])))


def _cases_movzx8_rs():
    for d in range(16):
        for b in range(16):
            for idx in range(16):
                if idx == RSP:
                    continue
                for scale in (1, 2, 4, 8):
                    yield (f"movzx8_rs({REGS64[d]}, [{REGS64[b]}+"
                           f"{REGS64[idx]}*{scale}])",
                           _one(lambda a, d=d, b=b, idx=idx, scale=scale:
                                a.movzx8_rs(d, b, idx, scale)),
                           _all(_check_mnemonic("movzx"),
                                _check_operand_count(2),
                                _check_reg(0, REGS64[d]),
                                _check_mem(1, REGS64[b], REGS64[idx],
                                           scale, 0, 1)))


def _cases_movzx8_rm():
    for d in range(16):
        for b in range(16):
            for disp in MOVZX8_RM_DISPS:
                yield (f"movzx8_rm({REGS64[d]}, {REGS64[b]}{disp:+d})",
                       _one(lambda a, d=d, b=b, disp=disp:
                            a.movzx8_rm(d, b, disp)),
                       _all(_check_mnemonic("movzx"), _check_operand_count(2),
                            _check_reg(0, REGS64[d]),
                            _check_mem(1, REGS64[b], None, 1, disp, 1)))


def _cases_mov8_sr():
    for b in range(16):
        for idx in range(16):
            if idx == RSP:
                continue
            for scale in (1, 2, 4, 8):
                for s in range(16):
                    yield (f"mov8_sr([{REGS64[b]}+{REGS64[idx]}*{scale}], "
                           f"{REGS8[s]})",
                           _one(lambda a, b=b, idx=idx, scale=scale, s=s:
                                a.mov8_sr(b, idx, s, scale)),
                           _all(_check_mnemonic("mov"),
                                _check_operand_count(2),
                                _check_mem(0, REGS64[b], REGS64[idx],
                                           scale, 0, 1),
                                _check_reg(1, REGS8[s])))


def _cases_mov8_mr():
    for b in range(16):
        for disp in DISP_BOUNDS:
            for s in range(16):
                yield (f"mov8_mr({REGS64[b]}{disp:+d}, {REGS8[s]})",
                       _one(lambda a, b=b, disp=disp, s=s:
                            a.mov8_mr(b, disp, s)),
                       _all(_check_mnemonic("mov"), _check_operand_count(2),
                            _check_mem(0, REGS64[b], None, 1, disp, 1),
                            _check_reg(1, REGS8[s])))


def _cases_alu_rr():
    for op, name in ALU_RR:
        for d in range(16):
            for s in range(16):
                yield (f"alu_rr({name}, {REGS64[d]}, {REGS64[s]})",
                       _one(lambda a, op=op, d=d, s=s:
                            a.alu_rr(op, d, s)),
                       _all(_check_mnemonic(name), _check_operand_count(2),
                            _check_reg(0, REGS64[d]),
                            _check_reg(1, REGS64[s])))


def _cases_alu_ri():
    for ext, name in ALU_RI:
        for d in range(16):
            for v in IMM32_BOUNDS:
                yield (f"alu_ri({name}, {REGS64[d]}, {v})",
                       _one(lambda a, ext=ext, d=d, v=v:
                            a.alu_ri(ext, d, v)),
                       _all(_check_mnemonic(name), _check_operand_count(2),
                            _check_reg(0, REGS64[d]), _check_imm(1, v)))


def _cases_imul():
    for d in range(16):
        for s in range(16):
            yield (f"imul_rr({REGS64[d]}, {REGS64[s]})",
                   _one(lambda a, d=d, s=s: a.imul_rr(d, s)),
                   _all(_check_mnemonic("imul"), _check_operand_count(2),
                        _check_reg(0, REGS64[d]), _check_reg(1, REGS64[s])))


def _cases_divlike():
    for r in range(16):
        yield (f"idiv_r({REGS64[r]})",
               _one(lambda a, r=r: a.idiv_r(r)),
               _all(_check_mnemonic("idiv"), _check_operand_count(1),
                    _check_reg(0, REGS64[r])))
        yield (f"div_r({REGS64[r]})",
               _one(lambda a, r=r: a.div_r(r)),
               _all(_check_mnemonic("div"), _check_operand_count(1),
                    _check_reg(0, REGS64[r])))


def _cases_unary():
    yield ("cqo", _one(lambda a: a.cqo()),
           _all(_check_mnemonic("cqo"), _check_operand_count(0)))
    for r in range(16):
        yield (f"neg_r({REGS64[r]})",
               _one(lambda a, r=r: a.neg_r(r)),
               _all(_check_mnemonic("neg"), _check_operand_count(1),
                    _check_reg(0, REGS64[r])))
        yield (f"not_r({REGS64[r]})",
               _one(lambda a, r=r: a.not_r(r)),
               _all(_check_mnemonic("not"), _check_operand_count(1),
                    _check_reg(0, REGS64[r])))


def _cases_shift():
    for ext, name in SHIFTS:
        for r in range(16):
            for n in SHIFT_COUNTS:
                yield (f"{name}({REGS64[r]}, {n})",
                       _one(lambda a, ext=ext, r=r, n=n:
                            a.shift_ri(ext, r, n)),
                       _all(_check_mnemonic(name), _check_operand_count(2),
                            _check_reg(0, REGS64[r]), _check_imm(1, n)))


def _cases_setcc():
    for cc in range(16):
        for r in range(16):
            yield (f"setcc_r({CC_NAMES[cc]}, {REGS8[r]})",
                   _one(lambda a, cc=cc, r=r: a.setcc_r(cc, r)),
                   _all(_check_mnemonic("set" + CC_NAMES[cc]),
                        _check_operand_count(1),
                        _check_reg(0, REGS8[r])))


def _cases_cmovcc():
    for cc in range(16):
        for d in range(16):
            for s in range(16):
                yield (f"cmovcc_rr({CC_NAMES[cc]}, {REGS64[d]}, {REGS64[s]})",
                       _one(lambda a, cc=cc, d=d, s=s:
                            a.cmovcc_rr(cc, d, s)),
                       _all(_check_mnemonic("cmov" + CC_NAMES[cc]),
                            _check_operand_count(2),
                            _check_reg(0, REGS64[d]),
                            _check_reg(1, REGS64[s])))


def _cases_stack():
    for r in range(16):
        yield (f"push_r({REGS64[r]})",
               _one(lambda a, r=r: a.push_r(r)),
               _all(_check_mnemonic("push"), _check_operand_count(1),
                    _check_reg(0, REGS64[r])))
        yield (f"pop_r({REGS64[r]})",
               _one(lambda a, r=r: a.pop_r(r)),
               _all(_check_mnemonic("pop"), _check_operand_count(1),
                    _check_reg(0, REGS64[r])))
    for v in [0, 1, -1, 127, 128, -128, -129, 0x7fffffff, -0x80000000,
              0x12345678]:
        yield (f"push_i32({v})",
               _one(lambda a, v=v: a.push_i32(v)),
               _all(_check_mnemonic("push"), _check_operand_count(1),
                    _check_imm(0, v)))


def _control_builder(kind, cc=None, backward=False):
    n = 6 if kind == "jcc" else 5

    def build():
        a = Asm()
        if backward:
            a.label("t")
            a.nop()
            if kind == "jmp":
                a.jmp("t")
            elif kind == "call":
                a.call("t")
            else:
                a.jcc(cc, "t")
        else:
            if kind == "jmp":
                a.jmp("t")
            elif kind == "call":
                a.call("t")
            else:
                a.jcc(cc, "t")
            a.nop()
            a.label("t")
        a.resolve()
        start = CODE_START + (1 if backward else 0)
        return (BASE + start, bytes(a.buf[start:start + n]))
    return build


def _cases_control():
    for backward in (False, True):
        for kind in ("jmp", "call"):
            target = (BASE + CODE_START) if backward else (
                BASE + CODE_START + 6)
            mn = kind
            yield (f"{kind} rel32 {'backward' if backward else 'forward'}",
                   _control_builder(kind, backward=backward),
                   _all(_check_mnemonic(mn), _check_operand_count(1),
                        _check_imm(0, target)))
        for cc in range(16):
            target = (BASE + CODE_START) if backward else (
                BASE + CODE_START + 7)
            mn = "j" + CC_NAMES[cc]
            yield (f"jcc({CC_NAMES[cc]}) rel32 "
                   f"{'backward' if backward else 'forward'}",
                   _control_builder("jcc", cc, backward=backward),
                   _all(_check_mnemonic(mn), _check_operand_count(1),
                        _check_imm(0, target)))


def _cases_misc():
    for name in ("ret", "leave", "syscall", "nop", "ud2"):
        yield (name, _one(lambda a, name=name: getattr(a, name)()),
               _all(_check_mnemonic(name), _check_operand_count(0)))


def _cases_mov_ri_label():
    def build(d):
        a = Asm()
        a.mov_ri_label(d, "t")
        a.label("t")
        a.resolve()
        return bytes(a.buf[CODE_START:])

    for d in range(16):
        # r8-r15 need a REX.B prefix, so the label sits after 6 bytes, not 5.
        target = BASE + CODE_START + (6 if d >= 8 else 5)
        yield (f"mov_ri_label({REGS64[d]}, t)",
               (lambda d=d: build(d)),
               _all(_check_mnemonic("mov"), _check_operand_count(2),
                    _check_reg(0, REGS32[d]), _check_imm(1, target)))


def _run_roundtrips():
    rt("mov_rr", _cases_mov_rr())
    rt("mov_rm", _cases_mov_rm())
    rt("mov_mr", _cases_mov_mr())
    rt("mov_ri", _cases_mov_ri())
    rt("mov_mi32", _cases_mov_mi32())
    rt("mov_rs", _cases_mov_rs())
    rt("mov_sr", _cases_mov_sr())
    rt("movzx8_rr", _cases_movzx8_rr())
    rt("movzx8_rs", _cases_movzx8_rs())
    rt("movzx8_rm", _cases_movzx8_rm())
    rt("mov8_sr", _cases_mov8_sr())
    rt("mov8_mr", _cases_mov8_mr())
    rt("alu_rr", _cases_alu_rr())
    rt("alu_ri", _cases_alu_ri())
    rt("imul_rr", _cases_imul())
    rt("div/idiv", _cases_divlike())
    rt("cqo/neg/not", _cases_unary())
    rt("shifts", _cases_shift())
    rt("setcc_r", _cases_setcc())
    rt("cmovcc_rr", _cases_cmovcc())
    rt("push/pop/push_i32", _cases_stack())
    rt("jmp/jcc/call", _cases_control())
    rt("ret/leave/syscall/nop/ud2", _cases_misc())
    rt("mov_ri_label", _cases_mov_ri_label())


# aliases must be exactly the generic operations they delegate to
for name, op in [("add", 0x01), ("or", 0x09), ("and", 0x21), ("sub", 0x29),
                 ("xor", 0x31), ("cmp", 0x39)]:
    check(f"alias {name}_rr",
          hx(enc(lambda a, name=name: getattr(a, name + "_rr")(RAX, RBX))),
          hx(enc(lambda a, op=op: a.alu_rr(op, RAX, RBX))))
check("alias test_rr",
      hx(enc(lambda a: a.test_rr(RAX, RBX))),
      hx(enc(lambda a: a.alu_rr(0x85, RAX, RBX))))
for name, ext in [("add", 0), ("or", 1), ("and", 4), ("sub", 5), ("xor", 6),
                  ("cmp", 7)]:
    for imm in (1, 1000):
        check(f"alias {name}_ri {imm}",
              hx(enc(lambda a, name=name, imm=imm:
                     getattr(a, name + "_ri")(RAX, imm))),
              hx(enc(lambda a, ext=ext, imm=imm: a.alu_ri(ext, RAX, imm))))

# movzx8_rm is documented disp8-only: out-of-range displacements must be rejected
def _raises(fn, exc_type):
    try:
        fn()
    except exc_type:
        return True
    except Exception:
        return False
    return False


for bad_disp in (128, -129, 4096):
    check(f"movzx8_rm rejects disp {bad_disp}",
          _raises(lambda bad_disp=bad_disp:
                  enc(lambda a: a.movzx8_rm(RAX, RBX, bad_disp)), AssertionError),
          True)

# ------------------------------------------------------------------- report
if _cap is not None:
    _run_roundtrips()

for line in FAILED:
    print("FAIL " + line)
print(f"\n{PASSED} fixed-vector/ELF checks passed, {len(FAILED)} failure "
      f"group(s)")
if _cap is None:
    print("round-trip: skipped (capstone not installed — "
          "pip install -r requirements-dev.txt)")
    if _CAP_ERROR:
        print(f"  (capstone import error: {_CAP_ERROR})")
else:
    print(f"round-trip: {RT_OK}/{RT_TOTAL} combinations passed")
sys.exit(1 if (FAILED or (_cap is not None and RT_OK != RT_TOTAL)) else 0)
