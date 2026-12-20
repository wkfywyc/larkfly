"""
Larkfly runtime, emitted as raw x86-64 machine code.

Value representation -- a 64-bit tagged word (like a Smi/VALUE system):

    low 3 bits = 000 : integer, payload = n << 3  (61-bit signed)
                 001 : pointer to heap object, addr = v & ~7
                 010 : boolean          FALSE=0x02  TRUE=0x0A
                 011 : fixed-point decimal, payload = value * FIX_SCALE (opt-in tag)
                 100 : None            NONE =0x04

Heap object header (32 bytes, 8-byte aligned), data follows immediately:

    +0  type       (1 = string, 2 = list, 3 = dict)
    +8  len        (string: bytes, list: elements, dict: live keys)
    +16 cap        (usable bytes in data area)
    +24 data ptr   (obj_addr + 32)
    +32 data       (string bytes, len*8 tagged words for a list, or the dict
                    data area: an array of 16-byte key/value hash slots)

Allocation is a bump pointer over a 64 MiB anonymous mmap made at _start;
no libc; raw Linux syscalls only (about 30, e.g. mmap, read/write,
open/close, lseek, pipe/fork/execve/wait4, socket/connect/accept/sendto/
recvfrom, getdents64, clock_gettime).

Internal convention: arguments in rdi,rsi,rdx,rcx,r8,r9; result in rax.
All registers other than r13-r15 are caller-clobbered, so compiler-generated
code keeps live intermediate values on the machine stack.  Hot locals may
instead be kept in r13-r15: when residency is enabled, codegen saves and
restores those three registers around every runtime-routine call, and user
functions save their own residents in the prologue.  A program that contains
try/except disables residency entirely (all locals stay in stack slots),
because the longjmp-style handler restores only rsp/rbp.  Runtime routines
protect their own loop state explicitly.
"""

import struct

from .asm import *

# tags / constants
FIX_TAG = 3          # opt-in tag: fixed-point decimal (value * 1000)
FIX_SCALE = 1000
TRUE = 0x0A
FALSE = 0x02
NONE = 0x04
TYPE_STR = 1
TYPE_LIST = 2
TYPE_DICT = 3
OBJ_HDR = 32
HEAP_SIZE = 64 * 1024 * 1024
IOBUF_SIZE = 8192
POOL_SIZES = (64, 128, 256, 512, 1024, 2048, 4096, 8224)
POOL_N = len(POOL_SIZES)

# arithmetic opcodes
OP_ADD, OP_SUB, OP_MUL, OP_DIV, OP_MOD, OP_POW = range(6)
# comparison opcodes
C_LT, C_LE, C_GT, C_GE = range(4)

STD_STRINGS = {
    "d:space": b" ",
    "d:comma": b", ",
    "d:lbrack": b"[",
    "d:rbrack": b"]",
    "d:newline": b"\n",
    "d:true_s": b"True",
    "d:false_s": b"False",
    "d:none_s": b"None",
    "d:err_type": b"Larkfly runtime error: type mismatch\n",
    "d:err_index": b"Larkfly runtime error: index out of range\n",
    "d:err_div0": b"Larkfly runtime error: division by zero\n",
    "d:err_overflow": b"Larkfly runtime error: integer overflow\n",
    "d:err_oom": b"Larkfly runtime error: out of heap memory\n",
    "d:err_mmap": b"Larkfly runtime error: mmap failed\n",
    "d:err_arg": b"Larkfly runtime error: wrong number of arguments\n",
    "d:err_name": b"Larkfly runtime error: unknown function\n",
    "d:err_badtag": b"Larkfly runtime error: corrupt value\n",
    "d:msg_assert": b"Larkfly runtime error: assertion failed\n",
    "d:c_sh": b"sh\x00",
    "d:c_dashc": b"-c\x00",
    "d:c_binsh": b"/bin/sh\x00",
    "d:quote": b"\"",
    "d:colon": b": ",
    "d:lbrace": b"{",
    "d:rbrace": b"}",
    "d:key_out": b"out",
    "d:key_code": b"code",
    "d:c_resolv": b"/etc/resolv.conf\x00",
    "d:c_hosts": b"/etc/hosts\x00",
    "d:c_devnull": b"/dev/null\x00",
}


def _push(a, *regs):
    for r in regs:
        a.push_r(r)


def _pop(a, *regs):
    for r in reversed(regs):
        a.pop_r(r)


# Registers whose contents must survive a call into another rt: routine or a
# syscall (syscall itself clobbers rcx and r11).
GLUE_STATE = (R12, R13, R14, R15, RBX, R8, R9, R10)


def _die_stub(a, lbl, msg_label):
    a.label(lbl)
    a.mov_ri_label(RSI, msg_label)
    a.mov_ri(RDX, len(STD_STRINGS[msg_label]))
    a.call("rt:die")
    a.ret()


def _check_int_range(a, reg, scratch):
    """Die with 'integer overflow' unless the value in `reg` fits the 61-bit
    signed payload of a tagged integer.  A round-trip through the tag
    (shl 3 / sar 3) loses information exactly when it does not fit."""
    a.mov_rr(scratch, reg)
    a.shl_ri(scratch, 3)
    a.sar_ri(scratch, 3)
    a.cmp_rr(scratch, reg)
    a.jcc(NE, "rt:err_ovf")


def emit_runtime(a, features=frozenset(), target="linux"):
    FIX = "fixed" in features
    # Windows has no Linux syscall instruction / initial Linux stack layout; the
    # OS boundary routines below switch to Win32 API implementations emitted by
    # winrt.py, while every language-level routine stays byte-for-byte shared.
    WIN = target == "windows"
    if WIN:
        try:
            from . import winrt
        except ImportError:            # pragma: no cover - imported as a script
            import winrt
    # ------------------------------------------------------------ syscalls
    a.label("rt:write")                 # rsi=buf, rdx=len
    a.mov_ri(RAX, 1)                   # SYS_write
    a.mov_ri(RDI, 1)                   # stdout
    a.syscall()
    a.ret()

    a.label("rt:die")                   # rsi=msg, rdx=len
    load_global(a, RAX, "d:err_pc")
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:die.print")
    # A try/except handler is installed: unwind to its frame (setjmp/longjmp
    # style, no libc) and hand it the diagnostic text.
    store_global(a, "d:err_msg", RSI)
    store_global(a, "d:err_msglen", RDX)
    load_global(a, RSP, "d:err_rsp")
    load_global(a, RBP, "d:err_rbp")
    load_global(a, RAX, "d:err_pc")
    a.emit(0xFF, 0xE0)                 # jmp rax
    a.label("rt:die.print")
    a.mov_ri(RAX, 1)
    a.mov_ri(RDI, 2)                   # stderr
    a.syscall()
    a.mov_ri(RAX, 60)                  # SYS_exit
    a.mov_ri(RDI, 1)
    a.syscall()

    a.label("rt:space")
    a.mov_ri_label(RSI, "d:space")
    a.mov_ri(RDX, 1)
    a.call("rt:write")
    a.ret()

    a.label("rt:newline")
    a.mov_ri_label(RSI, "d:newline")
    a.mov_ri(RDX, 1)
    a.call("rt:write")
    a.ret()

    _die_stub(a, "rt:err_type", "d:err_type")
    _die_stub(a, "rt:err_index", "d:err_index")
    _die_stub(a, "rt:err_div0", "d:err_div0")
    _die_stub(a, "rt:err_ovf", "d:err_overflow")
    _die_stub(a, "rt:err_oom", "d:err_oom")
    _die_stub(a, "rt:err_mmap", "d:err_mmap")
    _die_stub(a, "rt:err_arg", "d:err_arg")
    _die_stub(a, "rt:err_name", "d:err_name")
    _die_stub(a, "rt:err_badtag", "d:err_badtag")

    # ------------------------------------------------------------ allocator
    a.label("rt:alloc")                 # rdi = size (already aligned) -> rax raw
    load_global(a, RAX, "d:heap_cur")
    a.mov_rr(RDX, RAX)
    a.add_rr(RDX, RDI)
    a.jcc(B, "rt:err_oom")             # heap_cur + size wrapped around 64 bits
    load_global(a, R10, "d:heap_end")
    a.cmp_rr(RDX, R10)
    a.jcc(A, "rt:err_oom")
    store_global(a, "d:heap_cur", RDX)
    a.ret()

    # ---- type-internal object pools -------------------------------------
    # Built-in types hand back intermediate blocks to a size-classed pool;
    # rt:obj_alloc reuses them before touching the bump pointer.  Only blocks
    # with NO outstanding user-visible reference may be freed.
    a.label("rt:obj_pool")              # rdi = size -> rax = pool slot addr or 0
    a.mov_rr(R8, RDI)
    a.mov_ri_label(R9, "d:psizes")
    a.mov_ri_label(R10, "d:pools")
    a.xor_rr(R11, R11)
    a.label("rt:op.loop")
    a.cmp_ri(R11, POOL_N); a.jcc(GE, "rt:op.none")
    a.mov_rs(RAX, R9, R11, 8)
    a.mov_rr(RDX, RAX)                 # class size (returned in rdx)
    a.cmp_rr(RAX, R8); a.jcc(AE, "rt:op.hit")
    a.add_ri(R11, 1); a.jmp("rt:op.loop")
    a.label("rt:op.hit")
    a.mov_rr(RAX, R10); a.shl_ri(R11, 3); a.add_rr(RAX, R11)
    a.ret()
    a.label("rt:op.none")
    a.xor_rr(RAX, RAX); a.xor_rr(RDX, RDX); a.ret()

    a.label("rt:obj_alloc")             # rdi = size (aligned, incl. header) -> raw
    # obj_pool touches r8-r11/rdx; constructors keep live state in those
    # registers, so protect them here (rax is the result).
    REGS = (RDI, R8, R9, R10, R11, RCX, RBX, RDX)
    _push(a, *REGS)
    a.call("rt:obj_pool")              # rax = pool slot, rdx = class size
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:obj_alloc.bump")
    a.mov_rr(R10, RAX)                 # pool slot address
    a.mov_rm(RAX, R10, 0)              # head
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:obj_alloc.bump")
    a.mov_rr(R11, RAX)                 # block
    a.mov_rm(RCX, R11, 0)              # next
    a.mov_mr(R10, 0, RCX)              # pool head = next
    a.mov_rr(RAX, R11)                 # reuse this block
    _pop(a, *REGS)
    a.ret()
    a.label("rt:obj_alloc.bump")
    a.cmp_ri(RDX, 0); a.jcc(E, "rt:obj_alloc.raw")
    a.mov_rr(RDI, RDX)                 # grow in whole size classes
    a.label("rt:obj_alloc.raw")
    a.call("rt:alloc")
    _pop(a, *REGS)
    a.ret()

    a.label("rt:obj_free")              # rdi = raw addr, rsi = size
    _push(a, RDI, RSI, R8, R9, R10, R11, RCX, RBX, RDX)
    a.mov_rr(RBX, RDI)                 # save raw addr (rbx is restored later)
    a.mov_rr(RDI, RSI)                 # size
    a.call("rt:obj_pool")
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:of.done")
    a.mov_rr(R10, RAX)                 # pool slot
    a.mov_rm(R11, R10, 0)              # old head
    a.mov_mr(RBX, 0, R11)              # block->next = old head
    a.mov_mr(R10, 0, RBX)              # pool head = block
    a.label("rt:of.done")
    _pop(a, RDI, RSI, R8, R9, R10, R11, RCX, RBX, RDX)
    a.ret()

    # ---- internal accumulator reclamation --------------------------------
    # Only built-in routines may call these: the value stored in a private
    # accumulator cell (d:scratch / d:resp) has NO user-visible reference.
    # Static string objects live in the ELF image, not on the mmap heap, so
    # they are excluded by the address-range check.
    a.label("rt:free_acc")              # rdi = tagged value -> (clobbers rax)
    _push(a, *GLUE_STATE, RDI, RSI, RCX, R11)
    a.mov_rr(R12, RDI)
    a.mov_rr(RAX, R12); a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 1); a.jcc(NE, "rt:fa.done")
    a.mov_rr(R13, R12); a.and_ri(R13, -8)  # object addr
    load_global(a, RAX, "d:heap_base")
    a.cmp_rr(R13, RAX); a.jcc(B, "rt:fa.done")
    load_global(a, RAX, "d:heap_cur")
    a.cmp_rr(R13, RAX); a.jcc(AE, "rt:fa.done")
    a.mov_rm(R14, R13, 16)             # cap
    a.mov_rr(R15, R14); a.add_ri(R15, 7); a.and_ri(R15, -8)
    a.add_ri(R15, OBJ_HDR)             # requested size; obj_pool picks its class
    a.mov_rr(RDI, R13); a.mov_rr(RSI, R15)
    a.call("rt:obj_free")
    a.label("rt:fa.done")
    _pop(a, *GLUE_STATE, RDI, RSI, RCX, R11)
    a.ret()

    a.label("rt:release_cell")          # rdi = accumulator cell address
    _push(a, *GLUE_STATE, RDI, RSI, RCX, R11)
    a.mov_rr(R12, RDI)
    a.mov_rm(RDI, R12, 0)
    a.call("rt:free_acc")
    _pop(a, *GLUE_STATE, RDI, RSI, RCX, R11)
    a.ret()

    # rdi = accumulator cell address, rsi = tagged string operand
    # Replaces the old accumulator value with (old + operand), then hands the
    # dead old block back to its size-class pool.
    a.label("rt:acc_cat")
    _push(a, *GLUE_STATE, RDI, RSI, RCX, R11)
    a.mov_rr(R12, RDI)                 # cell
    a.mov_rr(R13, RSI)                 # operand
    a.mov_rm(R14, R12, 0)             # old tagged accumulator
    a.mov_rr(RDI, R14)
    a.mov_rr(RSI, R13)
    _push(a, R12, R13, R14)            # rt:str_cat clobbers r8-r15
    a.call("rt:cat_tagged")
    _pop(a, R12, R13, R14)
    a.mov_rr(R15, RAX)                 # new accumulator
    a.mov_mr(R12, 0, R15)
    a.mov_rr(RDI, R14)
    a.call("rt:free_acc")
    a.mov_rr(RAX, R15)
    _pop(a, *GLUE_STATE, RDI, RSI, RCX, R11)
    a.ret()

    # Variant for read loops: the operand is a fresh internal string with no
    # user-visible reference, so it can be reclaimed together with the old
    # accumulator.  Static literals are excluded by free_acc's range check.
    a.label("rt:acc_cat_own")
    _push(a, *GLUE_STATE, RDI, RSI, RCX, R11)
    a.mov_rr(R12, RDI)                 # cell
    a.mov_rr(R13, RSI)                 # operand (owned)
    a.mov_rm(R14, R12, 0)             # old accumulator
    a.mov_rr(RDI, R14)
    a.mov_rr(RSI, R13)
    _push(a, R12, R13, R14)
    a.call("rt:cat_tagged")
    _pop(a, R12, R13, R14)
    a.mov_rr(R15, RAX)
    a.mov_mr(R12, 0, R15)
    a.mov_rr(RDI, R14)
    a.call("rt:free_acc")
    a.mov_rr(RDI, R13)
    a.call("rt:free_acc")
    a.mov_rr(RAX, R15)
    _pop(a, *GLUE_STATE, RDI, RSI, RCX, R11)
    a.ret()

    # List accumulator: list_push may append in place (returning the SAME
    # object), so only release the old value when the identity changed.
    a.label("rt:acc_push")
    _push(a, *GLUE_STATE, RDI, RSI, RCX, R11)
    a.mov_rr(R12, RDI)                 # cell
    a.mov_rr(R13, RSI)                 # element
    a.mov_rm(R14, R12, 0)             # old list
    a.mov_rr(RDI, R14)
    a.mov_rr(RSI, R13)
    _push(a, R12, R13, R14)
    a.call("rt:list_push")
    _pop(a, R12, R13, R14)
    a.mov_rr(R15, RAX)                 # new list
    a.mov_mr(R12, 0, R15)
    a.cmp_rr(R15, R14); a.jcc(E, "rt:ap.done")
    a.mov_rr(RDI, R14)
    a.call("rt:free_acc")
    a.label("rt:ap.done")
    a.mov_rr(RAX, R15)
    _pop(a, *GLUE_STATE, RDI, RSI, RCX, R11)
    a.ret()

    # Clear a PRIVATE internal cell: the old value can never be in a user
    # variable because the cell itself is never returned from a built-in.
    a.label("rt:clear_cell")            # rdi = cell address
    _push(a, *GLUE_STATE, RDI, RSI, RCX, R11)
    a.mov_rr(R12, RDI)
    a.mov_rm(RDI, R12, 0)
    a.call("rt:free_acc")
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1)
    a.mov_mr(R12, 0, RAX)
    _pop(a, *GLUE_STATE, RDI, RSI, RCX, R11)
    a.ret()

    a.label("rt:heap_used")             # -> tagged bytes consumed by bump
    load_global(a, RAX, "d:heap_cur")
    load_global(a, R10, "d:heap_base")
    a.sub_rr(RAX, R10)
    a.shl_ri(RAX, 3)
    a.ret()

    a.label("rt:new_obj")               # rdi=type, rsi=nbytes -> rax = tagged obj (len=0)
    a.mov_rr(R8, RDI)                  # type
    a.mov_rr(R9, RSI)                  # capacity bytes
    a.mov_rr(RDI, R9)
    a.add_ri(RDI, 7)
    a.jcc(B, "rt:err_oom")             # size + 7 wrapped around 64 bits
    a.and_ri(RDI, -8)
    a.add_ri(RDI, OBJ_HDR)
    a.jcc(B, "rt:err_oom")             # + header wrapped around 64 bits
    a.call("rt:obj_alloc")
    a.mov_mr(RAX, 0, R8)
    a.mov_mi32(RAX, 8, 0)
    a.mov_mr(RAX, 16, R9)
    a.mov_rr(R10, RAX)
    a.add_ri(R10, OBJ_HDR)
    a.mov_mr(RAX, 24, R10)
    a.or_ri(RAX, 1)
    a.ret()

    a.label("rt:make_list")             # rdi = capacity in elements -> tagged list, len=0
    # capacity * 8 must not wrap: a wrapped size would allocate a tiny buffer
    # that the fill loops then overrun.
    a.test_rr(RDI, RDI)
    a.jcc(S, "rt:err_oom")             # negative capacity
    a.mov_rr(RAX, RDI)
    a.shl_ri(RAX, 3)
    a.sar_ri(RAX, 3)
    a.cmp_rr(RAX, RDI)
    a.jcc(NE, "rt:err_oom")
    a.shl_ri(RDI, 3)
    a.mov_rr(RSI, RDI)
    a.mov_ri(RDI, TYPE_LIST)
    a.call("rt:new_obj")
    a.ret()

    # -------------------------------------------------- integer <-> decimal
    a.label("rt:num_to_buf")            # rdi = native int -> rax = buf ptr, rdx = len
    a.mov_rr(RAX, RDI)
    a.mov_ri_label(R8, "d:numbuf")
    a.add_ri(R8, 63)
    a.xor_rr(R9, R9)                   # negative flag
    a.test_rr(RAX, RAX)
    a.jcc(NS, "rt:ntb.pos")
    a.neg_r(RAX)
    a.mov_ri(R9, 1)
    a.label("rt:ntb.pos")
    a.mov_ri(R10, 10)
    a.label("rt:ntb.loop")
    a.xor_rr(RDX, RDX)
    a.div_r(R10)
    a.add_ri(RDX, 48)
    a.mov8_mr(R8, 0, RDX)
    a.sub_ri(R8, 1)
    a.test_rr(RAX, RAX)
    a.jcc(NE, "rt:ntb.loop")
    a.cmp_ri(R9, 0)
    a.jcc(E, "rt:ntb.done")
    a.mov_ri(RDX, 45)
    a.mov8_mr(R8, 0, RDX)
    a.sub_ri(R8, 1)
    a.label("rt:ntb.done")
    a.add_ri(R8, 1)
    a.mov_ri_label(RDX, "d:numbuf")
    a.add_ri(RDX, 64)
    a.sub_rr(RDX, R8)
    a.mov_rr(RAX, R8)
    a.ret()

    a.label("rt:print_int")             # rdi = native int
    a.call("rt:num_to_buf")
    a.mov_rr(RSI, RAX)
    a.call("rt:write")
    a.ret()

    a.label("rt:str_from_int")          # rdi = native int -> tagged string
    a.call("rt:num_to_buf")             # rax=buf, rdx=len
    a.mov_rr(R9, RAX)
    a.mov_rr(R10, RDX)
    a.mov_rr(RDI, R10)
    a.add_ri(RDI, 1)
    a.add_ri(RDI, 7)
    a.and_ri(RDI, -8)
    a.add_ri(RDI, OBJ_HDR)
    a.push_r(R10)                      # rt:obj_alloc clobbers r10
    a.call("rt:obj_alloc")
    a.pop_r(R10)
    a.mov_mi32(RAX, 0, TYPE_STR)
    a.mov_mr(RAX, 8, R10)
    a.mov_mr(RAX, 16, R10)
    a.mov_rr(R11, RAX)
    a.add_ri(R11, OBJ_HDR)
    a.mov_mr(RAX, 24, R11)
    a.xor_rr(R14, R14)
    a.label("rt:sfi.loop")
    a.cmp_rr(R14, R10)
    a.jcc(GE, "rt:sfi.done")
    a.movzx8_rs(R15, R9, R14)
    a.mov8_sr(R11, R14, R15)
    a.add_ri(R14, 1)
    a.jmp("rt:sfi.loop")
    a.label("rt:sfi.done")
    a.or_ri(RAX, 1)
    a.ret()

    # ------------------------------------------------------------- truthiness
    a.label("rt:truthy")                # rdi = tagged -> rax = 0/1 (native)
    a.mov_rr(RAX, RDI)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 0)
    a.jcc(E, "rt:truthy.int")
    a.cmp_ri(RAX, 2)
    a.jcc(E, "rt:truthy.bool")
    a.cmp_ri(RAX, 4)
    a.jcc(E, "rt:truthy.false")
    if FIX:
        a.cmp_ri(RAX, FIX_TAG)
        a.jcc(E, "rt:truthy.fix")
    a.cmp_ri(RAX, 1)
    a.jcc(E, "rt:truthy.ptr")
    a.call("rt:err_badtag")
    if FIX:
        a.label("rt:truthy.fix")
        a.and_ri(RDI, -8)
        a.cmp_ri(RDI, 0)
        a.jcc(NE, "rt:truthy.true")
        a.jmp("rt:truthy.false")
    a.label("rt:truthy.int")
    a.mov_rr(RAX, RDI)
    a.sar_ri(RAX, 3)
    a.cmp_ri(RAX, 0)
    a.jcc(NE, "rt:truthy.true")
    a.jmp("rt:truthy.false")
    a.label("rt:truthy.bool")
    a.cmp_ri(RDI, TRUE)
    a.jcc(E, "rt:truthy.true")
    a.jmp("rt:truthy.false")
    a.label("rt:truthy.ptr")
    a.mov_rr(RBX, RDI)
    a.and_ri(RBX, -8)
    a.mov_rm(RAX, RBX, 8)
    a.cmp_ri(RAX, 0)
    a.jcc(NE, "rt:truthy.true")
    a.label("rt:truthy.false")
    a.mov_ri(RAX, 0)
    a.ret()
    a.label("rt:truthy.true")
    a.mov_ri(RAX, 1)
    a.ret()

    # ------------------------------------------------------------- printing
    a.label("rt:print_val")             # rdi = tagged value
    a.mov_rr(RAX, RDI)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 0)
    a.jcc(E, "rt:pv.int")
    a.cmp_ri(RAX, 1)
    a.jcc(E, "rt:pv.ptr")
    a.cmp_ri(RAX, 2)
    a.jcc(E, "rt:pv.bool")
    a.cmp_ri(RAX, 4)
    a.jcc(E, "rt:pv.none")
    if FIX:
        a.cmp_ri(RAX, FIX_TAG)
        a.jcc(E, "rt:pv.fix")
    a.call("rt:err_badtag")
    a.label("rt:pv.int")
    a.mov_rr(RAX, RDI)
    a.sar_ri(RAX, 3)
    a.mov_rr(RDI, RAX)
    a.call("rt:print_int")
    a.ret()
    a.label("rt:pv.bool")
    a.cmp_ri(RDI, TRUE)
    a.jcc(E, "rt:pv.is_true")
    a.mov_ri_label(RSI, "d:false_s")
    a.mov_ri(RDX, 5)
    a.call("rt:write")
    a.ret()
    a.label("rt:pv.is_true")
    a.mov_ri_label(RSI, "d:true_s")
    a.mov_ri(RDX, 4)
    a.call("rt:write")
    a.ret()
    a.label("rt:pv.none")
    a.mov_ri_label(RSI, "d:none_s")
    a.mov_ri(RDX, 4)
    a.call("rt:write")
    a.ret()
    a.label("rt:pv.ptr")
    a.mov_rr(RBX, RDI)
    a.and_ri(RBX, -8)
    a.mov_rm(RAX, RBX, 0)
    a.cmp_ri(RAX, TYPE_STR)
    a.jcc(E, "rt:pv.str")
    a.cmp_ri(RAX, TYPE_LIST)
    a.jcc(E, "rt:pv.list")
    a.cmp_ri(RAX, TYPE_DICT)
    a.jcc(E, "rt:pv.dict")
    a.call("rt:err_badtag")
    a.label("rt:pv.dict")
    a.mov_ri_label(RSI, "d:lbrace"); a.mov_ri(RDX, 1)
    a.call("rt:write")
    a.mov_rm(R12, RBX, 16); a.shr_ri(R12, 4)   # slot count
    a.xor_rr(R13, R13)                          # scan index
    a.mov_rm(R14, RBX, 24)                      # pair array
    a.xor_rr(R10, R10)                          # printed count
    a.label("rt:pvd.loop")
    a.cmp_rr(R13, R12); a.jcc(GE, "rt:pvd.end")
    a.mov_rr(RAX, R13); a.shl_ri(RAX, 4); a.add_rr(RAX, R14)
    a.mov_rm(R15, RAX, 0)                       # key (tagged)
    a.mov_rm(R9, RAX, 8)                        # value (tagged)
    a.cmp_ri(R15, 4); a.jcc(E, "rt:pvd.next")
    a.cmp_ri(R15, 12); a.jcc(E, "rt:pvd.next")
    a.cmp_ri(R10, 0); a.jcc(E, "rt:pvd.item")
    _push(a, RBX, R12, R13, R14, R10, R15, R9)
    a.mov_ri_label(RSI, "d:comma"); a.mov_ri(RDX, 2)
    a.call("rt:write")
    _pop(a, RBX, R12, R13, R14, R10, R15, R9)
    a.label("rt:pvd.item")
    _push(a, RBX, R12, R13, R14, R10, R15, R9)
    a.mov_ri_label(RSI, "d:quote"); a.mov_ri(RDX, 1)
    a.call("rt:write")
    _pop(a, RBX, R12, R13, R14, R10, R15, R9)
    _push(a, RBX, R12, R13, R14, R10, R15, R9)
    a.mov_rr(RDI, R15)
    a.call("rt:to_str")
    a.mov_rr(RDI, RAX)
    a.call("rt:print_val")
    _pop(a, RBX, R12, R13, R14, R10, R15, R9)
    _push(a, RBX, R12, R13, R14, R10, R15, R9)
    a.mov_ri_label(RSI, "d:quote"); a.mov_ri(RDX, 1)
    a.call("rt:write")
    a.mov_ri_label(RSI, "d:colon"); a.mov_ri(RDX, 2)
    a.call("rt:write")
    _pop(a, RBX, R12, R13, R14, R10, R15, R9)
    _push(a, RBX, R12, R13, R14, R10, R15, R9)
    a.mov_rr(RDI, R9)
    a.call("rt:print_val")
    _pop(a, RBX, R12, R13, R14, R10, R15, R9)
    a.add_ri(R10, 1)
    a.label("rt:pvd.next")
    a.add_ri(R13, 1)
    a.jmp("rt:pvd.loop")
    a.label("rt:pvd.end")
    a.mov_ri_label(RSI, "d:rbrace"); a.mov_ri(RDX, 1)
    a.call("rt:write")
    a.ret()
    a.label("rt:pv.str")
    a.mov_rm(RSI, RBX, 24)
    a.mov_rm(RDX, RBX, 8)
    a.call("rt:write")
    a.ret()
    a.label("rt:pv.list")
    a.mov_ri_label(RSI, "d:lbrack")
    a.mov_ri(RDX, 1)
    a.call("rt:write")
    a.mov_rm(R12, RBX, 8)              # len
    a.xor_rr(R13, R13)                 # i
    a.mov_rm(R14, RBX, 24)             # data
    a.label("rt:pv.loop")
    a.cmp_rr(R13, R12)
    a.jcc(GE, "rt:pv.end")
    a.cmp_ri(R13, 0)
    a.jcc(E, "rt:pv.skip")
    a.push_r(RBX); a.push_r(R12); a.push_r(R13); a.push_r(R14)
    a.mov_ri_label(RSI, "d:comma")
    a.mov_ri(RDX, 2)
    a.call("rt:write")
    a.pop_r(R14); a.pop_r(R13); a.pop_r(R12); a.pop_r(RBX)
    a.label("rt:pv.skip")
    a.push_r(RBX); a.push_r(R12); a.push_r(R13); a.push_r(R14)
    a.mov_rs(RDI, R14, R13, 8)
    a.call("rt:print_val")
    a.pop_r(R14); a.pop_r(R13); a.pop_r(R12); a.pop_r(RBX)
    a.add_ri(R13, 1)
    a.jmp("rt:pv.loop")
    a.label("rt:pv.end")
    a.mov_ri_label(RSI, "d:rbrack")
    a.mov_ri(RDX, 1)
    a.call("rt:write")
    a.ret()

    # ---------------------------------------------------------- membership
    a.label("rt:contains")              # rdi=container, rsi=item -> tagged bool
    a.mov_rr(RAX, RDI)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 1)
    a.jcc(NE, "rt:err_type")
    a.mov_rr(RBX, RDI)
    a.and_ri(RBX, -8)
    a.mov_rm(RCX, RBX, 0)
    a.cmp_ri(RCX, TYPE_LIST)
    a.jcc(E, "rt:cont.list")
    a.cmp_ri(RCX, TYPE_STR)
    a.jcc(E, "rt:cont.str")
    a.cmp_ri(RCX, TYPE_DICT)
    a.jcc(E, "rt:cont.dict")
    a.call("rt:err_type")
    a.label("rt:cont.dict")
    a.mov_rr(RDI, RBX)
    a.call("rt:dict_slot")              # rsi still holds the item
    a.cmp_ri(RAX, 0)
    a.jcc(GE, "rt:cont.true")
    a.jmp("rt:cont.false")
    a.label("rt:cont.list")
    a.mov_rm(R8, RBX, 8)
    a.mov_rm(R9, RBX, 24)
    a.xor_rr(R10, R10)
    a.label("rt:cont.lloop")
    a.cmp_rr(R10, R8)
    a.jcc(GE, "rt:cont.false")
    a.push_r(RBX); a.push_r(R8); a.push_r(R9); a.push_r(R10); a.push_r(RSI)
    a.mov_rr(RDI, RSI)
    a.mov_rs(RAX, R9, R10, 8)
    a.mov_rr(RSI, RAX)
    a.call("rt:eq")
    a.pop_r(RSI); a.pop_r(R10); a.pop_r(R9); a.pop_r(R8); a.pop_r(RBX)
    a.cmp_ri(RAX, TRUE)
    a.jcc(E, "rt:cont.true")
    a.add_ri(R10, 1)
    a.jmp("rt:cont.lloop")
    a.label("rt:cont.str")              # substring search
    a.mov_rr(RAX, RSI)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 1)
    a.jcc(NE, "rt:err_type")
    a.mov_rr(RCX, RSI)
    a.and_ri(RCX, -8)
    a.mov_rm(RAX, RCX, 0)
    a.cmp_ri(RAX, TYPE_STR)
    a.jcc(NE, "rt:err_type")
    a.mov_rm(R8, RBX, 8)               # len(container)
    a.mov_rm(R9, RCX, 8)               # len(item)
    a.cmp_rr(R9, R8)
    a.jcc(G, "rt:cont.false")
    a.cmp_ri(R9, 0)
    a.jcc(E, "rt:cont.true")
    a.mov_rm(R10, RBX, 24)
    a.mov_rm(R11, RCX, 24)
    a.xor_rr(R12, R12)
    a.label("rt:cont.outer")
    a.mov_rr(RAX, R8)
    a.sub_rr(RAX, R9)
    a.cmp_rr(R12, RAX)
    a.jcc(G, "rt:cont.false")
    a.xor_rr(R13, R13)
    a.label("rt:cont.inner")
    a.cmp_rr(R13, R9)
    a.jcc(GE, "rt:cont.true")
    a.mov_rr(RAX, R12)
    a.add_rr(RAX, R13)
    a.movzx8_rs(R14, R10, RAX)
    a.movzx8_rs(R15, R11, R13)
    a.cmp_rr(R14, R15)
    a.jcc(NE, "rt:cont.next")
    a.add_ri(R13, 1)
    a.jmp("rt:cont.inner")
    a.label("rt:cont.next")
    a.add_ri(R12, 1)
    a.jmp("rt:cont.outer")
    a.label("rt:cont.true")
    a.mov_ri(RAX, TRUE)
    a.ret()
    a.label("rt:cont.false")
    a.mov_ri(RAX, FALSE)
    a.ret()

    a.label("rt:abs")                   # rdi=tagged -> tagged
    a.mov_rr(RAX, RDI)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 0)
    a.jcc(NE, "rt:err_type")
    a.mov_rr(RAX, RDI)
    a.mov_rr(R11, RAX)
    a.neg_r(R11)
    a.jcc(O, "rt:err_ovf")             # abs(INT_MIN) has no 61-bit representation
    a.test_rr(RAX, RAX)
    a.cmovcc_rr(S, RAX, R11)
    a.ret()

    a.label("rt:minmax")                # rdi=0(min)/1(max), rsi=a, rdx=b -> tagged
    a.mov_rr(R8, RDI)
    a.mov_rr(R9, RSI)
    a.mov_rr(R10, RDX)
    a.mov_rr(RAX, R9)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 0)
    a.jcc(NE, "rt:err_type")
    a.mov_rr(RAX, R10)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 0)
    a.jcc(NE, "rt:err_type")
    a.cmp_ri(R8, 0)
    a.jcc(NE, "rt:mm.max")
    a.cmp_rr(R9, R10)
    a.cmovcc_rr(G, R9, R10)
    a.jmp("rt:mm.done")
    a.label("rt:mm.max")
    a.cmp_rr(R9, R10)
    a.cmovcc_rr(L, R9, R10)
    a.label("rt:mm.done")
    a.mov_rr(RAX, R9)
    a.ret()

    # ------------------------------------------------------------ equality
    a.label("rt:str_eq_raw")            # rbx=addrA, rcx=addrB -> tagged bool
    a.mov_rm(R8, RBX, 8)
    a.mov_rm(R9, RCX, 8)
    a.cmp_rr(R8, R9)
    a.jcc(NE, "rt:seq.false")
    a.mov_rm(R10, RBX, 24)
    a.mov_rm(R11, RCX, 24)
    a.xor_rr(R12, R12)
    a.label("rt:seq.loop")
    a.cmp_rr(R12, R8)
    a.jcc(GE, "rt:seq.true")
    a.movzx8_rs(R13, R10, R12)
    a.movzx8_rs(R14, R11, R12)
    a.cmp_rr(R13, R14)
    a.jcc(NE, "rt:seq.false")
    a.add_ri(R12, 1)
    a.jmp("rt:seq.loop")
    a.label("rt:seq.true")
    a.mov_ri(RAX, TRUE)
    a.ret()
    a.label("rt:seq.false")
    a.mov_ri(RAX, FALSE)
    a.ret()

    a.label("rt:eq")                    # rdi=a, rsi=b -> tagged bool
    a.mov_rr(RAX, RDI)
    a.and_ri(RAX, 7)
    a.mov_rr(R8, RSI)
    a.and_ri(R8, 7)
    a.cmp_rr(RAX, R8)
    a.jcc(NE, "rt:eq.false")
    a.cmp_ri(RAX, 0)
    a.jcc(E, "rt:eq.same")
    a.cmp_ri(RAX, 2)
    a.jcc(E, "rt:eq.same")
    a.cmp_ri(RAX, 4)
    a.jcc(E, "rt:eq.same")
    a.cmp_ri(RAX, 1)
    a.jcc(E, "rt:eq.ptr")
    if FIX:
        a.cmp_ri(RAX, FIX_TAG)
        a.jcc(E, "rt:eq.fix")
    a.call("rt:err_badtag")
    if FIX:
        a.label("rt:eq.fix")
        a.cmp_rr(RDI, RSI)
        a.jcc(E, "rt:eq.true")
        a.jmp("rt:eq.false")
    a.label("rt:eq.same")
    a.cmp_rr(RDI, RSI)
    a.jcc(NE, "rt:eq.false")
    a.jmp("rt:eq.true")
    a.label("rt:eq.ptr")
    a.mov_rr(RBX, RDI)
    a.and_ri(RBX, -8)
    a.mov_rr(RCX, RSI)
    a.and_ri(RCX, -8)
    a.cmp_rr(RBX, RCX)
    a.jcc(E, "rt:eq.true")
    a.mov_rm(RAX, RBX, 0)
    a.mov_rm(R9, RCX, 0)
    a.cmp_rr(RAX, R9)
    a.jcc(NE, "rt:eq.false")
    a.cmp_ri(RAX, TYPE_STR)
    a.jcc(E, "rt:eq.str")
    a.jmp("rt:eq.listcheck")
    a.label("rt:eq.listcheck")
    a.cmp_ri(RAX, TYPE_LIST)
    a.jcc(E, "rt:eq.list")
    a.cmp_ri(RAX, TYPE_DICT)
    a.jcc(E, "rt:eq.dict")
    a.call("rt:err_badtag")
    a.label("rt:eq.dict")
    # identity was already handled above; two distinct dict objects compare
    # unequal (Larkfly has no structural dict equality yet).
    a.jmp("rt:eq.false")
    a.label("rt:eq.str")
    a.call("rt:str_eq_raw")
    a.ret()
    a.label("rt:eq.list")
    a.mov_rm(R8, RBX, 8)
    a.mov_rm(R9, RCX, 8)
    a.cmp_rr(R8, R9)
    a.jcc(NE, "rt:eq.false")
    a.mov_rm(R10, RBX, 24)
    a.mov_rm(R11, RCX, 24)
    a.xor_rr(R12, R12)
    a.label("rt:eql.loop")
    a.cmp_rr(R12, R8)
    a.jcc(GE, "rt:eq.true")
    a.push_r(RBX); a.push_r(RCX); a.push_r(R8); a.push_r(R10)
    a.push_r(R11); a.push_r(R12)
    a.mov_rs(RDI, R10, R12, 8)
    a.mov_rs(RSI, R11, R12, 8)
    a.call("rt:eq")
    a.pop_r(R12); a.pop_r(R11); a.pop_r(R10); a.pop_r(R8)
    a.pop_r(RCX); a.pop_r(RBX)
    a.cmp_ri(RAX, TRUE)
    a.jcc(NE, "rt:eq.false")
    a.add_ri(R12, 1)
    a.jmp("rt:eql.loop")
    a.label("rt:eq.true")
    a.mov_ri(RAX, TRUE)
    a.ret()
    a.label("rt:eq.false")
    a.mov_ri(RAX, FALSE)
    a.ret()

    # ---------------------------------------------------------- comparisons
    a.label("rt:cmp")                   # rdi=opcode, rsi=a, rdx=b -> tagged bool
    a.mov_rr(R8, RDI)                  # op
    a.mov_rr(R9, RSI)                  # a
    a.mov_rr(R10, RDX)                 # b
    a.mov_rr(RAX, R9)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 0)
    a.jcc(NE, "rt:cmp.ptr")
    a.mov_rr(R11, R10)
    a.and_ri(R11, 7)
    a.cmp_ri(R11, 0)
    if FIX:
        a.jcc(E, "rt:cmp.finish")      # both int
        a.cmp_ri(R11, FIX_TAG)
        a.jcc(E, "rt:cmp.intfix")
        a.cmp_ri(RAX, FIX_TAG)
        a.jcc(E, "rt:cmp.fixint")     # a=fix, b=int
        a.jmp("rt:err_type")
        a.label("rt:cmp.intfix")
        a.mov_rr(R11, R9)             # int operand (kept for the overflow case)
        a.mov_ri(R12, FIX_SCALE)
        a.imul_rr(R9, R12)            # scale int payload up to fixed payload
        a.jcc(O, "rt:cmp.intovf_a")
        a.or_ri(R9, FIX_TAG)          # int payload has tag 000; fixed is | 3
        a.jmp("rt:cmp.finish")
        a.label("rt:cmp.fixint")
        a.mov_rr(R11, R10)            # int operand
        a.mov_ri(R12, FIX_SCALE)
        a.imul_rr(R10, R12)
        a.jcc(O, "rt:cmp.intovf_b")
        a.or_ri(R10, FIX_TAG)
        a.jmp("rt:cmp.finish")
        # |int| * 1000 no longer fits 61 bits, so |int| > |fixed| and the signs
        # decide: feed the ordinary setcc evaluation a normalised (+1/-1, 0)
        # pair instead of a wrapped value.
        a.label("rt:cmp.intovf_a")    # a is the int
        a.mov_rr(R9, R11)
        a.sar_ri(R9, 63)
        a.and_ri(R9, -16)
        a.add_ri(R9, 8)               # +8 or -8
        a.mov_ri(R10, 0)
        a.jmp("rt:cmp.finish")
        a.label("rt:cmp.intovf_b")    # b is the int
        a.mov_rr(R10, R11)
        a.sar_ri(R10, 63)
        a.and_ri(R10, -16)
        a.add_ri(R10, 8)
        a.mov_ri(R9, 0)
        a.jmp("rt:cmp.finish")
    else:
        a.jcc(NE, "rt:err_type")
    a.jmp("rt:cmp.finish")             # r9=a tagged, r10=b tagged
    if FIX:
        a.label("rt:cmp.fixa")
        a.cmp_ri(R11, 0)
        a.jcc(E, "rt:cmp.fixint")
        a.cmp_ri(R11, FIX_TAG)
        a.jcc(E, "rt:cmp.finish")
        a.jmp("rt:err_type")
    a.label("rt:cmp.ptr")
    if FIX:
        a.mov_rr(R11, R10); a.and_ri(R11, 7)
        a.cmp_ri(RAX, FIX_TAG)
        a.jcc(E, "rt:cmp.fixa")
    a.cmp_ri(RAX, 1)
    a.jcc(NE, "rt:err_type")
    a.mov_rr(R11, R10)
    a.and_ri(R11, 7)
    a.cmp_ri(R11, 1)
    a.jcc(NE, "rt:err_type")
    a.mov_rr(RBX, R9)
    a.and_ri(RBX, -8)
    a.mov_rr(RCX, R10)
    a.and_ri(RCX, -8)
    a.mov_rm(RAX, RBX, 0)
    a.cmp_ri(RAX, TYPE_STR)
    a.jcc(NE, "rt:err_type")
    a.mov_rm(R12, RCX, 0)
    a.cmp_ri(R12, TYPE_STR)
    a.jcc(NE, "rt:err_type")
    # lexicographic: compute -1/0/1 into r9 (as native)
    a.mov_rm(R13, RBX, 8)              # lenA
    a.mov_rm(R14, RCX, 8)              # lenB
    a.mov_rm(R15, RBX, 24)             # dataA
    a.mov_rm(R9, RCX, 24)              # dataB (r9 reused as loop counter below)
    a.push_r(R9)                       # save dataB
    a.xor_rr(R9, R9)                   # i
    a.label("rt:cmps.loop")
    a.mov_rr(RAX, R13)
    a.cmp_rr(RAX, R14)
    a.jcc(G, "rt:cmps.cmp1")           # lenA > lenB -> use lenB
    a.jmp("rt:cmps.cmp2")
    a.label("rt:cmps.cmp1")
    a.mov_rr(RAX, R14)
    a.label("rt:cmps.cmp2")            # rax = min(lenA,lenB)
    a.cmp_rr(R9, RAX)
    a.jcc(GE, "rt:cmps.lendiff")
    a.movzx8_rs(RAX, R15, R9)         # byte A
    a.mov_rr(RBX, RSP)
    a.mov_rm(RBX, RBX, 0)             # dataB from stack
    a.movzx8_rs(R10, RBX, R9)         # byte B
    a.cmp_rr(RAX, R10)
    a.jcc(G, "rt:cmps.gt")
    a.jcc(L, "rt:cmps.lt")
    a.add_ri(R9, 1)
    a.jmp("rt:cmps.loop")
    a.label("rt:cmps.lendiff")
    a.cmp_rr(R13, R14)
    a.jcc(G, "rt:cmps.gt")
    a.jcc(L, "rt:cmps.lt")
    a.mov_ri(R9, 0)
    a.jmp("rt:cmps.ready")
    a.label("rt:cmps.gt")
    a.mov_ri(R9, 1)
    a.jmp("rt:cmps.ready")
    a.label("rt:cmps.lt")
    a.mov_ri(R9, -1)
    a.label("rt:cmps.ready")
    a.pop_r(R11)                       # discard saved dataB
    a.mov_ri(R10, 0)                   # normalised second operand
    a.jmp("rt:cmp.eval")               # r9 carries -1/0/1

    a.label("rt:cmp.finish")           # ints: r9=a tagged, r10=b tagged
    # evaluate via setcc on r9 vs r10
    a.label("rt:cmp.eval")             # r8=opcode, r9=a', r10=b'
    a.cmp_ri(R8, C_LT)
    a.jcc(NE, "rt:cmp.e1")
    a.cmp_rr(R9, R10)
    a.setcc_r(L, RAX)
    a.movzx8_rr(RAX, RAX)
    a.jmp("rt:cmp.mkbool")
    a.label("rt:cmp.e1")
    a.cmp_ri(R8, C_LE)
    a.jcc(NE, "rt:cmp.e2")
    a.cmp_rr(R9, R10)
    a.setcc_r(LE, RAX)
    a.movzx8_rr(RAX, RAX)
    a.jmp("rt:cmp.mkbool")
    a.label("rt:cmp.e2")
    a.cmp_ri(R8, C_GT)
    a.jcc(NE, "rt:cmp.e3")
    a.cmp_rr(R9, R10)
    a.setcc_r(G, RAX)
    a.movzx8_rr(RAX, RAX)
    a.jmp("rt:cmp.mkbool")
    a.label("rt:cmp.e3")
    a.cmp_rr(R9, R10)
    a.setcc_r(GE, RAX)
    a.movzx8_rr(RAX, RAX)
    a.label("rt:cmp.mkbool")
    a.cmp_ri(RAX, 0)
    a.jcc(E, "rt:cmp.mkfalse")
    a.mov_ri(RAX, TRUE)
    a.ret()
    a.label("rt:cmp.mkfalse")
    a.mov_ri(RAX, FALSE)
    a.ret()

    # ------------------------------------------------------------- arithmetic
    a.label("rt:arith")                 # rdi=op, rsi=a, rdx=b -> tagged
    a.mov_rr(R8, RDI)
    a.mov_rr(R9, RSI)
    a.mov_rr(R10, RDX)
    a.mov_rr(RAX, R9)
    a.and_ri(RAX, 7)
    if FIX:
        a.cmp_ri(RAX, FIX_TAG)
        a.jcc(E, "rt:arith.fixa")
    a.cmp_ri(RAX, 0)
    a.jcc(NE, "rt:arith.obj")
    a.mov_rr(R11, R10)
    a.and_ri(R11, 7)
    if FIX:
        a.cmp_ri(R11, FIX_TAG)
        a.jcc(E, "rt:arith.intfix")
    a.cmp_ri(R11, 0)
    a.jcc(NE, "rt:arith.obj")
    # both are small integers
    a.cmp_ri(R8, OP_ADD)
    a.jcc(NE, "rt:arith.a1")
    a.mov_rr(RAX, R9); a.add_rr(RAX, R10); a.jcc(O, "rt:err_ovf"); a.ret()
    a.label("rt:arith.a1")
    a.cmp_ri(R8, OP_SUB)
    a.jcc(NE, "rt:arith.a2")
    a.mov_rr(RAX, R9); a.sub_rr(RAX, R10); a.jcc(O, "rt:err_ovf"); a.ret()
    a.label("rt:arith.a2")
    a.cmp_ri(R8, OP_MUL)
    a.jcc(NE, "rt:arith.a3")
    a.mov_rr(RAX, R9); a.sar_ri(RAX, 3); a.imul_rr(RAX, R10); a.jcc(O, "rt:err_ovf"); a.ret()
    a.label("rt:arith.a3")
    a.cmp_ri(R8, OP_POW)
    a.jcc(NE, "rt:arith.a4")
    # integer power by repeated squaring (tagged operands)
    a.mov_rr(RAX, R9); a.sar_ri(RAX, 3)   # native base
    a.mov_rr(RBX, R10); a.sar_ri(RBX, 3)  # native exponent
    a.cmp_ri(RBX, 0); a.jcc(L, "rt:err_type")
    a.mov_ri(RCX, 1)                       # accumulator
    a.label("rt:arith.pow")
    a.cmp_ri(RBX, 0); a.jcc(E, "rt:arith.powdone")
    a.mov_rr(R12, RBX); a.and_ri(R12, 1)
    a.cmp_ri(R12, 0); a.jcc(E, "rt:arith.powshift")
    a.imul_rr(RCX, RAX)
    a.jcc(O, "rt:err_ovf")
    _check_int_range(a, RCX, R11)
    a.label("rt:arith.powshift")
    a.shr_ri(RBX, 1)
    a.cmp_ri(RBX, 0); a.jcc(E, "rt:arith.powdone")
    # square only when another round follows: the final squaring is never
    # used, and 2 ** 59 must not fail on an unused 2 ** 118.
    a.imul_rr(RAX, RAX)
    a.jcc(O, "rt:err_ovf")
    _check_int_range(a, RAX, R11)
    a.jmp("rt:arith.pow")
    a.label("rt:arith.powdone")
    a.mov_rr(RAX, RCX); a.shl_ri(RAX, 3); a.ret()
    a.label("rt:arith.a4")
    # division / modulo (floor semantics, like Python)
    a.mov_rr(RBX, R10)
    a.sar_ri(RBX, 3)                   # native b
    a.cmp_ri(RBX, 0)
    a.jcc(E, "rt:err_div0")
    a.mov_rr(RAX, R9)
    a.sar_ri(RAX, 3)                   # native a
    a.cqo()
    a.idiv_r(RBX)                      # rax=quot, rdx=rem
    a.cmp_ri(R8, OP_DIV)
    a.jcc(E, "rt:arith.div")
    # modulo: rem += b when signs differ and rem != 0
    a.mov_rr(RAX, RDX)
    a.cmp_ri(RAX, 0)
    a.jcc(E, "rt:arith.modtag")
    a.mov_rr(RCX, R9)
    a.xor_rr(RCX, R10)                 # sign(a) xor sign(b) on tagged words
    a.cmp_ri(RCX, 0)
    a.jcc(GE, "rt:arith.modtag")
    a.add_rr(RAX, RBX)
    a.label("rt:arith.modtag")
    a.shl_ri(RAX, 3)
    a.ret()
    a.label("rt:arith.div")
    a.cmp_ri(RDX, 0)
    a.jcc(E, "rt:arith.divtag")
    a.mov_rr(RCX, R9)
    a.xor_rr(RCX, R10)
    a.cmp_ri(RCX, 0)
    a.jcc(GE, "rt:arith.divtag")
    a.sub_ri(RAX, 1)
    a.label("rt:arith.divtag")
    _check_int_range(a, RAX, R11)     # (-2**60) // -1 has no 61-bit result
    a.shl_ri(RAX, 3)
    a.ret()
    a.label("rt:arith.obj")
    a.cmp_ri(R8, OP_ADD)
    a.jcc(NE, "rt:arith.mulcase")
    a.mov_rr(R11, R10)
    a.and_ri(R11, 7)
    a.cmp_ri(RAX, 1)
    a.jcc(NE, "rt:err_type")
    a.cmp_ri(R11, 1)
    a.jcc(NE, "rt:err_type")
    a.mov_rr(RBX, R9); a.and_ri(RBX, -8)
    a.mov_rr(RCX, R10); a.and_ri(RCX, -8)
    a.mov_rm(RAX, RBX, 0)
    a.mov_rm(R12, RCX, 0)
    a.cmp_rr(RAX, R12)
    a.jcc(NE, "rt:err_type")
    a.cmp_ri(RAX, TYPE_STR)
    a.jcc(E, "rt:str_cat")
    a.cmp_ri(RAX, TYPE_LIST)
    a.jcc(E, "rt:list_cat")
    a.call("rt:err_type")
    a.label("rt:arith.mulcase")
    a.cmp_ri(R8, OP_MUL); a.jcc(NE, "rt:err_type")
    a.mov_rr(RAX, R9); a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 1); a.jcc(NE, "rt:arith.mulb")
    a.mov_rr(R11, R10); a.and_ri(R11, 7)
    a.cmp_ri(R11, 0); a.jcc(NE, "rt:err_type")
    a.mov_rr(RDI, R9); a.mov_rr(RSI, R10)
    a.jmp("rt:str_repeat")
    a.label("rt:arith.mulb")
    a.mov_rr(RAX, R10); a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 1); a.jcc(NE, "rt:err_type")
    a.mov_rr(R11, R9); a.and_ri(R11, 7)
    a.cmp_ri(R11, 0); a.jcc(NE, "rt:err_type")
    a.mov_rr(RDI, R10); a.mov_rr(RSI, R9)
    a.jmp("rt:str_repeat")

    a.label("rt:str_repeat")            # rdi=tagged str, rsi=tagged int
    a.mov_rr(R12, RDI); a.and_ri(R12, -8)
    a.mov_rm(R13, R12, 8)              # len
    a.cmp_ri(R13, 0); a.jcc(E, "rt:sr.empty")   # empty source: no spin
    a.mov_rr(R14, RSI); a.sar_ri(R14, 3)
    a.cmp_ri(R14, 0); a.jcc(LE, "rt:sr.empty")
    a.mov_rr(R15, R13); a.imul_rr(R15, R14)
    a.jcc(O, "rt:err_oom")             # len * count wrapped: cannot allocate
    _push(a, R12, R13, R14, R15)
    a.mov_ri(RDI, TYPE_STR); a.mov_rr(RSI, R15)
    a.call("rt:new_obj")
    _pop(a, R12, R13, R14, R15)
    a.mov_rr(R11, RAX); a.and_ri(R11, -8)
    a.mov_mr(R11, 8, R15)
    a.mov_rm(R10, R11, 24)             # dst cursor
    a.mov_rm(R9, R12, 24)              # src
    a.xor_rr(RCX, RCX)
    a.label("rt:sr.outer")
    a.cmp_rr(RCX, R14); a.jcc(GE, "rt:sr.done")
    a.xor_rr(RDX, RDX)
    a.label("rt:sr.inner")
    a.cmp_rr(RDX, R13); a.jcc(GE, "rt:sr.next")
    a.movzx8_rs(RAX, R9, RDX)
    a.mov8_mr(R10, 0, RAX)
    a.add_ri(R10, 1); a.add_ri(RDX, 1)
    a.jmp("rt:sr.inner")
    a.label("rt:sr.next")
    a.add_ri(RCX, 1); a.jmp("rt:sr.outer")
    a.label("rt:sr.done")
    a.mov_rr(RAX, R11); a.or_ri(RAX, 1); a.ret()
    a.label("rt:sr.empty")
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1); a.ret()

    # -------------------------------------------------------- string concat
    a.label("rt:str_cat")               # rbx=addrA, rcx=addrB -> tagged
    a.mov_rm(R8, RBX, 8)
    a.mov_rm(R9, RCX, 8)
    a.mov_rr(R10, R8)
    a.add_rr(R10, R9)
    a.push_r(R8); a.push_r(R9); a.push_r(R10)   # new_obj clobbers r8-r10
    a.mov_ri(RDI, TYPE_STR)
    a.mov_rr(RSI, R10)
    a.call("rt:new_obj")                # rax = tagged new string
    a.pop_r(R10); a.pop_r(R9); a.pop_r(R8)
    a.push_r(RAX)
    a.mov_rr(R11, RAX)
    a.and_ri(R11, -8)
    a.mov_mr(R11, 8, R10)
    a.mov_rm(R12, R11, 24)
    a.mov_rm(R13, RBX, 24)
    a.mov_rm(R14, RCX, 24)
    a.xor_rr(R15, R15)
    a.label("rt:sc.loop1")
    a.cmp_rr(R15, R8)
    a.jcc(GE, "rt:sc.loop2")
    a.movzx8_rs(RAX, R13, R15)
    a.mov8_sr(R12, R15, RAX)
    a.add_ri(R15, 1)
    a.jmp("rt:sc.loop1")
    a.label("rt:sc.loop2")
    a.mov_rr(RAX, R15)
    a.sub_rr(RAX, R8)                  # j = i - lenA
    a.cmp_rr(RAX, R9)
    a.jcc(GE, "rt:sc.done")
    a.movzx8_rs(RBX, R14, RAX)        # note: clobbers rbx (no longer needed)
    a.mov8_sr(R12, R15, RBX)
    a.add_ri(R15, 1)
    a.jmp("rt:sc.loop2")
    a.label("rt:sc.done")
    a.pop_r(RAX)
    a.ret()

    # ---------------------------------------------------------- list concat
    a.label("rt:list_cat")              # rbx=addrA, rcx=addrB -> tagged
    a.mov_rm(R8, RBX, 8)
    a.mov_rm(R9, RCX, 8)
    a.mov_rr(R10, R8)
    a.add_rr(R10, R9)                  # total elements
    a.push_r(R8); a.push_r(R9); a.push_r(R10)   # new_obj clobbers r8-r10
    a.mov_ri(RDI, TYPE_LIST)
    a.mov_rr(RSI, R10)
    a.shl_ri(RSI, 3)
    a.call("rt:new_obj")                # rax = tagged new list
    a.pop_r(R10); a.pop_r(R9); a.pop_r(R8)
    a.push_r(RAX)
    a.mov_rr(R11, RAX)
    a.and_ri(R11, -8)
    a.mov_mr(R11, 8, R10)
    a.mov_rm(R12, R11, 24)
    a.mov_rm(R13, RBX, 24)
    a.mov_rm(R14, RCX, 24)
    a.xor_rr(R15, R15)
    a.label("rt:lc.loop1")
    a.cmp_rr(R15, R8)
    a.jcc(GE, "rt:lc.loop2")
    a.mov_rs(RAX, R13, R15, 8)
    a.mov_sr(R12, R15, RAX, 8)
    a.add_ri(R15, 1)
    a.jmp("rt:lc.loop1")
    a.label("rt:lc.loop2")
    a.mov_rr(RAX, R15)
    a.sub_rr(RAX, R8)
    a.cmp_rr(RAX, R9)
    a.jcc(GE, "rt:lc.done")
    a.mov_rs(RBX, R14, RAX, 8)
    a.mov_sr(R12, R15, RBX, 8)
    a.add_ri(R15, 1)
    a.jmp("rt:lc.loop2")
    a.label("rt:lc.done")
    a.pop_r(RAX)
    a.ret()

    # --------------------------------------------------------------- helpers
    a.label("rt:neg")                   # rdi=tagged -> tagged
    a.mov_rr(RAX, RDI)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 0)
    a.jcc(NE, "rt:err_type")
    a.mov_rr(RAX, RDI)
    a.neg_r(RAX)
    a.jcc(O, "rt:err_ovf")
    a.ret()

    a.label("rt:len")                   # rdi=tagged -> tagged int
    a.mov_rr(RAX, RDI)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 1)
    a.jcc(NE, "rt:err_type")
    a.mov_rr(RBX, RDI)
    a.and_ri(RBX, -8)
    a.mov_rm(RAX, RBX, 8)
    a.shl_ri(RAX, 3)
    a.ret()

    a.label("rt:to_str")                # rdi=tagged -> tagged string
    a.mov_rr(RAX, RDI)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 0)
    a.jcc(E, "rt:to_str.int")
    a.cmp_ri(RAX, 1)
    a.jcc(E, "rt:to_str.ok")
    a.cmp_ri(RAX, 2)
    a.jcc(E, "rt:to_str.bool")
    a.cmp_ri(RAX, 4)
    a.jcc(E, "rt:to_str.none")
    if FIX:
        a.cmp_ri(RAX, FIX_TAG)
        a.jcc(E, "rt:fixed_str")
    a.call("rt:err_type")
    a.label("rt:to_str.int")
    a.mov_rr(RAX, RDI); a.sar_ri(RAX, 3)
    a.mov_rr(RDI, RAX)
    a.call("rt:str_from_int")
    a.ret()
    a.label("rt:to_str.ok")
    a.mov_rr(RAX, RDI)
    a.ret()
    a.label("rt:to_str.bool")
    a.cmp_ri(RDI, TRUE)
    a.jcc(E, "rt:to_str.t")
    a.mov_ri_label(RAX, "d:obj_false")
    a.or_ri(RAX, 1)
    a.ret()
    a.label("rt:to_str.t")
    a.mov_ri_label(RAX, "d:obj_true")
    a.or_ri(RAX, 1)
    a.ret()
    a.label("rt:to_str.none")
    a.mov_ri_label(RAX, "d:obj_none")
    a.or_ri(RAX, 1)
    a.ret()

    a.label("rt:to_int")                # rdi=tagged -> tagged int
    a.mov_rr(RAX, RDI)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 0)
    a.jcc(E, "rt:to_int.ok")
    a.cmp_ri(RAX, 2)
    a.jcc(E, "rt:to_int.bool")
    a.cmp_ri(RAX, 1)
    a.jcc(NE, "rt:err_type")
    a.mov_rr(RBX, RDI); a.and_ri(RBX, -8)
    a.mov_rm(R8, RBX, 0)
    a.cmp_ri(R8, TYPE_STR)
    a.jcc(NE, "rt:err_type")
    a.mov_rm(R9, RBX, 8)
    a.mov_rm(R10, RBX, 24)
    a.xor_rr(R11, R11)                 # i
    a.xor_rr(R12, R12)                 # acc
    a.mov_ri(R13, 1)                   # sign
    a.cmp_ri(R9, 0)
    a.jcc(E, "rt:to_int.done")
    a.movzx8_rs(RAX, R10, R11)
    a.cmp_ri(RAX, 45)
    a.jcc(NE, "rt:to_int.loop")
    a.mov_ri(R13, -1)
    a.add_ri(R11, 1)
    a.label("rt:to_int.loop")
    a.cmp_rr(R11, R9)
    a.jcc(GE, "rt:to_int.done")
    a.movzx8_rs(RAX, R10, R11)
    a.sub_ri(RAX, 48)
    a.cmp_ri(RAX, 0)
    a.jcc(L, "rt:err_type")
    a.cmp_ri(RAX, 9)
    a.jcc(G, "rt:err_type")
    a.mov_ri(R14, 10)
    a.imul_rr(R12, R14)
    a.jcc(O, "rt:err_ovf")
    a.add_rr(R12, RAX)
    a.jcc(O, "rt:err_ovf")
    a.add_ri(R11, 1)
    a.jmp("rt:to_int.loop")
    a.label("rt:to_int.done")
    a.mov_rr(RAX, R12)
    a.cmp_ri(R13, -1)
    a.jcc(NE, "rt:to_int.tag")
    a.neg_r(RAX)
    a.jcc(O, "rt:err_ovf")
    a.label("rt:to_int.tag")
    _check_int_range(a, RAX, RCX)      # sign is applied: -2**60 is allowed
    a.shl_ri(RAX, 3)
    a.ret()
    a.label("rt:to_int.bool")
    a.cmp_ri(RDI, TRUE)
    a.jcc(E, "rt:to_int.one")
    a.mov_ri(RAX, 0)
    a.ret()
    a.label("rt:to_int.one")
    a.mov_ri(RAX, 8)
    a.ret()
    a.label("rt:to_int.ok")
    a.mov_rr(RAX, RDI)
    a.ret()

    # ---------------------------------------------------------------- range
    a.label("rt:range")                 # rdi = native n -> tagged list
    a.mov_rr(R8, RDI)
    a.cmp_ri(R8, 0)
    a.jcc(G, "rt:range.pos")
    a.xor_rr(R8, R8)
    a.label("rt:range.pos")
    a.push_r(R8)                       # make_list/new_obj clobber r8
    a.mov_rr(RDI, R8)
    a.call("rt:make_list")
    a.pop_r(R8)
    a.mov_rr(R9, RAX)
    a.and_ri(R9, -8)
    a.mov_rm(R10, R9, 24)
    a.xor_rr(R11, R11)
    a.label("rt:range.loop")
    a.cmp_rr(R11, R8)
    a.jcc(GE, "rt:range.done")
    a.mov_rr(RAX, R11)
    a.shl_ri(RAX, 3)
    a.mov_sr(R10, R11, RAX, 8)
    a.add_ri(R11, 1)
    a.jmp("rt:range.loop")
    a.label("rt:range.done")
    a.mov_mr(R9, 8, R8)
    a.mov_rr(RAX, R9)
    a.or_ri(RAX, 1)
    a.ret()

    # --------------------------------------------------------- range(start,stop,step)
    a.label("rt:range2")                # rdi=start, rsi=stop, rdx=step (native)
    a.mov_rr(R8, RDI)
    a.mov_rr(R9, RSI)
    a.mov_rr(R10, RDX)
    a.cmp_ri(R10, 0)
    a.jcc(E, "rt:err_div0")
    a.cmp_ri(R10, 0)
    a.jcc(G, "rt:r2.pos")
    a.mov_rr(R11, R8)
    a.sub_rr(R11, R9)                  # diff = start-stop
    a.mov_rr(RAX, R10)
    a.neg_r(RAX)                       # d = -step
    a.jmp("rt:r2.common")
    a.label("rt:r2.pos")
    a.mov_rr(R11, R9)
    a.sub_rr(R11, R8)                  # diff = stop-start
    a.mov_rr(RAX, R10)
    a.label("rt:r2.common")
    a.cmp_ri(R11, 0)
    a.jcc(G, "rt:r2.nonzero")
    a.xor_rr(R12, R12)
    a.jmp("rt:r2.alloc")
    a.label("rt:r2.nonzero")
    a.mov_rr(R12, R11)
    a.add_rr(R12, RAX)
    a.sub_ri(R12, 1)
    a.mov_rr(R13, RAX)                 # divisor
    a.mov_rr(RAX, R12)
    a.cqo()
    a.idiv_r(R13)
    a.mov_rr(R12, RAX)                 # element count
    a.label("rt:r2.alloc")
    a.push_r(R8); a.push_r(R10); a.push_r(R12)
    a.mov_rr(RDI, R12)
    a.call("rt:make_list")
    a.pop_r(R12); a.pop_r(R10); a.pop_r(R8)
    a.mov_rr(R9, RAX)
    a.and_ri(R9, -8)
    a.mov_rm(R14, R9, 24)
    a.xor_rr(R15, R15)
    a.mov_rr(R13, R8)
    a.label("rt:r2.loop")
    a.cmp_rr(R15, R12)
    a.jcc(GE, "rt:r2.done")
    a.mov_rr(RAX, R13)
    a.shl_ri(RAX, 3)
    a.mov_sr(R14, R15, RAX, 8)
    a.add_rr(R13, R10)
    a.add_ri(R15, 1)
    a.jmp("rt:r2.loop")
    a.label("rt:r2.done")
    a.mov_mr(R9, 8, R12)
    a.mov_rr(RAX, R9)
    a.or_ri(RAX, 1)
    a.ret()

    # ---------------------------------------------------------- list push
    a.label("rt:list_push")             # rdi=tagged list, rsi=val -> tagged list
    a.mov_rr(R12, RSI)
    a.mov_rr(RBX, RDI)
    a.and_ri(RBX, -8)
    a.mov_rm(R8, RBX, 8)               # len
    a.mov_rm(R9, RBX, 16)
    a.shr_ri(R9, 3)                    # cap in elements
    a.cmp_rr(R8, R9)
    a.jcc(L, "rt:lp.append")
    a.mov_rr(R10, R9)
    a.shl_ri(R10, 1)
    a.add_ri(R10, 1)
    a.push_r(RBX); a.push_r(R8); a.push_r(R12)
    a.mov_ri(RDI, TYPE_LIST)
    a.mov_rr(RSI, R10)
    a.shl_ri(RSI, 3)
    a.call("rt:new_obj")
    a.pop_r(R12); a.pop_r(R8); a.pop_r(RBX)
    a.mov_rr(R13, RAX)
    a.and_ri(R13, -8)
    a.mov_rm(R14, RBX, 24)
    a.mov_rm(R15, R13, 24)
    a.xor_rr(RCX, RCX)
    a.label("rt:lp.copy")
    a.cmp_rr(RCX, R8)
    a.jcc(GE, "rt:lp.copied")
    a.mov_rs(RAX, R14, RCX, 8)
    a.mov_sr(R15, RCX, RAX, 8)
    a.add_ri(RCX, 1)
    a.jmp("rt:lp.copy")
    a.label("rt:lp.copied")
    a.mov_mr(R13, 8, R8)
    a.mov_rr(RBX, R13)
    a.label("rt:lp.append")
    a.mov_rm(R10, RBX, 24)
    a.mov_sr(R10, R8, R12, 8)
    a.add_ri(R8, 1)
    a.mov_mr(RBX, 8, R8)
    a.mov_rr(RAX, RBX)
    a.or_ri(RAX, 1)
    a.ret()

    # -------------------------------------------------------------- indexing
    a.label("rt:index")                 # rdi=obj tagged, rsi=idx tagged -> tagged element
    # dict: the index is a key (tagged), not an integer position
    a.mov_rr(RAX, RDI)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 1)
    a.jcc(NE, "rt:idx.nodict")
    a.mov_rr(RBX, RDI)
    a.and_ri(RBX, -8)
    a.mov_rm(RAX, RBX, 0)
    a.cmp_ri(RAX, TYPE_DICT)
    a.jcc(NE, "rt:idx.nodict")
    a.mov_rr(RDI, RBX)
    a.call("rt:dict_lookup")            # rsi still holds the key
    a.ret()
    a.label("rt:idx.nodict")
    a.mov_rr(RAX, RSI)
    a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 0)
    a.jcc(NE, "rt:err_type")
    a.mov_rr(R8, RSI)
    a.sar_ri(R8, 3)                    # native index
    a.mov_rr(R9, RDI)
    a.and_ri(R9, 7)
    a.cmp_ri(R9, 1)
    a.jcc(NE, "rt:err_type")
    a.mov_rr(RBX, RDI)
    a.and_ri(RBX, -8)
    a.mov_rm(R9, RBX, 0)               # type
    a.mov_rm(R10, RBX, 8)              # len
    a.cmp_ri(R8, 0)
    a.jcc(GE, "rt:idx.check")
    a.add_rr(R8, R10)
    a.label("rt:idx.check")
    a.cmp_ri(R8, 0)
    a.jcc(L, "rt:err_index")
    a.cmp_rr(R8, R10)
    a.jcc(GE, "rt:err_index")
    a.cmp_ri(R9, TYPE_LIST)
    a.jcc(E, "rt:idx.list")
    a.cmp_ri(R9, TYPE_STR)
    a.jcc(E, "rt:idx.str")
    a.call("rt:err_type")
    a.label("rt:idx.list")
    a.mov_rm(R11, RBX, 24)
    a.mov_rs(RAX, R11, R8, 8)
    a.ret()
    a.label("rt:idx.str")
    a.push_r(RBX); a.push_r(R8)
    a.mov_ri(RDI, TYPE_STR)
    a.mov_ri(RSI, 8)
    a.call("rt:new_obj")
    a.pop_r(R8); a.pop_r(RBX)
    a.mov_rr(R11, RAX)
    a.and_ri(R11, -8)
    a.mov_mi32(R11, 8, 1)
    a.mov_rm(R12, RBX, 24)
    a.movzx8_rs(R13, R12, R8)
    a.mov_rm(R14, R11, 24)
    a.mov8_mr(R14, 0, R13)
    a.ret()                            # rax still holds tagged string

    # ===================================================== glue: byte strings
    a.label("rt:cstrlen")               # rdi = char* -> rax = native length
    a.xor_rr(RAX, RAX)
    a.label("rt:csl.loop")
    a.movzx8_rs(RCX, RDI, RAX)
    a.cmp_ri(RCX, 0)
    a.jcc(E, "rt:csl.done")
    a.add_ri(RAX, 1)
    a.jmp("rt:csl.loop")
    a.label("rt:csl.done")
    a.ret()

    a.label("rt:str_alloc")             # rdi = n bytes -> tagged str, len=n
    a.mov_rr(R9, RDI)
    _push(a, R9)
    a.mov_rr(RDI, R9)
    a.add_ri(RDI, 7)
    a.and_ri(RDI, -8)
    a.add_ri(RDI, OBJ_HDR)
    a.call("rt:obj_alloc")
    _pop(a, R9)
    a.mov_rr(RBX, RAX)
    a.mov_mi32(RBX, 0, TYPE_STR)
    a.mov_mr(RBX, 8, R9)
    a.mov_rr(R10, R9)
    a.add_ri(R10, 7)
    a.and_ri(R10, -8)
    a.mov_mr(RBX, 16, R10)
    a.mov_rr(R11, RBX)
    a.add_ri(R11, OBJ_HDR)
    a.mov_mr(RBX, 24, R11)
    a.mov_rr(RAX, RBX)
    a.or_ri(RAX, 1)
    a.ret()

    a.label("rt:str_from_buf")          # rdi = ptr, rsi = n -> tagged str
    a.mov_rr(R8, RDI)
    a.mov_rr(R9, RSI)
    _push(a, R8, R9)
    a.mov_rr(RDI, R9)
    a.call("rt:str_alloc")
    _pop(a, R8, R9)
    a.mov_rr(RBX, RAX)
    a.and_ri(RBX, -8)
    a.mov_rm(R11, RBX, 24)
    a.xor_rr(R10, R10)
    a.label("rt:sfb.loop")
    a.cmp_rr(R10, R9)
    a.jcc(GE, "rt:sfb.done")
    a.movzx8_rs(RCX, R8, R10)
    a.mov8_sr(R11, R10, RCX)
    a.add_ri(R10, 1)
    a.jmp("rt:sfb.loop")
    a.label("rt:sfb.done")
    a.ret()

    a.label("rt:cstr_to_str")           # rdi = char* -> tagged str
    _push(a, RDI)
    a.call("rt:cstrlen")
    _pop(a, RDI)
    a.mov_rr(RSI, RAX)
    a.jmp("rt:str_from_buf")

    a.label("rt:to_cstr")               # rdi = tagged str -> char* (NUL terminated)
    a.mov_rr(RBX, RDI)
    a.and_ri(RBX, -8)
    a.mov_rm(R8, RBX, 8)               # len
    a.mov_rm(R9, RBX, 24)              # data
    _push(a, R8, R9)
    a.mov_rr(RDI, R8)
    a.add_ri(RDI, 8)
    a.and_ri(RDI, -8)
    a.call("rt:alloc")
    _pop(a, R8, R9)
    a.mov_rr(R12, RAX)                 # buf
    a.xor_rr(R13, R13)
    a.label("rt:tcs.loop")
    a.cmp_rr(R13, R8)
    a.jcc(GE, "rt:tcs.done")
    a.movzx8_rs(RCX, R9, R13)
    a.mov8_sr(R12, R13, RCX)
    a.add_ri(R13, 1)
    a.jmp("rt:tcs.loop")
    a.label("rt:tcs.done")
    a.xor_rr(R13, R13)
    a.mov8_sr(R12, R8, R13)            # trailing NUL at [buf+len]
    a.mov_rr(RAX, R12)
    a.ret()

    a.label("rt:cat_tagged")            # rdi = tagged str, rsi = tagged str
    a.mov_rr(RBX, RDI)
    a.and_ri(RBX, -8)
    a.mov_rr(RCX, RSI)
    a.and_ri(RCX, -8)
    a.call("rt:str_cat")
    a.ret()

    a.label("rt:substr")                # rdi=tagged str, rsi=start, rdx=end -> tagged
    a.mov_rr(R8, RDI)
    a.mov_rr(R9, RSI)
    a.mov_rr(R10, RDX)
    a.sub_rr(R10, R9)                  # n
    _push(a, R8, R9, R10)
    a.mov_rr(RDI, R10)
    a.call("rt:str_alloc")
    _pop(a, R8, R9, R10)
    a.mov_rr(RBX, RAX)
    a.and_ri(RBX, -8)
    a.mov_rm(R11, RBX, 24)             # dst
    a.mov_rr(R12, R8)
    a.and_ri(R12, -8)
    a.mov_rm(R13, R12, 24)             # src
    a.xor_rr(R14, R14)
    a.label("rt:sub.loop")
    a.cmp_rr(R14, R10)
    a.jcc(GE, "rt:sub.done")
    a.mov_rr(RAX, R9)
    a.add_rr(RAX, R14)
    a.movzx8_rs(RCX, R13, RAX)
    a.mov8_sr(R11, R14, RCX)
    a.add_ri(R14, 1)
    a.jmp("rt:sub.loop")
    a.label("rt:sub.done")
    a.mov_rr(RAX, RBX); a.or_ri(RAX, 1); a.ret()

    a.label("rt:find")                  # rdi=tagged s, rsi=tagged sub -> tagged index
    a.mov_rr(R12, RDI); a.and_ri(R12, -8)
    a.mov_rr(R13, RSI); a.and_ri(R13, -8)
    a.mov_rm(R8, R12, 8)               # n
    a.mov_rm(R9, R13, 8)               # m
    a.mov_rm(R10, R12, 24)
    a.mov_rm(R11, R13, 24)
    a.cmp_ri(R9, 0)
    a.jcc(E, "rt:find.zero")
    a.xor_rr(R14, R14)                 # i
    a.label("rt:find.outer")
    a.mov_rr(RAX, R8)
    a.sub_rr(RAX, R9)
    a.cmp_rr(R14, RAX)
    a.jcc(G, "rt:find.miss")
    a.xor_rr(R15, R15)                 # j
    a.label("rt:find.inner")
    a.cmp_rr(R15, R9)
    a.jcc(GE, "rt:find.hit")
    a.mov_rr(RCX, R14); a.add_rr(RCX, R15)
    a.movzx8_rs(RAX, R10, RCX)
    a.movzx8_rs(RDX, R11, R15)
    a.cmp_rr(RAX, RDX)
    a.jcc(NE, "rt:find.next")
    a.add_ri(R15, 1)
    a.jmp("rt:find.inner")
    a.label("rt:find.next")
    a.add_ri(R14, 1)
    a.jmp("rt:find.outer")
    a.label("rt:find.hit")
    a.mov_rr(RAX, R14); a.shl_ri(RAX, 3); a.ret()
    a.label("rt:find.zero")
    a.xor_rr(RAX, RAX); a.ret()
    a.label("rt:find.miss")
    a.mov_ri(RAX, -8)                  # tagged -1
    a.ret()

    a.label("rt:split")                 # rdi=tagged s, rsi=tagged sep -> list
    a.mov_rr(R12, RDI)                 # s (tagged)
    a.mov_rr(R13, RSI)                 # sep (tagged)
    a.mov_rr(R14, RSI); a.and_ri(R14, -8)
    a.mov_rm(R15, R14, 8)              # m = sep len
    a.cmp_ri(R15, 0)
    a.jcc(E, "rt:err_type")
    _push(a, R12, R13, R15)
    a.xor_rr(RDI, RDI)
    a.call("rt:make_list")
    _pop(a, R12, R13, R15)
    a.mov_rr(RBX, RAX)                 # result (tagged list)
    a.mov_rr(R8, R12); a.and_ri(R8, -8)
    a.mov_rm(R9, R8, 8)                # n
    a.mov_rm(R10, R8, 24)              # s data
    a.mov_rm(R11, R14, 24)             # sep data
    a.xor_rr(R14, R14)                 # start
    a.xor_rr(RDI, RDI)                 # scan cursor i
    a.label("rt:split.outer")
    a.mov_rr(RAX, R9); a.sub_rr(RAX, R15)
    a.cmp_rr(RDI, RAX)
    a.jcc(G, "rt:split.last")
    a.xor_rr(RCX, RCX)
    a.label("rt:split.inner")
    a.cmp_rr(RCX, R15)
    a.jcc(GE, "rt:split.emit")
    a.mov_rr(RDX, RDI); a.add_rr(RDX, RCX)
    a.movzx8_rs(RAX, R10, RDX)
    a.movzx8_rs(RSI, R11, RCX)
    a.cmp_rr(RAX, RSI)
    a.jcc(NE, "rt:split.next")
    a.add_ri(RCX, 1)
    a.jmp("rt:split.inner")
    a.label("rt:split.emit")
    _push(a, R12, R13, R15, RBX, R8, R9, R10, R11, R14, RDI)
    a.mov_rr(RDX, RDI)                 # end = i
    a.mov_rr(RDI, R12)                 # tagged s
    a.mov_rr(RSI, R14)                 # start
    a.call("rt:substr")
    a.mov_rr(RSI, RAX)
    _pop(a, R12, R13, R15, RBX, R8, R9, R10, R11, R14, RDI)
    _push(a, R12, R13, R15, R8, R9, R10, R11, R14, RDI)
    a.mov_rr(RDI, RBX)
    a.call("rt:list_push")
    _pop(a, R12, R13, R15, R8, R9, R10, R11, R14, RDI)
    a.mov_rr(RBX, RAX)                 # list_push may return a new list
    a.mov_rr(R14, RDI); a.add_rr(R14, R15)
    a.mov_rr(RDI, R14)
    a.jmp("rt:split.outer")
    a.label("rt:split.next")
    a.add_ri(RDI, 1)
    a.jmp("rt:split.outer")
    a.label("rt:split.last")
    _push(a, R12, R13, R15, RBX, R8, R9, R10, R11, R14, RDI)
    a.mov_rr(RDI, R12)
    a.mov_rr(RSI, R14)
    a.mov_rr(RDX, R9)                  # end = n
    a.call("rt:substr")
    a.mov_rr(RSI, RAX)
    _pop(a, R12, R13, R15, RBX, R8, R9, R10, R11, R14, RDI)
    a.mov_rr(RDI, RBX)
    a.call("rt:list_push")
    a.ret()

    # ------------------------------------------------------ glue: str helpers
    a.label("rt:startswith")            # rdi=tagged s, rsi=tagged pre -> bool
    a.call("rt:find")
    a.cmp_ri(RAX, 0)
    a.jcc(E, "rt:sw.true")
    a.mov_ri(RAX, FALSE); a.ret()
    a.label("rt:sw.true")
    a.mov_ri(RAX, TRUE); a.ret()

    a.label("rt:strip")                 # rdi=tagged s -> tagged s (trim ASCII ws)
    a.mov_rr(R8, RDI); a.and_ri(R8, -8)
    a.mov_rm(R9, R8, 8)                # n
    a.mov_rm(R10, R8, 24)              # data
    a.xor_rr(R11, R11)                 # start
    a.label("rt:strip.l")
    a.cmp_rr(R11, R9); a.jcc(GE, "rt:strip.r")
    a.movzx8_rs(RAX, R10, R11)
    a.mov_rr(RDI, RAX)
    a.call("rt:is_space")
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:strip.r")
    a.add_ri(R11, 1); a.jmp("rt:strip.l")
    a.label("rt:strip.r")
    a.mov_rr(R12, R9)                  # end
    a.label("rt:strip.rl")
    a.cmp_rr(R12, R11); a.jcc(LE, "rt:strip.done")
    a.mov_rr(RAX, R12); a.sub_ri(RAX, 1)
    a.movzx8_rs(RAX, R10, RAX)
    a.mov_rr(RDI, RAX)
    a.call("rt:is_space")
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:strip.done")
    a.sub_ri(R12, 1); a.jmp("rt:strip.rl")
    a.label("rt:strip.done")
    a.mov_rr(RDI, R8); a.or_ri(RDI, 1)
    a.mov_rr(RSI, R11)
    a.mov_rr(RDX, R12)
    a.jmp("rt:substr")

    a.label("rt:is_space")              # rdi=byte -> rax=0/1
    a.mov_rr(RAX, RDI)
    a.and_ri(RAX, 0xff)
    a.cmp_ri(RAX, 32); a.jcc(E, "rt:is_space.y")
    a.cmp_ri(RAX, 9);  a.jcc(E, "rt:is_space.y")
    a.cmp_ri(RAX, 10); a.jcc(E, "rt:is_space.y")
    a.cmp_ri(RAX, 13); a.jcc(E, "rt:is_space.y")
    a.xor_rr(RAX, RAX); a.ret()
    a.label("rt:is_space.y")
    a.mov_ri(RAX, 1); a.ret()

    a.label("rt:case")                  # rdi=tagged s, rsi=1 upper / 0 lower
    a.mov_rr(R8, RDI); a.and_ri(R8, -8)
    a.mov_rm(R9, R8, 8)
    a.mov_rm(R10, R8, 24)
    a.mov_rr(R12, RSI)
    _push(a, R9, R10, R12)
    a.mov_rr(RDI, R9)
    a.call("rt:str_alloc")
    _pop(a, R9, R10, R12)
    a.mov_rr(R11, RAX); a.and_ri(R11, -8)
    a.mov_rm(R13, R11, 24)
    a.xor_rr(R14, R14)
    a.label("rt:case.loop")
    a.cmp_rr(R14, R9); a.jcc(GE, "rt:case.done")
    a.movzx8_rs(RAX, R10, R14)
    a.cmp_ri(R12, 0)
    a.jcc(E, "rt:case.lower")
    a.cmp_ri(RAX, 97); a.jcc(L, "rt:case.put")
    a.cmp_ri(RAX, 122); a.jcc(G, "rt:case.put")
    a.sub_ri(RAX, 32); a.jmp("rt:case.put")
    a.label("rt:case.lower")
    a.cmp_ri(RAX, 65); a.jcc(L, "rt:case.put")
    a.cmp_ri(RAX, 90); a.jcc(G, "rt:case.put")
    a.add_ri(RAX, 32)
    a.label("rt:case.put")
    a.mov8_sr(R13, R14, RAX)
    a.add_ri(R14, 1); a.jmp("rt:case.loop")
    a.label("rt:case.done")
    a.mov_rr(RAX, R11); a.or_ri(RAX, 1); a.ret()

    a.label("rt:replace")               # rdi=s, rsi=old, rdx=new -> tagged str
    a.mov_rr(R15, RDI); a.and_ri(R15, -8)
    a.mov_rr(R14, RSI); a.and_ri(R14, -8)
    a.mov_rr(R13, RDX); a.and_ri(R13, -8)
    a.mov_rm(R8, R15, 8)               # n
    a.mov_rm(R9, R14, 8)               # m
    a.mov_rm(R10, R13, 8)              # k
    a.mov_rm(R15, R15, 24)             # s data
    a.mov_rm(RBX, R14, 24)             # old data
    a.mov_rm(R12, R13, 24)             # new data
    a.cmp_ri(R9, 0); a.jcc(E, "rt:err_type")
    a.xor_rr(R11, R11)                 # i
    a.xor_rr(RCX, RCX)                 # count
    a.label("rt:rep.p1o")
    a.mov_rr(RAX, R8); a.sub_rr(RAX, R9)
    a.cmp_rr(R11, RAX); a.jcc(G, "rt:rep.p1d")
    a.xor_rr(RDX, RDX)
    a.label("rt:rep.p1i")
    a.cmp_rr(RDX, R9); a.jcc(GE, "rt:rep.p1m")
    a.mov_rr(RSI, R11); a.add_rr(RSI, RDX)
    a.movzx8_rs(RAX, R15, RSI)
    a.movzx8_rs(RDI, RBX, RDX)
    a.cmp_rr(RAX, RDI); a.jcc(NE, "rt:rep.p1n")
    a.add_ri(RDX, 1); a.jmp("rt:rep.p1i")
    a.label("rt:rep.p1m")
    a.add_ri(RCX, 1); a.add_rr(R11, R9); a.jmp("rt:rep.p1o")
    a.label("rt:rep.p1n")
    a.add_ri(R11, 1); a.jmp("rt:rep.p1o")
    a.label("rt:rep.p1d")
    a.mov_rr(RAX, RCX)
    a.mov_rr(RDX, R10); a.sub_rr(RDX, R9)
    a.imul_rr(RAX, RDX); a.add_rr(RAX, R8)
    a.mov_rr(R14, RAX)                 # total
    _push(a, R8, R9, R10, R12, R13, R14, R15, RBX)
    a.mov_rr(RDI, R14)
    a.call("rt:str_alloc")
    _pop(a, R8, R9, R10, R12, R13, R14, R15, RBX)
    a.mov_rr(R14, RAX); a.and_ri(R14, -8)   # out object address
    a.mov_rm(R13, R14, 24)             # out data (overwrite R13)
    a.xor_rr(R11, R11)                 # i
    a.xor_rr(RCX, RCX)                 # o
    a.label("rt:rep.p2o")
    a.mov_rr(RAX, R8); a.sub_rr(RAX, R9)
    a.cmp_rr(R11, RAX); a.jcc(G, "rt:rep.tail")
    a.xor_rr(RDX, RDX)
    a.label("rt:rep.p2i")
    a.cmp_rr(RDX, R9); a.jcc(GE, "rt:rep.p2m")
    a.mov_rr(RSI, R11); a.add_rr(RSI, RDX)
    a.movzx8_rs(RAX, R15, RSI)
    a.movzx8_rs(RDI, RBX, RDX)
    a.cmp_rr(RAX, RDI); a.jcc(NE, "rt:rep.p2n")
    a.add_ri(RDX, 1); a.jmp("rt:rep.p2i")
    a.label("rt:rep.p2m")
    a.xor_rr(RSI, RSI)
    a.label("rt:rep.cp")
    a.cmp_rr(RSI, R10); a.jcc(GE, "rt:rep.cpd")
    a.movzx8_rs(RAX, R12, RSI)
    a.mov8_sr(R13, RCX, RAX)
    a.add_ri(RCX, 1); a.add_ri(RSI, 1); a.jmp("rt:rep.cp")
    a.label("rt:rep.cpd")
    a.add_rr(R11, R9); a.jmp("rt:rep.p2o")
    a.label("rt:rep.p2n")
    a.movzx8_rs(RAX, R15, R11)
    a.mov8_sr(R13, RCX, RAX)
    a.add_ri(RCX, 1); a.add_ri(R11, 1); a.jmp("rt:rep.p2o")
    a.label("rt:rep.tail")
    a.cmp_rr(R11, R8); a.jcc(GE, "rt:rep.done")
    a.movzx8_rs(RAX, R15, R11)
    a.mov8_sr(R13, RCX, RAX)
    a.add_ri(RCX, 1); a.add_ri(R11, 1); a.jmp("rt:rep.tail")
    a.label("rt:rep.done")
    a.mov_mr(R14, 8, RCX)
    a.mov_rr(RAX, R14); a.or_ri(RAX, 1); a.ret()

    a.label("rt:join")                  # rdi=tagged sep, rsi=tagged list -> str
    # Two passes: stringify elements into a temporary heap array, sum the
    # lengths, then allocate the result exactly once (arena-friendly).
    a.mov_rr(R12, RDI)                 # sep (tagged)
    a.mov_rr(R13, RSI)                 # list (tagged)
    a.mov_rr(R14, RSI); a.and_ri(R14, -8)
    a.mov_rm(R8, R14, 8)               # n
    a.mov_rm(R9, R14, 24)              # list data
    a.mov_rr(R15, R12); a.and_ri(R15, -8)
    a.mov_rm(R10, R15, 8)              # m = sep len
    a.mov_rm(R11, R15, 24)             # sep data
    a.add_ri(R8, 0)                    # n (kept)
    _push(a, R8, R9, R10, R11, R12, R13, R14, R15)
    a.mov_rr(RDI, R8); a.shl_ri(RDI, 3); a.add_ri(RDI, 7); a.and_ri(RDI, -8)
    a.call("rt:alloc")
    _pop(a, R8, R9, R10, R11, R12, R13, R14, R15)
    a.mov_rr(RBX, RAX)                 # temporary array (raw)
    a.xor_rr(R15, R15)                 # i
    a.xor_rr(RCX, RCX)                 # total
    a.label("rt:join.conv")
    a.cmp_rr(R15, R8); a.jcc(GE, "rt:join.convdone")
    _push(a, R8, R9, R10, R11, R12, R13, R14, R15, RBX, RCX)
    a.mov_rs(RDI, R9, R15, 8)
    a.call("rt:to_str")
    _pop(a, R8, R9, R10, R11, R12, R13, R14, R15, RBX, RCX)
    a.mov_sr(RBX, R15, RAX, 8)
    a.mov_rr(RDX, RAX); a.and_ri(RDX, -8)
    a.mov_rm(RAX, RDX, 8)
    a.add_rr(RCX, RAX)
    a.add_ri(R15, 1); a.jmp("rt:join.conv")
    a.label("rt:join.convdone")
    a.mov_rr(R9, RBX)                  # array of converted elements
    a.cmp_ri(R8, 0); a.jcc(E, "rt:join.total")
    a.mov_rr(RAX, R8); a.sub_ri(RAX, 1)
    a.imul_rr(RAX, R10)
    a.add_rr(RCX, RAX)
    a.label("rt:join.total")
    _push(a, R8, R9, R10, R11, RCX)
    a.mov_rr(RDI, RCX)
    a.call("rt:str_alloc")
    _pop(a, R8, R9, R10, R11, RCX)
    a.mov_rr(R14, RAX); a.and_ri(R14, -8)   # out object addr
    a.mov_rm(R13, R14, 24)             # out data
    a.xor_rr(R15, R15)                 # i
    a.xor_rr(RCX, RCX)                 # o
    a.label("rt:join.fill")
    a.cmp_rr(R15, R8); a.jcc(GE, "rt:join.filldone")
    a.cmp_ri(R15, 0); a.jcc(E, "rt:join.elem")
    a.xor_rr(RDX, RDX)
    a.label("rt:join.sep")
    a.cmp_rr(RDX, R10); a.jcc(GE, "rt:join.elem")
    a.movzx8_rs(RAX, R11, RDX)
    a.mov8_sr(R13, RCX, RAX)
    a.add_ri(RCX, 1); a.add_ri(RDX, 1); a.jmp("rt:join.sep")
    a.label("rt:join.elem")
    a.mov_rs(RAX, R9, R15, 8)
    a.mov_rr(R12, RAX); a.and_ri(R12, -8)
    a.mov_rm(RBX, R12, 8)              # elem len
    a.mov_rm(R14, R12, 24)             # elem data (reuse R14)
    a.xor_rr(RSI, RSI)
    a.label("rt:join.ecopy")
    a.cmp_rr(RSI, RBX); a.jcc(GE, "rt:join.edone")
    a.movzx8_rs(RAX, R14, RSI)
    a.mov8_sr(R13, RCX, RAX)
    a.add_ri(RCX, 1); a.add_ri(RSI, 1); a.jmp("rt:join.ecopy")
    a.label("rt:join.edone")
    a.add_ri(R15, 1); a.jmp("rt:join.fill")
    a.label("rt:join.filldone")
    # R14 was overwritten by elem data; recompute the out address from the
    # tagged object we saved on the stack at allocation time is unnecessary:
    # recover it from out data - OBJ_HDR.
    a.mov_rr(R14, R13); a.sub_ri(R14, OBJ_HDR)
    a.mov_mr(R14, 8, RCX)
    a.mov_rr(RAX, R14); a.or_ri(RAX, 1); a.ret()

    # ============================================================ glue: dict
    # Open-addressing hash table.  Data area = array of 16-byte slots
    # (key_tagged, val_tagged).  Empty = NONE(0x04), deleted = TOMB(0x0C).
    # Header: type=3, len=number of live keys, cap=data bytes (= slots*16),
    # data_ptr.  Slot count is always a power of two, load factor <= 3/4.
    a.label("rt:make_dict")             # rdi = slots (power of two) -> tagged dict
    a.mov_rr(R8, RDI)                  # slots
    a.mov_rr(R9, R8); a.shl_ri(R9, 4)  # data bytes
    _push(a, R8, R9)
    a.mov_ri(RDI, TYPE_DICT)
    a.mov_rr(RSI, R9)
    a.call("rt:new_obj")
    _pop(a, R8, R9)
    a.mov_rr(R10, RAX)
    a.and_ri(R10, -8)
    a.mov_rm(R11, R10, 24)
    a.xor_rr(R12, R12)
    a.label("rt:md.init")
    a.cmp_rr(R12, R8); a.jcc(GE, "rt:md.done")
    a.mov_rr(R13, R12); a.shl_ri(R13, 4); a.add_rr(R13, R11)
    a.mov_mi32(R13, 0, 4)              # NONE = empty slot
    a.add_ri(R12, 1); a.jmp("rt:md.init")
    a.label("rt:md.done")
    a.mov_rr(RAX, R10); a.or_ri(RAX, 1)
    a.ret()

    a.label("rt:hash")                  # rdi = tagged key -> rax = FNV-1a style
    a.mov_ri(RAX, 0xcbf29ce484222325)
    a.mov_rr(R8, RDI)
    a.and_ri(R8, 7)
    a.cmp_ri(R8, 1)
    a.jcc(NE, "rt:hash.scalar")
    a.mov_rr(R8, RDI); a.and_ri(R8, -8)
    a.mov_rm(R9, R8, 0)
    a.cmp_ri(R9, TYPE_STR)
    a.jcc(E, "rt:hash.str")
    a.jmp("rt:hash.scalar")
    a.label("rt:hash.str")
    a.mov_ri(R10, 0x100000001b3)
    a.mov_rr(R11, RDI); a.and_ri(R11, -8)
    a.mov_rm(R8, R11, 8)               # len
    a.mov_rm(R9, R11, 24)              # data
    a.xor_rr(R11, R11)
    a.label("rt:hash.loop")
    a.cmp_rr(R11, R8); a.jcc(GE, "rt:hash.done")
    a.movzx8_rs(RCX, R9, R11)
    a.xor_rr(RAX, RCX)
    a.imul_rr(RAX, R10)
    a.add_ri(R11, 1); a.jmp("rt:hash.loop")
    a.label("rt:hash.scalar")
    a.mov_ri(R10, 0x100000001b3)
    a.xor_rr(RAX, RDI)
    a.imul_rr(RAX, R10)
    a.mov_rr(RCX, RDI); a.shr_ri(RCX, 32)
    a.xor_rr(RAX, RCX)
    a.imul_rr(RAX, R10)
    a.label("rt:hash.done")
    a.mov_rr(RCX, RAX); a.shr_ri(RCX, 33)
    a.xor_rr(RAX, RCX)
    a.ret()

    a.label("rt:dict_slot")             # rdi = dict addr, rsi = key -> slot or -1
    a.mov_rr(R12, RDI)                 # dict addr
    a.mov_rr(R13, RSI)                 # key
    a.mov_rm(R8, R12, 16); a.shr_ri(R8, 4)   # slots
    a.mov_rm(R9, R12, 24)              # data
    _push(a, R12, R13, R8, R9)
    a.mov_rr(RDI, R13)
    a.call("rt:hash")
    _pop(a, R12, R13, R8, R9)
    a.sub_ri(R8, 1)
    a.and_rr(RAX, R8)                   # index = h & (slots-1)
    a.add_ri(R8, 1)
    a.mov_rr(R10, RAX)                  # probe index
    a.mov_ri(R15, -1)                   # unused, kept for state symmetry
    a.label("rt:ds.loop")
    a.mov_rr(R11, R10); a.shl_ri(R11, 4); a.add_rr(R11, R9)
    a.mov_rm(RAX, R11, 0)              # slot key
    a.cmp_ri(RAX, 4)                    # NONE => empty, stop
    a.jcc(E, "rt:ds.miss")
    a.cmp_ri(RAX, 12)                   # TOMB: skip but keep probing
    a.jcc(NE, "rt:ds.cmp")
    a.jmp("rt:ds.next")
    a.label("rt:ds.cmp")
    _push(a, R12, R13, R8, R9, R10, R11, R15)
    a.mov_rr(RDI, RAX)
    a.mov_rr(RSI, R13)
    a.call("rt:eq")
    _pop(a, R12, R13, R8, R9, R10, R11, R15)
    a.cmp_ri(RAX, TRUE); a.jcc(NE, "rt:ds.next")
    a.mov_rr(RAX, R10); a.ret()
    a.label("rt:ds.next")
    a.add_ri(R10, 1)
    a.mov_rr(RAX, R8); a.sub_ri(RAX, 1); a.and_rr(R10, RAX)
    a.jmp("rt:ds.loop")
    a.label("rt:ds.miss")
    a.mov_ri(RAX, -1); a.ret()

    a.label("rt:dict_lookup")           # rdi = dict addr, rsi = key -> value/NONE
    _push(a, RDI, RSI)
    a.call("rt:dict_slot")
    _pop(a, RDI, RSI)
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:dl.miss")
    a.mov_rr(R10, RAX); a.shl_ri(R10, 4)
    a.mov_rm(R11, RDI, 24); a.add_rr(R11, R10)
    a.mov_rm(RAX, R11, 8); a.ret()
    a.label("rt:dl.miss")
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:dict_get")           # rdi=tagged dict, rsi=key, rdx=default
    _push(a, RDI, RSI, RDX)
    a.and_ri(RDI, -8)
    a.call("rt:dict_lookup")
    _pop(a, RDI, RSI, RDX)
    a.cmp_ri(RAX, NONE); a.jcc(NE, "rt:dg.done")
    a.mov_rr(RAX, RDX)
    a.label("rt:dg.done")
    a.ret()

    # rt:dict_insert: rdi=dict addr, rsi=key, rdx=value -> tagged dict
    # (no rehash; caller guarantees a free slot)
    a.label("rt:dict_insert")
    a.mov_rr(R12, RDI)
    a.mov_rr(R13, RSI)
    a.mov_rr(R14, RDX)
    _push(a, R12, R13, R14)
    a.call("rt:dict_slot")
    _pop(a, R12, R13, R14)
    a.cmp_ri(RAX, 0); a.jcc(GE, "rt:di.update")
    a.mov_rm(R8, R12, 8)               # len
    a.add_ri(R8, 1)
    a.mov_mr(R12, 8, R8)
    # Probe from the same hash position dict_slot uses, otherwise the key
    # would be unreachable on lookup.
    _push(a, R12, R13, R14)
    a.mov_rr(RDI, R13)
    a.call("rt:hash")
    _pop(a, R12, R13, R14)
    a.mov_rm(R9, R12, 16); a.shr_ri(R9, 4)  # slots
    a.sub_ri(R9, 1)
    a.and_rr(RAX, R9)
    a.mov_rr(R8, RAX)                   # probe index
    a.mov_rm(R10, R12, 24)             # data
    a.label("rt:di.find")
    a.mov_rr(RCX, R8); a.shl_ri(RCX, 4); a.add_rr(RCX, R10)
    a.mov_rm(RAX, RCX, 0)
    a.cmp_ri(RAX, 4); a.jcc(E, "rt:di.write")
    a.cmp_ri(RAX, 12); a.jcc(E, "rt:di.write")
    a.add_ri(R8, 1)
    a.mov_rr(RAX, R9); a.and_rr(R8, RAX)
    a.jmp("rt:di.find")
    a.label("rt:di.write")
    a.mov_mr(RCX, 0, R13)
    a.mov_mr(RCX, 8, R14)
    a.mov_rr(RAX, R12); a.or_ri(RAX, 1); a.ret()
    a.label("rt:di.update")
    a.mov_rr(RCX, RAX); a.shl_ri(RCX, 4)
    a.mov_rm(R10, R12, 24); a.add_rr(R10, RCX)
    a.mov_mr(R10, 8, R14)
    a.mov_rr(RAX, R12); a.or_ri(RAX, 1); a.ret()

    a.label("rt:dict_set")              # rdi=tagged dict, rsi=key, rdx=value
    a.mov_rr(R12, RDI); a.and_ri(R12, -8)
    a.mov_rr(R13, RSI)
    a.mov_rr(R14, RDX)
    a.mov_rm(R8, R12, 8)               # len
    a.mov_rm(R9, R12, 16); a.shr_ri(R9, 4)  # slots
    a.mov_rr(R10, R9); a.shr_ri(R10, 1); a.add_rr(R10, R9); a.shr_ri(R10, 1)
    # R10 = slots*3/4; grow when len+1 > R10
    a.mov_rr(RAX, R8); a.add_ri(RAX, 1)
    a.cmp_rr(RAX, R10); a.jcc(LE, "rt:dset.nogrow")
    _push(a, R12, R13, R14)
    a.mov_rr(RDI, R9); a.shl_ri(RDI, 1)
    a.call("rt:make_dict")
    _pop(a, R12, R13, R14)
    a.mov_rr(R15, RAX); a.and_ri(R15, -8)   # new dict addr
    a.mov_rm(R8, R12, 16); a.shr_ri(R8, 4)  # old slots
    a.mov_rm(R9, R12, 24)              # old data
    a.xor_rr(R10, R10)
    a.label("rt:dset.rehash")
    a.cmp_rr(R10, R8); a.jcc(GE, "rt:dset.grown")
    a.mov_rr(R11, R10); a.shl_ri(R11, 4); a.add_rr(R11, R9)
    a.mov_rm(RAX, R11, 0)
    a.cmp_ri(RAX, 4); a.jcc(E, "rt:dset.rnext")
    a.cmp_ri(RAX, 12); a.jcc(E, "rt:dset.rnext")
    _push(a, R12, R13, R14, R15, R8, R9, R10, R11)
    a.mov_rr(RDI, R15)
    a.mov_rr(RSI, RAX)
    a.mov_rm(RDX, R11, 8)
    a.call("rt:dict_insert")
    _pop(a, R12, R13, R14, R15, R8, R9, R10, R11)
    a.label("rt:dset.rnext")
    a.add_ri(R10, 1); a.jmp("rt:dset.rehash")
    a.label("rt:dset.grown")
    a.mov_rr(R12, R15)
    a.label("rt:dset.nogrow")
    a.mov_rr(RDI, R12)
    a.mov_rr(RSI, R13)
    a.mov_rr(RDX, R14)
    a.jmp("rt:dict_insert")

    a.label("rt:dict_pop")              # rdi=tagged dict, rsi=key -> value/NONE
    a.mov_rr(R12, RDI); a.and_ri(R12, -8)
    _push(a, R12, RSI)
    a.mov_rr(RDI, R12)
    a.call("rt:dict_slot")
    _pop(a, R12, RSI)
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:dp.miss")
    a.mov_rr(R10, RAX); a.shl_ri(R10, 4)
    a.mov_rm(R11, R12, 24); a.add_rr(R11, R10)
    a.mov_rm(R8, R11, 8)               # old value
    a.mov_mi32(R11, 0, 12)             # TOMB
    a.mov_rm(R9, R12, 8); a.sub_ri(R9, 1); a.mov_mr(R12, 8, R9)
    a.mov_rr(RAX, R8); a.ret()
    a.label("rt:dp.miss")
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:dict_keys")             # rdi=tagged dict -> list of keys
    a.mov_rr(R12, RDI); a.and_ri(R12, -8)
    a.mov_rm(R8, R12, 8)               # number of live keys
    a.mov_rm(R9, R12, 16); a.shr_ri(R9, 4)   # slots
    _push(a, R12, R8, R9)
    a.mov_rr(RDI, R8)
    a.call("rt:make_list")
    _pop(a, R12, R8, R9)
    a.mov_rr(R13, RAX); a.and_ri(R13, -8)
    a.mov_rm(R14, R12, 24)             # dict data
    a.mov_rm(R15, R13, 24)             # list data
    a.xor_rr(R10, R10)                 # scan slot index
    a.xor_rr(R11, R11)                 # output index
    a.label("rt:dk.loop")
    a.cmp_rr(R10, R9); a.jcc(GE, "rt:dk.done")
    a.mov_rr(RAX, R10); a.shl_ri(RAX, 4); a.add_rr(RAX, R14)
    a.mov_rm(RCX, RAX, 0)
    a.cmp_ri(RCX, 4); a.jcc(E, "rt:dk.next")
    a.cmp_ri(RCX, 12); a.jcc(E, "rt:dk.next")
    a.mov_sr(R15, R11, RCX, 8)
    a.add_ri(R11, 1)
    a.label("rt:dk.next")
    a.add_ri(R10, 1); a.jmp("rt:dk.loop")
    a.label("rt:dk.done")
    a.mov_mr(R13, 8, R11)
    a.mov_rr(RAX, R13); a.or_ri(RAX, 1); a.ret()

    # ==================================================== glue: OS interface
    a.label("rt:do_exit")               # rdi = tagged int -> never returns
    a.mov_rr(RAX, RDI); a.sar_ri(RAX, 3)
    a.mov_rr(RDI, RAX)
    a.mov_ri(RAX, 60)
    a.syscall()

    a.label("rt:args")                  # -> list of argv strings
    if WIN:
        # Windows has no argv/envp on the entry stack: parse GetCommandLineA.
        a.jmp("rt:win_args")
    else:
        load_global(a, R12, "d:argc")
        load_global(a, R13, "d:argv")
        _push(a, R12, R13)
        a.mov_rr(RDI, R12)
        a.call("rt:make_list")
        _pop(a, R12, R13)
        a.mov_rr(R14, RAX); a.and_ri(R14, -8)
        a.mov_mr(R14, 8, R12)
        a.mov_rm(R15, R14, 24)
        a.xor_rr(R8, R8)
        a.label("rt:args.loop")
        a.cmp_rr(R8, R12); a.jcc(GE, "rt:args.done")
        _push(a, R12, R13, R14, R15, R8)
        a.mov_rs(RDI, R13, R8, 8)
        a.call("rt:cstr_to_str")
        _pop(a, R12, R13, R14, R15, R8)
        a.mov_sr(R15, R8, RAX, 8)
        a.add_ri(R8, 1); a.jmp("rt:args.loop")
        a.label("rt:args.done")
        a.mov_rr(RAX, R14); a.or_ri(RAX, 1); a.ret()

    a.label("rt:getenv")                # rdi=tagged name -> str or None
    if WIN:
        a.jmp("rt:win_getenv")
    else:
        a.call("rt:to_cstr")
        a.mov_rr(R12, RAX)                 # name cstr
        _push(a, R12)
        a.mov_rr(RDI, R12)
        a.call("rt:cstrlen")
        _pop(a, R12)
        a.mov_rr(R14, RAX)                 # nlen
        a.mov_ri_label(R13, "d:envp")
        a.mov_rm(R13, R13, 0)
        a.xor_rr(R8, R8)
        a.label("rt:env.outer")
        a.mov_rs(R15, R13, R8, 8)
        a.cmp_ri(R15, 0); a.jcc(E, "rt:env.miss")
        a.xor_rr(R9, R9)
        a.label("rt:env.inner")
        a.cmp_rr(R9, R14); a.jcc(GE, "rt:env.eq")
        a.movzx8_rs(RAX, R12, R9)
        a.movzx8_rs(RCX, R15, R9)
        a.cmp_rr(RAX, RCX); a.jcc(NE, "rt:env.next")
        a.add_ri(R9, 1); a.jmp("rt:env.inner")
        a.label("rt:env.eq")
        a.movzx8_rs(RAX, R15, R14)
        a.cmp_ri(RAX, 61); a.jcc(NE, "rt:env.next")
        a.mov_rr(RDI, R15); a.add_rr(RDI, R14); a.add_ri(RDI, 1)
        a.call("rt:cstr_to_str")
        a.ret()
        a.label("rt:env.next")
        a.add_ri(R8, 1); a.jmp("rt:env.outer")
        a.label("rt:env.miss")
        a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:read_file")             # rdi=tagged path -> str or None
    _push(a, RDI)
    a.call("rt:to_cstr")
    a.mov_rr(R13, RAX)                 # path cstr
    a.mov_ri(RAX, 2)                   # SYS_open
    a.mov_rr(RDI, R13)
    a.xor_rr(RSI, RSI)
    a.xor_rr(RDX, RDX)
    a.syscall()
    a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:rf.fail")
    a.mov_rr(R14, RAX)                 # fd
    a.mov_ri(RAX, 8); a.mov_rr(RDI, R14); a.xor_rr(RSI, RSI)
    a.mov_ri(RDX, 2); a.syscall()      # lseek(fd, 0, SEEK_END)
    a.mov_rr(R15, RAX)                 # size
    a.mov_ri(RAX, 8); a.mov_rr(RDI, R14); a.xor_rr(RSI, RSI)
    a.xor_rr(RDX, RDX); a.syscall()
    _push(a, R14, R15)
    a.mov_rr(RDI, R15)
    a.call("rt:str_alloc")
    _pop(a, R14, R15)
    a.mov_rr(RBX, RAX); a.and_ri(RBX, -8)
    a.mov_rm(R11, RBX, 24)
    a.mov_ri(RAX, 0); a.mov_rr(RDI, R14)
    a.mov_rr(RSI, R11); a.mov_rr(RDX, R15)
    a.syscall()
    a.mov_rr(R9, RAX)                   # bytes read
    a.mov_ri(RAX, 3); a.mov_rr(RDI, R14); a.syscall()
    a.mov_mr(RBX, 8, R9)
    a.cmp_ri(R9, 0); a.jcc(L, "rt:rf.fail")
    a.pop_r(RDI)                       # discard saved tagged path
    a.mov_rr(RAX, RBX); a.or_ri(RAX, 1); a.ret()
    a.label("rt:rf.fail")
    a.add_ri(RSP, 8)                   # discard saved tagged path
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:write_file")            # rdi=path, rsi=content, rdx=append
    a.mov_rr(R14, RDX)                 # append flag
    _push(a, RSI, R14)
    a.call("rt:to_cstr")                # rdi = path
    a.mov_rr(R12, RAX)
    _pop(a, RSI, R14)
    a.mov_rr(RBX, RSI); a.and_ri(RBX, -8)
    a.mov_rm(R13, RBX, 8)
    a.mov_rm(R15, RBX, 24)
    a.mov_ri(R8, 577)                  # O_WRONLY|O_CREAT|O_TRUNC
    a.mov_ri(R9, 1089)                 # O_WRONLY|O_CREAT|O_APPEND
    a.test_rr(R14, R14)
    a.cmovcc_rr(NE, R8, R9)
    a.mov_ri(RAX, 2); a.mov_rr(RDI, R12)
    a.mov_rr(RSI, R8); a.mov_ri(RDX, 438)
    a.syscall()
    a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:wf.fail")
    a.mov_rr(R14, RAX)
    a.mov_ri(RAX, 1); a.mov_rr(RDI, R14)
    a.mov_rr(RSI, R15); a.mov_rr(RDX, R13)
    a.syscall()
    a.mov_rr(R12, RAX)
    a.mov_ri(RAX, 3); a.mov_rr(RDI, R14); a.syscall()
    a.cmp_ri(R12, 0); a.jcc(L, "rt:wf.fail")
    a.mov_rr(RAX, R12); a.shl_ri(RAX, 3); a.ret()
    a.label("rt:wf.fail")
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:exists")                # rdi=tagged path -> bool
    a.call("rt:to_cstr")
    a.mov_rr(RDI, RAX)
    a.mov_ri(RAX, 2); a.xor_rr(RSI, RSI); a.xor_rr(RDX, RDX)
    a.syscall()
    a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:ex.no")
    a.mov_rr(RDI, RAX)
    a.mov_ri(RAX, 3); a.syscall()
    a.mov_ri(RAX, TRUE); a.ret()
    a.label("rt:ex.no")
    a.mov_ri(RAX, FALSE); a.ret()

    # -------------------------------------------------------------- run(cmd)
    a.label("rt:run")                   # rdi=tagged cmd -> dict{"out","code"}
    if WIN:
        # CreateProcessA(cmd.exe /c <cmd>) with a stdout/stderr pipe: winrt.py.
        a.jmp("rt:win_run")
    else:
        a.call("rt:to_cstr")
        a.mov_rr(R12, RAX)                 # cmd cstr
        a.mov_ri(RDI, 32)
        a.call("rt:alloc")
        a.mov_rr(R13, RAX)                 # argv array
        a.mov_ri_label(RAX, "d:c_sh");     a.mov_mr(R13, 0, RAX)
        a.mov_ri_label(RAX, "d:c_dashc");  a.mov_mr(R13, 8, RAX)
        a.mov_mr(R13, 16, R12)
        a.mov_mi32(R13, 24, 0)
        a.mov_ri_label(RDI, "d:pipefd")
        a.mov_ri(RAX, 22)                  # SYS_pipe
        a.syscall()
        a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:run.fail")
        a.mov_ri(RAX, 57)                  # SYS_fork
        a.syscall()
        a.cmp_ri(RAX, 0); a.jcc(E, "rt:run.child")
        a.mov_rr(R14, RAX)                 # pid
        a.mov_ri_label(R15, "d:pipefd")
        a.mov_rm(RDI, R15, 0); a.shr_ri(RDI, 32)
        a.mov_ri(RAX, 3); a.syscall()      # close write end
        a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1)
        store_global(a, "d:scratch", RAX)
        a.label("rt:run.read")
        a.mov_rm(RDI, R15, 0); a.shl_ri(RDI, 32); a.shr_ri(RDI, 32)
        a.mov_ri_label(RSI, "d:iobuf")
        a.mov_ri(RDX, IOBUF_SIZE)
        a.mov_ri(RAX, 0)
        a.syscall()
        a.mov_rr(R8, RAX)
        a.cmp_ri(R8, 0); a.jcc(LE, "rt:run.readdone")
        _push(a, R12, R13, R14, R15, R8)
        a.mov_ri_label(RDI, "d:iobuf")
        a.mov_rr(RSI, R8)
        a.call("rt:str_from_buf")
        a.mov_rr(RSI, RAX)
        a.mov_ri_label(RDI, "d:scratch")
        a.call("rt:acc_cat_own")
        _pop(a, R12, R13, R14, R15, R8)
        a.jmp("rt:run.read")
        a.label("rt:run.readdone")
        a.mov_rm(RDI, R15, 0); a.shl_ri(RDI, 32); a.shr_ri(RDI, 32)
        a.mov_ri(RAX, 3); a.syscall()
        a.mov_ri(RAX, 61)                  # SYS_wait4
        a.mov_rr(RDI, R14)
        a.mov_ri_label(RSI, "d:wstatus")
        a.xor_rr(RDX, RDX); a.xor_rr(R10, R10)
        a.syscall()
        load_global(a, RAX, "d:wstatus")
        a.shr_ri(RAX, 8); a.and_ri(RAX, 255); a.shl_ri(RAX, 3)
        store_global(a, "d:run_code", RAX)
        a.jmp("rt:run.build")
    a.label("rt:run.fail")
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1)
    store_global(a, "d:scratch", RAX)
    a.mov_ri(RAX, -8)                  # tagged -1
    store_global(a, "d:run_code", RAX)
    a.jmp("rt:run.build")
    if not WIN:
        a.label("rt:run.child")
        a.mov_ri_label(R15, "d:pipefd")
        a.mov_rm(RDI, R15, 0); a.shl_ri(RDI, 32); a.shr_ri(RDI, 32)
        a.mov_ri(RAX, 3); a.syscall()      # close read end
        a.mov_rm(RDI, R15, 0); a.shr_ri(RDI, 32)
        a.mov_ri(RSI, 1); a.mov_ri(RAX, 33); a.syscall()   # dup2(write,1)
        a.mov_rm(RDI, R15, 0); a.shr_ri(RDI, 32)
        a.mov_ri(RAX, 3); a.syscall()
        a.mov_ri_label(RDI, "d:c_binsh")
        a.mov_rr(RSI, R13)
        load_global(a, RDX, "d:envp")
        a.mov_ri(RAX, 59); a.syscall()     # SYS_execve
        a.mov_ri(RAX, 60); a.mov_ri(RDI, 127); a.syscall()
    a.label("rt:run.build")
    a.mov_ri(RDI, 4)
    a.call("rt:make_dict")
    a.mov_rr(RDI, RAX)
    a.mov_ri_label(RSI, "d:obj_out"); a.or_ri(RSI, 1)
    load_global(a, RDX, "d:scratch")
    a.call("rt:dict_set")
    a.mov_rr(RDI, RAX)
    a.mov_ri_label(RSI, "d:obj_code"); a.or_ri(RSI, 1)
    load_global(a, RDX, "d:run_code")
    a.call("rt:dict_set")
    a.ret()

    # ==================================================== glue: item assign
    a.label("rt:item_set")              # rdi=tagged obj, rsi=key/idx, rdx=value
    a.mov_rr(RAX, RDI); a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 1); a.jcc(NE, "rt:err_type")
    a.mov_rr(RBX, RDI); a.and_ri(RBX, -8)
    a.mov_rm(RAX, RBX, 0)
    a.cmp_ri(RAX, TYPE_DICT)
    a.jcc(NE, "rt:is.list")
    a.jmp("rt:dict_set")                # rdi/rsi/rdx already correct
    a.label("rt:is.list")
    a.cmp_ri(RAX, TYPE_LIST); a.jcc(NE, "rt:err_type")
    a.mov_rr(RAX, RSI); a.and_ri(RAX, 7)
    a.cmp_ri(RAX, 0); a.jcc(NE, "rt:err_type")
    a.mov_rr(R8, RSI); a.sar_ri(R8, 3)
    a.mov_rm(R9, RBX, 8)               # len
    a.cmp_ri(R8, 0); a.jcc(GE, "rt:is.chk")
    a.add_rr(R8, R9)
    a.label("rt:is.chk")
    a.cmp_ri(R8, 0); a.jcc(L, "rt:err_index")
    a.cmp_rr(R8, R9); a.jcc(GE, "rt:err_index")
    a.mov_rm(R10, RBX, 24)
    a.mov_sr(R10, R8, RDX, 8)
    a.mov_rr(RAX, RDI); a.ret()

    # ==================================================== glue: more OS
    a.label("rt:stdin")                 # -> tagged str (reads fd 0 to EOF)
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1)
    store_global(a, "d:resp", RAX)
    a.label("rt:stdin.loop")
    a.mov_ri_label(RSI, "d:iobuf")
    a.mov_ri(RDX, IOBUF_SIZE)
    a.mov_ri(RAX, 0); a.xor_rr(RDI, RDI)
    a.syscall()
    a.mov_rr(R8, RAX)
    a.cmp_ri(R8, 0); a.jcc(LE, "rt:stdin.done")
    _push(a, R8)
    a.mov_ri_label(RDI, "d:iobuf")
    a.mov_rr(RSI, R8)
    a.call("rt:str_from_buf")
    a.mov_rr(RSI, RAX)
    a.mov_ri_label(RDI, "d:resp")
    a.call("rt:acc_cat_own")
    _pop(a, R8)
    a.jmp("rt:stdin.loop")
    a.label("rt:stdin.done")
    load_global(a, RAX, "d:resp")
    a.ret()

    a.label("rt:time")                  # -> tagged seconds (CLOCK_REALTIME)
    a.mov_ri_label(RSI, "d:timespec")
    a.mov_ri(RAX, 228)                 # SYS_clock_gettime
    a.xor_rr(RDI, RDI)
    a.syscall()
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:tm.fail")
    a.mov_ri_label(RSI, "d:timespec")
    a.mov_rm(RAX, RSI, 0)
    a.shl_ri(RAX, 3); a.ret()
    a.label("rt:tm.fail")
    a.mov_ri(RAX, -8); a.ret()         # tagged -1

    a.label("rt:sleep")                 # rdi = tagged milliseconds
    a.mov_rr(RAX, RDI); a.sar_ri(RAX, 3)
    a.mov_ri(R8, 1000)
    a.cqo()
    a.idiv_r(R8)                       # rax=sec, rdx=remainder ms
    a.mov_ri(R9, 1000000)
    a.imul_rr(RDX, R9)
    a.mov_ri_label(RSI, "d:timespec")
    a.mov_mr(RSI, 0, RAX)
    a.mov_mr(RSI, 8, RDX)
    a.mov_ri(RAX, 35)                  # SYS_nanosleep
    a.mov_rr(RDI, RSI)
    a.xor_rr(RSI, RSI)
    a.syscall()
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:getcwd")                # -> tagged str
    a.mov_ri_label(RDI, "d:cwdbuf")
    a.mov_ri(RSI, 4096)
    a.mov_ri(RAX, 79)                  # SYS_getcwd
    a.syscall()
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:cw.fail")
    a.mov_ri_label(RDI, "d:cwdbuf")
    a.jmp("rt:cstr_to_str")
    a.label("rt:cw.fail")
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:listdir")               # rdi=tagged path -> list of names
    _push(a, RDI)
    a.call("rt:to_cstr")
    a.mov_rr(R12, RAX)                 # path cstr
    a.mov_ri(RAX, 2); a.mov_rr(RDI, R12)
    a.mov_ri(RSI, 65536)               # O_RDONLY | O_DIRECTORY
    a.xor_rr(RDX, RDX)
    a.syscall()
    a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:ld.fail")
    a.mov_rr(R13, RAX)                 # fd
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1)
    store_global(a, "d:resp", RAX)
    a.label("rt:ld.read")
    a.mov_ri(RAX, 217)                 # SYS_getdents64
    a.mov_rr(RDI, R13)
    a.mov_ri_label(RSI, "d:dentsbuf")
    a.mov_ri(RDX, 4096)
    a.syscall()
    a.mov_rr(R14, RAX)
    a.cmp_ri(R14, 0); a.jcc(LE, "rt:ld.close")
    a.mov_ri_label(R15, "d:dentsbuf")
    a.xor_rr(R8, R8)                   # offset
    a.label("rt:ld.loop")
    a.cmp_rr(R8, R14); a.jcc(GE, "rt:ld.read")
    a.mov_rr(R9, R8); a.add_rr(R9, R15)
    a.movzx8_rm(RAX, R9, 16)          # reclen low
    a.movzx8_rm(RCX, R9, 17)          # reclen high
    a.shl_ri(RCX, 8); a.or_rr(RAX, RCX)
    a.mov_rr(R10, RAX)                 # reclen
    a.movzx8_rm(R11, R9, 19)          # name[0]
    a.movzx8_rm(R12, R9, 20)          # name[1]
    a.movzx8_rm(RCX, R9, 21)          # name[2]
    a.cmp_ri(R11, 46); a.jcc(NE, "rt:ld.add")
    a.cmp_ri(R12, 0); a.jcc(E, "rt:ld.next")
    a.cmp_ri(R12, 46); a.jcc(NE, "rt:ld.add")
    a.cmp_ri(RCX, 0); a.jcc(E, "rt:ld.next")
    a.label("rt:ld.add")
    _push(a, R13, R14, R15, R8, R9, R10)
    a.mov_rr(RDI, R9); a.add_ri(RDI, 19)
    a.call("rt:cstr_to_str")
    a.mov_rr(RSI, RAX)                  # element (fresh internal string)
    a.mov_ri_label(RDI, "d:resp")
    a.call("rt:acc_push")
    _pop(a, R13, R14, R15, R8, R9, R10)
    a.label("rt:ld.next")
    a.add_rr(R8, R10)
    a.jmp("rt:ld.loop")
    a.label("rt:ld.close")
    a.mov_ri(RAX, 3); a.mov_rr(RDI, R13); a.syscall()
    a.add_ri(RSP, 8)                   # saved tagged path
    load_global(a, RAX, "d:resp")
    a.ret()
    a.label("rt:ld.fail")
    a.add_ri(RSP, 8)
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:remove")                # rdi=tagged path -> bool
    a.call("rt:to_cstr")
    a.mov_rr(RDI, RAX)
    a.mov_ri(RAX, 87)                  # SYS_unlink
    a.syscall()
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:bool.no")
    a.jmp("rt:bool.yes")
    a.label("rt:mkdir")                 # rdi=tagged path -> bool
    a.call("rt:to_cstr")
    a.mov_rr(RDI, RAX)
    a.mov_ri(RSI, 511)
    a.mov_ri(RAX, 83)                  # SYS_mkdir
    a.syscall()
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:bool.no")
    a.jmp("rt:bool.yes")
    a.label("rt:rename")                # rdi=from, rsi=to -> bool
    _push(a, RSI)
    a.call("rt:to_cstr")
    a.mov_rr(R12, RAX)
    _pop(a, RSI)
    _push(a, R12)
    a.mov_rr(RDI, RSI)
    a.call("rt:to_cstr")
    a.mov_rr(R13, RAX)
    _pop(a, R12)
    a.mov_rr(RDI, R12); a.mov_rr(RSI, R13)
    a.mov_ri(RAX, 82)                  # SYS_rename
    a.syscall()
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:bool.no")
    a.jmp("rt:bool.yes")
    a.label("rt:bool.yes")
    a.mov_ri(RAX, TRUE); a.ret()
    a.label("rt:bool.no")
    a.mov_ri(RAX, FALSE); a.ret()

    # ==================================================== glue: networking
    # rt:parse_ip_raw: rdi=char*, rsi=len -> rax=ipval (4 bytes, network
    # order when stored little-endian) or -1.  Also fills d:ipval.
    a.label("rt:parse_ip_raw")
    a.mov_rr(R8, RDI)
    a.mov_rr(R9, RSI)
    a.mov_ri_label(R13, "d:ipval")
    a.mov_ri(R15, 10)
    a.xor_rr(R10, R10)                 # index
    a.xor_rr(R11, R11)                 # accumulator
    a.xor_rr(R12, R12)                 # parts
    a.label("rt:pip.loop")
    a.cmp_rr(R10, R9); a.jcc(NE, "rt:pip.byte")
    a.jmp("rt:pip.part")
    a.label("rt:pip.byte")
    a.movzx8_rs(R14, R8, R10)
    a.cmp_ri(R14, 46); a.jcc(E, "rt:pip.part")
    a.cmp_ri(R14, 48); a.jcc(L, "rt:pip.fail")
    a.cmp_ri(R14, 57); a.jcc(G, "rt:pip.fail")
    a.imul_rr(R11, R15)
    a.sub_ri(R14, 48); a.add_rr(R11, R14)
    a.add_ri(R10, 1); a.jmp("rt:pip.loop")
    a.label("rt:pip.part")
    a.cmp_ri(R11, 255); a.jcc(G, "rt:pip.fail")
    a.cmp_ri(R12, 4); a.jcc(GE, "rt:pip.fail")
    a.mov8_sr(R13, R12, R11)
    a.add_ri(R12, 1)
    a.xor_rr(R11, R11)
    a.cmp_rr(R10, R9); a.jcc(GE, "rt:pip.finish")
    a.add_ri(R10, 1); a.jmp("rt:pip.loop")
    a.label("rt:pip.finish")
    a.cmp_ri(R12, 4); a.jcc(NE, "rt:pip.fail")
    a.mov_rm(RAX, R13, 0)
    a.ret()
    a.label("rt:pip.fail")
    a.mov_ri(RAX, -1); a.ret()

    a.label("rt:parse_ip")             # rdi=tagged str -> ipval or -1
    a.mov_rr(R8, RDI); a.and_ri(R8, -8)
    a.mov_rm(RSI, R8, 8)
    a.mov_rm(RDI, R8, 24)
    a.jmp("rt:parse_ip_raw")

    # rt:set_sockaddr: rdi=ipval, rsi=tagged port -> rax = d:sockaddr addr
    a.label("rt:set_sockaddr")
    a.mov_rr(R12, RDI)
    a.mov_rr(R13, RSI); a.sar_ri(R13, 3)
    a.mov_ri_label(R14, "d:sockaddr")
    a.mov_ri_label(R15, "d:ipval")
    a.mov_mr(R15, 0, R12)
    a.mov_rm(RAX, R15, 0)             # low 4 = ip, high 4 = 0
    a.mov_mr(R14, 4, RAX)
    a.mov_rr(RAX, R13); a.shr_ri(RAX, 8); a.movzx8_rr(RAX, RAX)
    a.mov_rr(RCX, R13); a.movzx8_rr(RCX, RCX)
    a.mov_ri(RDX, 2)
    a.mov8_mr(R14, 0, RDX)
    a.mov_ri(RDX, 0)
    a.mov8_mr(R14, 1, RDX)
    a.mov8_mr(R14, 2, RAX)
    a.mov8_mr(R14, 3, RCX)
    a.mov_rr(RAX, R14); a.ret()

    # rt:resolv_ns: read /etc/resolv.conf for the first nameserver IP
    a.label("rt:resolv_ns")
    a.mov_ri_label(RDI, "d:c_resolv")
    a.mov_ri(RAX, 2); a.xor_rr(RSI, RSI); a.xor_rr(RDX, RDX)
    a.syscall()
    a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:rns.dflt")
    a.mov_rr(R12, RAX)
    a.mov_ri_label(RSI, "d:resbuf")
    a.mov_ri(RDX, 4096)
    a.mov_ri(RAX, 0); a.mov_rr(RDI, R12)
    a.syscall()
    a.mov_rr(R14, RAX)                 # bytes read
    a.mov_ri(RAX, 3); a.mov_rr(RDI, R12); a.syscall()
    a.cmp_ri(R14, 0); a.jcc(LE, "rt:rns.dflt")
    a.mov_ri_label(R8, "d:resbuf")
    a.xor_rr(R9, R9)                   # scan
    a.label("rt:rns.scan")
    a.mov_rr(RAX, R9); a.add_ri(RAX, 10)
    a.cmp_rr(RAX, R14); a.jcc(G, "rt:rns.dflt")
    a.movzx8_rs(RAX, R8, R9)
    a.cmp_ri(RAX, 110); a.jcc(NE, "rt:rns.next")   # 'n'
    a.mov_rr(RAX, R9); a.add_ri(RAX, 1); a.movzx8_rs(RAX, R8, RAX)
    a.cmp_ri(RAX, 97); a.jcc(NE, "rt:rns.next")    # 'a'
    a.mov_rr(RAX, R9); a.add_ri(RAX, 2); a.movzx8_rs(RAX, R8, RAX)
    a.cmp_ri(RAX, 109); a.jcc(NE, "rt:rns.next")   # 'm'
    a.mov_rr(RAX, R9); a.add_ri(RAX, 3); a.movzx8_rs(RAX, R8, RAX)
    a.cmp_ri(RAX, 101); a.jcc(NE, "rt:rns.next")   # 'e'
    a.mov_rr(RAX, R9); a.add_ri(RAX, 9); a.movzx8_rs(RAX, R8, RAX)
    a.cmp_ri(RAX, 114); a.jcc(NE, "rt:rns.next")   # 'r'
    a.mov_rr(R10, R9); a.add_ri(R10, 10)
    a.label("rt:rns.ws")
    a.cmp_rr(R10, R14); a.jcc(GE, "rt:rns.dflt")
    a.movzx8_rs(RAX, R8, R10)
    a.cmp_ri(RAX, 32); a.jcc(NE, "rt:rns.have")
    a.add_ri(R10, 1); a.jmp("rt:rns.ws")
    a.label("rt:rns.have")
    a.mov_rr(R11, R10)
    a.label("rt:rns.end")
    a.cmp_rr(R11, R14); a.jcc(GE, "rt:rns.parse")
    a.movzx8_rs(RAX, R8, R11)
    a.cmp_ri(RAX, 10); a.jcc(E, "rt:rns.parse")
    a.cmp_ri(RAX, 13); a.jcc(E, "rt:rns.parse")
    a.cmp_ri(RAX, 32); a.jcc(E, "rt:rns.parse")
    a.add_ri(R11, 1); a.jmp("rt:rns.end")
    a.label("rt:rns.parse")
    a.mov_rr(R12, R8); a.add_rr(R12, R10)
    a.mov_rr(R13, R11); a.sub_rr(R13, R10)
    _push(a, R8, R9, R10, R11, R12, R13, R14)
    a.mov_rr(RDI, R12); a.mov_rr(RSI, R13)
    a.call("rt:parse_ip_raw")
    _pop(a, R8, R9, R10, R11, R12, R13, R14)
    a.cmp_ri(RAX, -1); a.jcc(NE, "rt:rns.done")
    a.label("rt:rns.next")
    a.add_ri(R9, 1); a.jmp("rt:rns.scan")
    a.label("rt:rns.dflt")
    a.mov_ri(RAX, 0x3500007f)          # 127.0.0.53
    a.label("rt:rns.done")
    a.ret()

    # rt:dns_build: rdi=tagged host -> rax=query length, bytes in d:dnsbuf
    a.label("rt:dns_build")
    a.mov_rr(R8, RDI); a.and_ri(R8, -8)
    a.mov_rm(R9, R8, 8)                # len
    a.mov_rm(R10, R8, 24)              # data
    a.mov_ri_label(R14, "d:dnsbuf")
    a.mov_mi32(R14, 0, 0)
    a.mov_mi32(R14, 4, 0)
    a.mov_mi32(R14, 8, 0)
    a.mov_ri(RCX, 0x12); a.mov8_mr(R14, 0, RCX)
    a.mov_ri(RCX, 0x34); a.mov8_mr(R14, 1, RCX)
    a.mov_ri(RCX, 0x01); a.mov8_mr(R14, 2, RCX)
    a.mov_ri(RCX, 0x01); a.mov8_mr(R14, 5, RCX)   # QDCOUNT=1
    a.xor_rr(R11, R11)                 # input index
    a.mov_ri(R13, 12)                  # output pos
    a.label("rt:dnsb.label")
    a.mov_rr(R15, R13)                 # reserve length byte
    a.add_ri(R13, 1)
    a.xor_rr(R12, R12)                 # label length
    a.label("rt:dnsb.inner")
    a.cmp_rr(R11, R9); a.jcc(GE, "rt:dnsb.endlabel")
    a.movzx8_rs(RCX, R10, R11)
    a.cmp_ri(RCX, 46); a.jcc(E, "rt:dnsb.dot")
    a.mov8_sr(R14, R13, RCX)
    a.add_ri(R13, 1); a.add_ri(R12, 1); a.add_ri(R11, 1)
    a.jmp("rt:dnsb.inner")
    a.label("rt:dnsb.dot")
    a.add_ri(R11, 1)
    a.label("rt:dnsb.endlabel")
    a.mov8_sr(R14, R15, R12)
    a.cmp_rr(R11, R9); a.jcc(GE, "rt:dnsb.qdone")
    a.jmp("rt:dnsb.label")
    a.label("rt:dnsb.qdone")
    a.mov_ri(RCX, 0); a.mov8_sr(R14, R13, RCX); a.add_ri(R13, 1)  # end QNAME
    a.mov8_sr(R14, R13, RCX); a.add_ri(R13, 1)                      # QTYPE hi
    a.mov_ri(RCX, 1); a.mov8_sr(R14, R13, RCX); a.add_ri(R13, 1)  # QTYPE A
    a.mov_ri(RCX, 0); a.mov8_sr(R14, R13, RCX); a.add_ri(R13, 1)
    a.mov_ri(RCX, 1); a.mov8_sr(R14, R13, RCX); a.add_ri(R13, 1)  # QCLASS IN
    a.mov_rr(RAX, R13); a.ret()

    # rt:dns_parse: rdi=buf, rsi=n -> ipval or -1
    a.label("rt:dns_parse")
    a.mov_rr(R12, RDI)
    a.mov_rr(R13, RSI)
    a.movzx8_rm(RAX, R12, 7)          # ANCOUNT low byte
    a.mov_rr(R15, RAX)
    a.cmp_ri(R15, 0); a.jcc(E, "rt:dnsp.fail")
    a.mov_ri(R8, 12)
    a.label("rt:dnsp.qname")
    a.movzx8_rs(RAX, R12, R8)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:dnsp.qdone")
    a.mov_ri(RCX, 0xc0)
    a.and_rr(RAX, RCX)
    a.cmp_ri(RAX, 0xc0)
    a.jcc(NE, "rt:dnsp.qlabel")
    a.add_ri(R8, 2); a.jmp("rt:dnsp.qdone")
    a.label("rt:dnsp.qlabel")
    a.movzx8_rs(RAX, R12, R8)
    a.add_ri(R8, 1); a.add_rr(R8, RAX)
    a.jmp("rt:dnsp.qname")
    a.label("rt:dnsp.qdone")
    a.add_ri(R8, 1)
    a.add_ri(R8, 4)                    # QTYPE + QCLASS
    a.xor_rr(R9, R9)                   # answer index
    a.label("rt:dnsp.answer")
    a.cmp_rr(R9, R15); a.jcc(GE, "rt:dnsp.fail")
    a.movzx8_rs(RAX, R12, R8)
    a.mov_ri(RCX, 0xc0)
    a.and_rr(RAX, RCX)
    a.cmp_ri(RAX, 0xc0); a.jcc(E, "rt:dnsp.aname")
    a.label("rt:dnsp.an2")
    a.movzx8_rs(RAX, R12, R8)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:dnsp.an3")
    a.add_ri(R8, 1); a.add_rr(R8, RAX); a.jmp("rt:dnsp.an2")
    a.label("rt:dnsp.an3")
    a.add_ri(R8, 1); a.jmp("rt:dnsp.atype")
    a.label("rt:dnsp.aname")
    a.add_ri(R8, 2)                    # compressed name
    a.label("rt:dnsp.atype")
    a.movzx8_rs(RAX, R12, R8)         # type hi
    a.add_ri(R8, 1)
    a.movzx8_rs(RCX, R12, R8)         # type lo
    a.add_ri(R8, 1)
    a.shl_ri(RAX, 8); a.or_rr(RAX, RCX)
    a.mov_rr(R10, RAX)                 # type
    a.add_ri(R8, 6)                    # class(2) + ttl(4)
    a.movzx8_rs(RAX, R12, R8)         # rdlen hi
    a.add_ri(R8, 1)
    a.movzx8_rs(RCX, R12, R8)         # rdlen lo
    a.add_ri(R8, 1)
    a.shl_ri(RAX, 8); a.or_rr(RAX, RCX)
    a.mov_rr(R11, RAX)                 # rdlen
    a.cmp_ri(R10, 1); a.jcc(NE, "rt:dnsp.skip")
    a.cmp_ri(R11, 4); a.jcc(NE, "rt:dnsp.skip")
    a.mov_ri_label(R14, "d:ipval")
    a.xor_rr(RCX, RCX)
    a.label("rt:dnsp.rd")
    a.cmp_ri(RCX, 4); a.jcc(GE, "rt:dnsp.ok")
    a.movzx8_rs(RAX, R12, R8)
    a.mov8_sr(R14, RCX, RAX)
    a.add_ri(R8, 1); a.add_ri(RCX, 1); a.jmp("rt:dnsp.rd")
    a.label("rt:dnsp.ok")
    a.mov_rm(RAX, R14, 0); a.ret()
    a.label("rt:dnsp.skip")
    a.add_rr(R8, R11)
    a.add_ri(R9, 1); a.jmp("rt:dnsp.answer")
    a.label("rt:dnsp.fail")
    a.mov_ri(RAX, -1); a.ret()

    # rt:dns_ask: rdi=tagged host, rsi=ipval, rdx=tagged port -> ipval/-1
    a.label("rt:dns_ask")
    a.mov_rr(R12, RDI)
    a.mov_rr(R13, RSI)
    a.mov_rr(R14, RDX)
    _push(a, R12, R13, R14)
    a.mov_rr(RDI, R13); a.mov_rr(RSI, R14)
    a.call("rt:set_sockaddr")
    _pop(a, R12, R13, R14)
    a.mov_rr(R15, RAX)                 # sockaddr
    _push(a, R12, R13, R14, R15)
    a.mov_rr(RDI, R12)
    a.call("rt:dns_build")
    _pop(a, R12, R13, R14, R15)
    a.mov_rr(R13, RAX)                 # query len
    a.mov_ri(RAX, 41); a.mov_ri(RDI, 2); a.mov_ri(RSI, 2); a.xor_rr(RDX, RDX)
    a.syscall()
    a.mov_rr(R12, RAX)                 # fd
    a.mov_ri(RAX, 44)                  # SYS_sendto
    a.mov_rr(RDI, R12)
    a.mov_ri_label(RSI, "d:dnsbuf")
    a.mov_rr(RDX, R13)
    a.mov_ri(R10, 0)
    a.mov_rr(R8, R15)
    a.mov_ri(R9, 16)
    a.syscall()
    a.mov_ri(RAX, 45)                  # SYS_recvfrom
    a.mov_rr(RDI, R12)
    a.mov_ri_label(RSI, "d:dnsbuf2")
    a.mov_ri(RDX, 512)
    a.mov_ri(R10, 0); a.mov_ri(R8, 0); a.mov_ri(R9, 0)
    a.syscall()
    a.mov_rr(R13, RAX)                 # reply len
    a.mov_ri(RAX, 3); a.mov_rr(RDI, R12); a.syscall()
    a.cmp_ri(R13, 12); a.jcc(L, "rt:dnsa.fail")
    a.mov_ri_label(RDI, "d:dnsbuf2")
    a.mov_rr(RSI, R13)
    a.call("rt:dns_parse")
    a.ret()
    a.label("rt:dnsa.fail")
    a.mov_ri(RAX, -1); a.ret()

    # rt:ip_str: rdi=ipval -> tagged "a.b.c.d"
    a.label("rt:ip_str")
    a.mov_rr(R12, RDI)
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1)
    store_global(a, "d:scratch", RAX)
    a.xor_rr(R13, R13)
    a.label("rt:ips.loop")
    a.cmp_ri(R13, 4); a.jcc(GE, "rt:ips.done")
    _push(a, R12, R13)
    a.mov_rr(RAX, R12); a.movzx8_rr(RAX, RAX); a.shl_ri(RAX, 3)
    a.mov_rr(RDI, RAX)
    a.call("rt:to_str")
    a.mov_rr(RSI, RAX)
    a.mov_ri_label(RDI, "d:scratch")
    a.call("rt:acc_cat_own")
    _pop(a, R12, R13)
    a.cmp_ri(R13, 3); a.jcc(GE, "rt:ips.nodot")
    _push(a, R12, R13)
    a.mov_ri_label(RSI, "d:obj_dot"); a.or_ri(RSI, 1)
    a.mov_ri_label(RDI, "d:scratch")
    a.call("rt:acc_cat_own")
    _pop(a, R12, R13)
    a.label("rt:ips.nodot")
    a.shr_ri(R12, 8)
    a.add_ri(R13, 1); a.jmp("rt:ips.loop")
    a.label("rt:ips.done")
    load_global(a, RAX, "d:scratch")
    a.ret()

    a.label("rt:dns_query")             # rdi=host, rsi=server str, rdx=port
    _push(a, RDI, RDX)
    a.mov_rr(RDI, RSI)
    a.call("rt:parse_ip")
    _pop(a, RDI, RDX)
    a.cmp_ri(RAX, -1); a.jcc(E, "rt:dnsq.fail")
    a.mov_rr(RSI, RAX)
    a.call("rt:dns_ask")
    a.cmp_ri(RAX, -1); a.jcc(E, "rt:dnsq.fail")
    a.mov_rr(RDI, RAX)
    a.jmp("rt:ip_str")
    a.label("rt:dnsq.fail")
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:dns_resolve")           # rdi=tagged host -> ipval/-1
    _push(a, RDI)
    a.call("rt:resolv_ns")
    _pop(a, RDI)
    a.mov_rr(RSI, RAX)
    a.mov_ri(RDX, 53 << 3)             # tagged 53
    a.jmp("rt:dns_ask")

    a.label("rt:net_addr")              # rdi=tagged host, rsi=tagged port -> addr/0
    _push(a, RDI, RSI)
    a.call("rt:parse_ip")
    _pop(a, RDI, RSI)
    a.cmp_ri(RAX, -1); a.jcc(NE, "rt:na.have")
    _push(a, RSI)
    a.call("rt:dns_resolve")
    _pop(a, RSI)
    a.label("rt:na.have")
    a.cmp_ri(RAX, -1); a.jcc(E, "rt:na.fail")
    a.mov_rr(RDI, RAX)
    a.jmp("rt:set_sockaddr")
    a.label("rt:na.fail")
    a.xor_rr(RAX, RAX); a.ret()

    a.label("rt:tcp_open")              # rdi=host, rsi=port -> tagged fd / NONE
    _push(a, RDI, RSI)
    a.call("rt:net_addr")
    _pop(a, RDI, RSI)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:tcp.fail")
    a.mov_rr(R15, RAX)
    a.mov_ri(RAX, 41)                  # SYS_socket
    a.mov_ri(RDI, 2); a.mov_ri(RSI, 1); a.xor_rr(RDX, RDX)
    a.syscall()
    a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:tcp.fail")
    a.mov_rr(R12, RAX)
    a.mov_ri(RAX, 42)                  # SYS_connect
    a.mov_rr(RDI, R12); a.mov_rr(RSI, R15); a.mov_ri(RDX, 16)
    a.syscall()
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:tcp.closefail")
    a.mov_rr(RAX, R12); a.shl_ri(RAX, 3); a.ret()
    a.label("rt:tcp.closefail")
    a.mov_ri(RAX, 3); a.mov_rr(RDI, R12); a.syscall()
    a.label("rt:tcp.fail")
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:tcp_send")              # rdi=tagged fd, rsi=tagged str -> bytes
    a.mov_rr(R8, RDI); a.sar_ri(R8, 3)
    a.mov_rr(R9, RSI); a.and_ri(R9, -8)
    a.mov_rm(R10, R9, 8)
    a.mov_rm(R11, R9, 24)
    a.mov_ri(RAX, 1); a.mov_rr(RDI, R8); a.mov_rr(RSI, R11); a.mov_rr(RDX, R10)
    a.syscall()
    a.shl_ri(RAX, 3); a.ret()

    a.label("rt:tcp_recv")              # rdi=tagged fd -> tagged str
    a.mov_rr(R8, RDI); a.sar_ri(R8, 3)
    a.mov_ri_label(RSI, "d:iobuf")
    a.mov_ri(RDX, IOBUF_SIZE)
    a.mov_ri(RAX, 0); a.mov_rr(RDI, R8)
    a.syscall()
    a.mov_rr(R9, RAX)
    a.cmp_ri(R9, 0); a.jcc(G, "rt:tcpr.ok")
    a.xor_rr(R9, R9)
    a.label("rt:tcpr.ok")
    a.mov_ri_label(RDI, "d:iobuf")
    a.mov_rr(RSI, R9)
    a.jmp("rt:str_from_buf")

    a.label("rt:tcp_close")             # rdi=tagged fd -> NONE
    a.mov_rr(RDI, RDI); a.sar_ri(RDI, 3)
    a.mov_ri(RAX, 3); a.syscall()
    a.mov_ri(RAX, NONE); a.ret()

    # rt:http_get: rdi=host, rsi=port, rdx=path -> {"code":int,"body":str}
    a.label("rt:http_get")
    a.mov_rr(R12, RDI)                 # host
    a.mov_rr(R13, RSI)                 # port
    a.mov_rr(R14, RDX)                 # path
    _push(a, R12, R13, R14)
    a.mov_rr(RDI, R12); a.mov_rr(RSI, R13)
    a.call("rt:tcp_open")
    _pop(a, R12, R13, R14)
    a.cmp_ri(RAX, NONE); a.jcc(E, "rt:http.fail")
    a.mov_rr(R15, RAX)                 # tagged fd
    a.mov_ri_label(RAX, "d:obj_get"); a.or_ri(RAX, 1)
    store_global(a, "d:req", RAX)
    # Build request in d:req; protect live state around EVERY call.
    _push(a, R12, R13, R14, R15)
    a.mov_rr(RSI, R14)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_ri_label(RSI, "d:obj_http1"); a.or_ri(RSI, 1)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_rr(RSI, R12)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_ri_label(RSI, "d:obj_conn"); a.or_ri(RSI, 1)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R15)
    a.mov_rr(RDI, R15)
    load_global(a, RSI, "d:req")
    a.call("rt:tcp_send")
    _pop(a, R15)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:clear_cell")
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1)
    store_global(a, "d:resp2", RAX)
    a.label("rt:http.read")
    _push(a, R15)
    a.mov_rr(RDI, R15)
    a.call("rt:tcp_recv")
    _pop(a, R15)
    a.mov_rr(R8, RAX)
    a.and_ri(R8, -8)
    a.mov_rm(R9, R8, 8)                # chunk length
    a.cmp_ri(R9, 0); a.jcc(E, "rt:http.readdone")
    _push(a, R15)
    a.mov_rr(RSI, RAX)
    a.mov_ri_label(RDI, "d:resp2")
    a.call("rt:acc_cat_own")
    _pop(a, R15)
    a.jmp("rt:http.read")
    a.label("rt:http.readdone")
    _push(a, R15)
    a.mov_rr(RDI, R15)
    a.call("rt:tcp_close")
    _pop(a, R15)
    # status code: first space followed by 3 digits
    load_global(a, R12, "d:resp2")
    a.mov_rr(R13, R12); a.and_ri(R13, -8)
    a.mov_rm(R14, R13, 8)              # response len
    a.mov_rm(R15, R13, 24)             # response data
    a.xor_rr(R8, R8)
    a.label("rt:http.spc")
    a.cmp_rr(R8, R14); a.jcc(GE, "rt:http.nocode")
    a.movzx8_rs(RAX, R15, R8)
    a.cmp_ri(RAX, 32); a.jcc(E, "rt:http.digits")
    a.add_ri(R8, 1); a.jmp("rt:http.spc")
    a.label("rt:http.digits")
    a.add_ri(R8, 1)
    a.xor_rr(R9, R9)
    a.mov_ri(R10, 10)
    a.xor_rr(R11, R11)                 # digit count
    a.label("rt:http.dig")
    a.cmp_ri(R11, 3); a.jcc(GE, "rt:http.code")
    a.movzx8_rs(RAX, R15, R8)
    a.cmp_ri(RAX, 48); a.jcc(L, "rt:http.code")
    a.cmp_ri(RAX, 57); a.jcc(G, "rt:http.code")
    a.imul_rr(R9, R10)
    a.sub_ri(RAX, 48); a.add_rr(R9, RAX)
    a.add_ri(R8, 1); a.add_ri(R11, 1); a.jmp("rt:http.dig")
    a.label("rt:http.code")
    a.mov_rr(R9, R9); a.shl_ri(R9, 3)
    store_global(a, "d:run_code", R9)
    a.jmp("rt:http.body")
    a.label("rt:http.nocode")
    a.mov_ri(RAX, -8)
    store_global(a, "d:run_code", RAX)
    a.label("rt:http.body")
    _push(a, R12, R13, R14, R15)
    load_global(a, RDI, "d:resp2")
    a.mov_ri_label(RSI, "d:obj_crlf2"); a.or_ri(RSI, 1)
    a.call("rt:find")
    _pop(a, R12, R13, R14, R15)
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:http.nobody")
    a.sar_ri(RAX, 3)
    a.add_ri(RAX, 4)
    a.mov_rr(RSI, RAX)
    load_global(a, RDI, "d:resp2")
    a.mov_rr(RDX, R14)                 # response len
    a.call("rt:substr")
    store_global(a, "d:scratch", RAX)
    a.jmp("rt:http.build")
    a.label("rt:http.nobody")
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1)
    store_global(a, "d:scratch", RAX)
    a.label("rt:http.build")
    a.mov_ri_label(RDI, "d:resp2")
    a.call("rt:clear_cell")
    a.mov_ri(RDI, 4)
    a.call("rt:make_dict")
    a.mov_rr(RDI, RAX)
    a.mov_ri_label(RSI, "d:obj_code"); a.or_ri(RSI, 1)
    load_global(a, RDX, "d:run_code")
    a.call("rt:dict_set")
    a.mov_rr(RDI, RAX)
    a.mov_ri_label(RSI, "d:obj_body"); a.or_ri(RSI, 1)
    load_global(a, RDX, "d:scratch")
    a.call("rt:dict_set")
    a.ret()
    a.label("rt:http.fail")
    a.mov_ri(RAX, -8)
    store_global(a, "d:run_code", RAX)
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1)
    store_global(a, "d:scratch", RAX)
    a.jmp("rt:http.build")

    # ============================================ hardware: device files
    a.label("rt:dev_open")              # rdi=path, rsi=mode "r"/"w"/"rw"/"a"
    _push(a, RDI)
    a.mov_rr(R8, RSI); a.and_ri(R8, -8)
    a.mov_rm(R9, R8, 24)
    a.mov_rm(R10, R8, 8)
    a.xor_rr(R11, R11)
    a.cmp_ri(R10, 0); a.jcc(E, "rt:do.flags")
    a.movzx8_rm(RAX, R9, 0)
    a.cmp_ri(RAX, 114); a.jcc(E, "rt:do.read")
    a.cmp_ri(RAX, 119); a.jcc(E, "rt:do.write")
    a.cmp_ri(RAX, 97); a.jcc(E, "rt:do.append")
    a.jmp("rt:do.flags")
    a.label("rt:do.read")
    a.mov_ri(R11, 0)
    a.cmp_ri(R10, 2); a.jcc(NE, "rt:do.flags")
    a.movzx8_rm(RAX, R9, 1)
    a.cmp_ri(RAX, 119); a.jcc(NE, "rt:do.flags")
    a.mov_ri(R11, 2)
    a.jmp("rt:do.flags")
    a.label("rt:do.write")
    a.mov_ri(R11, 577)
    a.jmp("rt:do.flags")
    a.label("rt:do.append")
    a.mov_ri(R11, 1089)
    a.label("rt:do.flags")
    a.pop_r(RDI)
    _push(a, R11)
    a.call("rt:to_cstr")
    _pop(a, R11)
    a.mov_rr(RSI, RAX)
    a.mov_ri(RAX, 257)                 # SYS_openat
    a.mov_ri(RDI, -100)                # AT_FDCWD
    a.mov_rr(RDX, R11)
    a.mov_ri(R10, 438)                 # 0666
    a.syscall()
    a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:do.fail")
    a.shl_ri(RAX, 3); a.ret()
    a.label("rt:do.fail")
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:dev_read")             # rdi=fd, rsi=n -> tagged str
    a.mov_rr(R8, RDI); a.sar_ri(R8, 3)
    a.mov_rr(R9, RSI); a.sar_ri(R9, 3)
    a.cmp_ri(R9, 0); a.jcc(LE, "rt:dr.empty")
    a.cmp_ri(R9, IOBUF_SIZE); a.jcc(LE, "rt:dr.ok")
    a.mov_ri(R9, IOBUF_SIZE)
    a.label("rt:dr.ok")
    a.mov_ri(RAX, 0); a.mov_rr(RDI, R8)
    a.mov_ri_label(RSI, "d:iobuf")
    a.mov_rr(RDX, R9); a.syscall()
    a.mov_rr(R9, RAX)
    a.cmp_ri(R9, 0); a.jcc(G, "rt:dr.have")
    a.label("rt:dr.empty")
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1); a.ret()
    a.label("rt:dr.have")
    a.mov_ri_label(RDI, "d:iobuf")
    a.mov_rr(RSI, R9)
    a.jmp("rt:str_from_buf")

    a.label("rt:dev_write")            # rdi=fd, rsi=str -> bytes
    a.mov_rr(R8, RDI); a.sar_ri(R8, 3)
    a.mov_rr(R9, RSI); a.and_ri(R9, -8)
    a.mov_rm(R10, R9, 8)
    a.mov_rm(R11, R9, 24)
    a.mov_ri(RAX, 1); a.mov_rr(RDI, R8)
    a.mov_rr(RSI, R11); a.mov_rr(RDX, R10)
    a.syscall()
    a.shl_ri(RAX, 3); a.ret()

    a.label("rt:dev_close")            # rdi=fd -> NONE
    a.mov_rr(RDI, RDI); a.sar_ri(RDI, 3)
    a.mov_ri(RAX, 3); a.syscall()
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:dev_seek")             # rdi=fd, rsi=off -> position
    a.mov_rr(RDI, RDI); a.sar_ri(RDI, 3)
    a.mov_rr(RSI, RSI); a.sar_ri(RSI, 3)
    a.xor_rr(RDX, RDX)
    a.mov_ri(RAX, 8); a.syscall()      # SYS_lseek
    a.shl_ri(RAX, 3); a.ret()

    a.label("rt:dev_ioctl")            # rdi=fd, rsi=req, rdx=arg -> int
    a.mov_rr(RDI, RDI); a.sar_ri(RDI, 3)
    a.mov_rr(RSI, RSI); a.sar_ri(RSI, 3)
    a.mov_rr(RDX, RDX); a.sar_ri(RDX, 3)
    a.mov_ri(RAX, 16); a.syscall()
    a.shl_ri(RAX, 3); a.ret()

    a.label("rt:dev_mmap")             # rdi=fd, rsi=off, rdx=size -> addr/NONE
    a.mov_rr(R8, RDI); a.sar_ri(R8, 3)
    a.mov_rr(R9, RSI); a.sar_ri(R9, 3)
    a.mov_rr(RSI, RDX); a.sar_ri(RSI, 3)
    a.mov_ri(RDX, 3)                   # PROT_READ|PROT_WRITE
    a.mov_ri(R10, 1)                   # MAP_SHARED
    a.xor_rr(RDI, RDI)
    a.mov_ri(RAX, 9); a.syscall()
    a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:dmm.ro")
    a.shl_ri(RAX, 3); a.ret()
    a.label("rt:dmm.ro")               # read-only fd: retry with PROT_READ
    a.mov_ri(RDX, 1)
    a.mov_ri(RAX, 9); a.syscall()
    a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:dmm.fail")
    a.shl_ri(RAX, 3); a.ret()
    a.label("rt:dmm.fail")
    a.mov_ri(RAX, NONE); a.ret()

    # byte / word access into an mmap window (addr/off/val are tagged ints)
    a.label("rt:peek")
    a.mov_rr(RBX, RDI); a.sar_ri(RBX, 3)
    a.mov_rr(RCX, RSI); a.sar_ri(RCX, 3)
    a.add_rr(RBX, RCX)
    a.movzx8_rm(RAX, RBX, 0)
    a.shl_ri(RAX, 3); a.ret()

    a.label("rt:poke")
    a.mov_rr(RBX, RDI); a.sar_ri(RBX, 3)
    a.mov_rr(RCX, RSI); a.sar_ri(RCX, 3)
    a.add_rr(RBX, RCX)
    a.mov_rr(RAX, RDX); a.sar_ri(RAX, 3)
    a.mov8_mr(RBX, 0, RAX)
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:peek32")
    a.mov_rr(RBX, RDI); a.sar_ri(RBX, 3)
    a.mov_rr(RCX, RSI); a.sar_ri(RCX, 3)
    a.add_rr(RBX, RCX)
    a.emit(0x8B, 0x03)                 # mov eax, [rbx]
    a.shl_ri(RAX, 3); a.ret()

    a.label("rt:poke32")
    a.mov_rr(RBX, RDI); a.sar_ri(RBX, 3)
    a.mov_rr(RCX, RSI); a.sar_ri(RCX, 3)
    a.add_rr(RBX, RCX)
    a.mov_rr(RAX, RDX); a.sar_ri(RAX, 3)
    a.emit(0x89, 0x03)                 # mov [rbx], eax
    a.mov_ri(RAX, NONE); a.ret()

    # x86 port I/O (needs ioperm privileges)
    a.label("rt:port_access")          # rdi=from, rsi=count -> bool
    if WIN:
        # Windows user mode cannot touch I/O ports: every probe fails, every
        # read is 0 and every write is a no-op (no in/out instructions emitted).
        a.mov_ri(RAX, FALSE); a.ret()
    else:
        a.mov_rr(RDI, RDI); a.sar_ri(RDI, 3)
        a.mov_rr(RSI, RSI); a.sar_ri(RSI, 3)
        a.mov_ri(RDX, 1)
        a.mov_ri(RAX, 173); a.syscall()    # SYS_ioperm
        a.cmp_ri(RAX, 0); a.jcc(NE, "rt:pa.no")
        a.mov_ri(RAX, TRUE); a.ret()
        a.label("rt:pa.no")
        a.mov_ri(RAX, FALSE); a.ret()

    a.label("rt:port_in")              # rdi=port -> byte
    if WIN:
        a.mov_ri(RAX, 0); a.ret()      # tagged 0
    else:
        a.mov_rr(RDX, RDI); a.sar_ri(RDX, 3)
        a.xor_rr(RAX, RAX)
        a.emit(0xEC)                       # in al, dx
        a.shl_ri(RAX, 3); a.ret()

    a.label("rt:port_out")             # rdi=port, rsi=val -> NONE
    if WIN:
        a.mov_ri(RAX, NONE); a.ret()
    else:
        a.mov_rr(RDX, RDI); a.sar_ri(RDX, 3)
        a.mov_rr(RAX, RSI); a.sar_ri(RAX, 3)
        a.emit(0xEE)                       # out dx, al
        a.mov_ri(RAX, NONE); a.ret()

    # ============================================ network: server / UDP / timeouts
    a.label("rt:set_timeout")          # rdi=fd, rsi=ms -> bool
    a.mov_rr(R8, RDI); a.sar_ri(R8, 3)
    a.mov_rr(RAX, RSI); a.sar_ri(RAX, 3)
    a.xor_rr(RDX, RDX)
    a.mov_ri(R10, 1000); a.div_r(R10)
    a.mov_ri_label(R10, "d:timeval")
    a.mov_mr(R10, 0, RAX)             # tv_sec
    a.mov_rr(RAX, RDX); a.mov_ri(R11, 1000)
    a.imul_rr(RAX, R11)
    a.mov_mr(R10, 8, RAX)             # tv_usec
    a.mov_ri(RAX, 54)                 # SYS_setsockopt
    a.mov_rr(RDI, R8); a.mov_ri(RSI, 1); a.mov_ri(RDX, 20)
    a.mov_ri(R8, 16); a.syscall()
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:st.no")
    a.mov_ri(RAX, 54)
    a.mov_ri(RDX, 21)
    a.mov_ri(R8, 16)
    a.mov_ri_label(R10, "d:timeval")
    a.syscall()
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:st.no")
    a.mov_ri(RAX, TRUE); a.ret()
    a.label("rt:st.no")
    a.mov_ri(RAX, FALSE); a.ret()

    a.label("rt:tcp_listen")           # rdi=port -> tagged fd/NONE
    a.mov_rr(R12, RDI)
    a.mov_ri(RAX, 41); a.mov_ri(RDI, 2); a.mov_ri(RSI, 1); a.xor_rr(RDX, RDX)
    a.syscall()
    a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:tl.fail")
    a.mov_rr(R13, RAX)                 # fd
    a.mov_ri_label(R10, "d:sockopt")
    a.mov_mi32(R10, 0, 1)
    a.mov_ri(RAX, 54); a.mov_rr(RDI, R13)
    a.mov_ri(RSI, 1); a.mov_ri(RDX, 2); a.mov_ri(R8, 4)
    a.syscall()
    _push(a, R13)
    a.mov_ri(RDI, 0); a.mov_rr(RSI, R12)
    a.call("rt:set_sockaddr")
    _pop(a, R13)
    a.mov_rr(RSI, RAX)
    a.mov_ri(RAX, 49); a.mov_rr(RDI, R13); a.mov_ri(RDX, 16)
    a.syscall()
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:tl.close")
    a.mov_ri(RAX, 50); a.mov_rr(RDI, R13); a.mov_ri(RSI, 8)
    a.syscall()
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:tl.close")
    a.mov_rr(RAX, R13); a.shl_ri(RAX, 3); a.ret()
    a.label("rt:tl.close")
    a.mov_ri(RAX, 3); a.mov_rr(RDI, R13); a.syscall()
    a.label("rt:tl.fail")
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:tcp_accept")           # rdi=fd -> tagged fd/NONE
    a.mov_rr(RDI, RDI); a.sar_ri(RDI, 3)
    a.mov_ri(RAX, 43)                  # SYS_accept
    a.xor_rr(RSI, RSI); a.xor_rr(RDX, RDX)
    a.syscall()
    a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:ta.fail")
    a.shl_ri(RAX, 3); a.ret()
    a.label("rt:ta.fail")
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:udp_open")             # rdi=port -> tagged fd/NONE
    a.mov_rr(R12, RDI); a.sar_ri(R12, 3)
    a.mov_ri(RAX, 41); a.mov_ri(RDI, 2); a.mov_ri(RSI, 2); a.xor_rr(RDX, RDX)
    a.syscall()
    a.cmp_ri(RAX, -4095); a.jcc(AE, "rt:uo.fail")
    a.mov_rr(R13, RAX)
    a.cmp_ri(R12, 0); a.jcc(E, "rt:uo.done")
    _push(a, R13)
    a.mov_ri(RDI, 0)
    a.mov_rr(RSI, R12); a.shl_ri(RSI, 3)
    a.call("rt:set_sockaddr")
    _pop(a, R13)
    a.mov_rr(RSI, RAX)
    a.mov_ri(RAX, 49); a.mov_rr(RDI, R13); a.mov_ri(RDX, 16)
    a.syscall()
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:uo.close")
    a.label("rt:uo.done")
    a.mov_rr(RAX, R13); a.shl_ri(RAX, 3); a.ret()
    a.label("rt:uo.close")
    a.mov_ri(RAX, 3); a.mov_rr(RDI, R13); a.syscall()
    a.label("rt:uo.fail")
    a.mov_ri(RAX, NONE); a.ret()

    a.label("rt:udp_send")             # rdi=fd, rsi=host, rdx=port, rcx=data
    _push(a, RDI, RCX)
    a.mov_rr(RDI, RSI); a.mov_rr(RSI, RDX)
    a.call("rt:net_addr")
    _pop(a, RDI, RCX)
    a.sar_ri(RDI, 3)                   # fd is still tagged
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:us.fail")
    a.mov_rr(R8, RAX)                  # sockaddr
    a.mov_ri(R9, 16)
    a.mov_ri(R10, 0)                   # flags
    a.mov_rr(RSI, RCX); a.and_ri(RSI, -8)
    a.mov_rm(RDX, RSI, 8)             # len
    a.mov_rm(RSI, RSI, 24)            # data
    a.mov_ri(RAX, 44)                 # SYS_sendto
    a.syscall()
    a.shl_ri(RAX, 3); a.ret()
    a.label("rt:us.fail")
    a.mov_ri(RAX, -8); a.ret()        # -1

    a.label("rt:udp_recv")             # rdi=fd, rsi=n -> {"data":str,"host":str}
    a.mov_rr(R8, RDI); a.sar_ri(R8, 3)
    a.mov_rr(R9, RSI); a.sar_ri(R9, 3)
    a.cmp_ri(R9, 0); a.jcc(G, "rt:ur.ok")
    a.mov_ri(R9, IOBUF_SIZE)
    a.label("rt:ur.ok")
    a.cmp_ri(R9, IOBUF_SIZE); a.jcc(LE, "rt:ur.ok2")
    a.mov_ri(R9, IOBUF_SIZE)
    a.label("rt:ur.ok2")
    a.mov_ri_label(RAX, "d:addrlen")
    a.mov_mi32(RAX, 0, 16)
    a.mov_ri(RAX, 45)                 # SYS_recvfrom
    a.mov_rr(RDI, R8)
    a.mov_ri_label(RSI, "d:iobuf")
    a.mov_rr(RDX, R9)
    a.mov_ri(R10, 0)
    a.mov_ri_label(R8, "d:sockaddr2")
    a.mov_ri_label(R9, "d:addrlen")
    a.syscall()
    a.mov_rr(R12, RAX)                # received bytes
    a.cmp_ri(R12, 0); a.jcc(G, "rt:ur.have")
    a.xor_rr(R12, R12)
    a.label("rt:ur.have")
    _push(a, R12)
    a.mov_rm(RDI, R8, 4)              # ipval from sockaddr_in.sin_addr
    a.call("rt:ip_str")               # uses d:scratch
    _pop(a, R12)
    a.mov_rr(R13, RAX)                # host string
    _push(a, R13)
    a.mov_ri_label(RDI, "d:iobuf")
    a.mov_rr(RSI, R12)
    a.call("rt:str_from_buf")
    _pop(a, R13)
    a.mov_rr(R14, RAX)                # data string
    _push(a, R13, R14)
    a.mov_ri(RDI, 4)
    a.call("rt:make_dict")
    _pop(a, R13, R14)
    _push(a, R13, R14)
    a.mov_rr(RDI, RAX)
    a.mov_ri_label(RSI, "d:obj_data"); a.or_ri(RSI, 1)
    a.mov_rr(RDX, R14)
    a.call("rt:dict_set")
    _pop(a, R13, R14)
    a.mov_rr(RDI, RAX)
    a.mov_ri_label(RSI, "d:obj_host"); a.or_ri(RSI, 1)
    a.mov_rr(RDX, R13)
    a.call("rt:dict_set")
    a.ret()

    # http_post: rdi=host, rsi=port, rdx=path, rcx=body -> {"code","body"}
    a.label("rt:http_post")
    a.mov_rr(R12, RDI); a.mov_rr(R13, RSI)
    a.mov_rr(R14, RDX); a.mov_rr(R15, RCX)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:clear_cell")
    _push(a, R12, R13, R14, R15)
    a.mov_ri_label(RSI, "d:obj_post"); a.or_ri(RSI, 1)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_rr(RSI, R14)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_ri_label(RSI, "d:obj_http1"); a.or_ri(RSI, 1)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_rr(RSI, R12)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_ri_label(RSI, "d:obj_clen"); a.or_ri(RSI, 1)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_rr(RDI, R15)
    a.call("rt:len")
    a.mov_rr(RDI, RAX)
    a.call("rt:to_str")
    a.mov_rr(RSI, RAX)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat_own")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_ri_label(RSI, "d:obj_conn"); a.or_ri(RSI, 1)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_rr(RSI, R15)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_rr(RDI, R12); a.mov_rr(RSI, R13)
    a.call("rt:tcp_open")
    _pop(a, R12, R13, R14, R15)
    a.cmp_ri(RAX, NONE); a.jcc(E, "rt:http.fail")
    a.mov_rr(R15, RAX)
    _push(a, R15)
    a.mov_rr(RDI, R15)
    load_global(a, RSI, "d:req")
    a.call("rt:tcp_send")
    _pop(a, R15)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:clear_cell")
    a.mov_ri_label(RDI, "d:resp2")
    a.call("rt:clear_cell")
    a.jmp("rt:http.read")

    # http_raw: rdi=host, rsi=port, rdx=path -> full response text
    a.label("rt:http_raw")
    a.mov_rr(R12, RDI); a.mov_rr(R13, RSI); a.mov_rr(R14, RDX)
    _push(a, R12, R13, R14)
    a.mov_rr(RDI, R12); a.mov_rr(RSI, R13)
    a.call("rt:tcp_open")
    _pop(a, R12, R13, R14)
    a.cmp_ri(RAX, NONE); a.jcc(E, "rt:hr.fail")
    a.mov_rr(R15, RAX)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:clear_cell")
    _push(a, R12, R13, R14, R15)
    a.mov_ri_label(RSI, "d:obj_get"); a.or_ri(RSI, 1)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_rr(RSI, R14)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_ri_label(RSI, "d:obj_http1"); a.or_ri(RSI, 1)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_rr(RSI, R12)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R12, R13, R14, R15)
    a.mov_ri_label(RSI, "d:obj_conn"); a.or_ri(RSI, 1)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:acc_cat")
    _pop(a, R12, R13, R14, R15)
    _push(a, R15)
    a.mov_rr(RDI, R15)
    load_global(a, RSI, "d:req")
    a.call("rt:tcp_send")
    _pop(a, R15)
    a.mov_ri_label(RDI, "d:req")
    a.call("rt:clear_cell")
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1)
    store_global(a, "d:raw", RAX)     # do NOT free: old result may be in user hands
    a.label("rt:hr.read")
    _push(a, R15)
    a.mov_rr(RDI, R15)
    a.call("rt:tcp_recv")
    _pop(a, R15)
    a.mov_rr(RSI, RAX)
    a.and_ri(RSI, -8)
    a.mov_rm(R8, RSI, 8)              # chunk length
    a.cmp_ri(R8, 0); a.jcc(E, "rt:hr.done")
    a.mov_ri_label(RDI, "d:raw")
    a.mov_rr(RSI, RAX)
    a.call("rt:acc_cat_own")
    a.jmp("rt:hr.read")
    a.label("rt:hr.done")
    _push(a, R15)
    a.mov_rr(RDI, R15)
    a.call("rt:tcp_close")
    _pop(a, R15)
    load_global(a, RAX, "d:raw")     # hand the result to the user, keep it alive
    a.ret()
    a.label("rt:hr.fail")
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1); a.ret()

    a.label("rt:error_msg")            # -> tagged copy of last diagnostic
    load_global(a, RDI, "d:err_msg")
    load_global(a, RSI, "d:err_msglen")
    a.jmp("rt:str_from_buf")

    a.label("rt:heap_reset")           # rdi = tagged byte count
    a.mov_rr(R8, RDI); a.sar_ri(R8, 3)
    load_global(a, R9, "d:heap_base")
    a.add_rr(R8, R9)
    store_global(a, "d:heap_cur", R8)
    a.mov_ri_label(R9, "d:pools")
    a.mov_ri(R10, POOL_N)
    a.xor_rr(R11, R11)
    a.label("rt:hrz.loop")
    a.mov_mr(R9, 0, R11)
    a.add_ri(R9, 8)
    a.sub_ri(R10, 1)
    a.cmp_ri(R10, 0); a.jcc(G, "rt:hrz.loop")
    a.mov_ri(RAX, NONE); a.ret()

    # rt:slice: rdi=tagged container, rsi=tagged lo/NONE, rdx=tagged hi/NONE
    a.label("rt:slice")
    a.mov_rr(R12, RDI)                 # container
    a.mov_rr(R13, RSI)                # lo
    a.mov_rr(R14, RDX)                # hi
    a.and_ri(R12, 7)
    a.cmp_ri(R12, 1); a.jcc(NE, "rt:err_type")
    a.mov_rr(R12, RDI); a.and_ri(R12, -8)
    a.mov_rm(R15, R12, 8)             # len
    a.mov_rm(R8, R12, 0)              # type
    a.cmp_ri(R8, TYPE_STR); a.jcc(E, "rt:sl.bounds")
    a.cmp_ri(R8, TYPE_LIST); a.jcc(E, "rt:sl.bounds")
    a.jmp("rt:err_type")
    a.label("rt:sl.bounds")
    a.xor_rr(R9, R9)                   # lo native
    a.cmp_ri(R13, NONE); a.jcc(E, "rt:sl.lo_done")
    a.mov_rr(R9, R13); a.sar_ri(R9, 3)
    a.cmp_ri(R9, 0); a.jcc(GE, "rt:sl.lo_pos")
    a.add_rr(R9, R15)
    a.label("rt:sl.lo_pos")
    a.cmp_ri(R9, 0); a.jcc(G, "rt:sl.lo_done")
    a.xor_rr(R9, R9)
    a.label("rt:sl.lo_done")
    a.cmp_rr(R9, R15); a.jcc(LE, "rt:sl.hi_init")
    a.mov_rr(R9, R15)
    a.label("rt:sl.hi_init")
    a.mov_rr(R10, R15)                 # hi native
    a.cmp_ri(R14, NONE); a.jcc(E, "rt:sl.hi_done")
    a.mov_rr(R10, R14); a.sar_ri(R10, 3)
    a.cmp_ri(R10, 0); a.jcc(GE, "rt:sl.hi_pos")
    a.add_rr(R10, R15)
    a.label("rt:sl.hi_pos")
    a.cmp_ri(R10, 0); a.jcc(G, "rt:sl.hi_chk")
    a.xor_rr(R10, R10)
    a.label("rt:sl.hi_chk")
    a.cmp_rr(R10, R15); a.jcc(LE, "rt:sl.hi_done")
    a.mov_rr(R10, R15)
    a.label("rt:sl.hi_done")
    a.cmp_rr(R10, R9); a.jcc(G, "rt:sl.copy")
    a.mov_rr(R10, R9)
    a.label("rt:sl.copy")
    a.mov_rr(R13, R10); a.sub_rr(R13, R9)   # count
    a.cmp_ri(R8, TYPE_LIST); a.jcc(E, "rt:sl.list")
    # string: allocate count bytes and copy
    a.mov_rr(RDI, R13); a.add_ri(RDI, 1)
    a.add_ri(RDI, 7); a.and_ri(RDI, -8); a.add_ri(RDI, OBJ_HDR)
    _push(a, R8, R9, R10, R12, R13, R15)
    a.call("rt:obj_alloc")
    _pop(a, R8, R9, R10, R12, R13, R15)
    a.mov_mi32(RAX, 0, TYPE_STR)
    a.mov_mr(RAX, 8, R13)
    a.mov_mr(RAX, 16, R13)
    a.mov_rr(R11, RAX); a.add_ri(R11, OBJ_HDR)
    a.mov_mr(RAX, 24, R11)
    a.mov_rm(RBX, R12, 24)
    a.add_rr(RBX, R9)
    a.xor_rr(RCX, RCX)
    a.label("rt:sls.loop")
    a.cmp_rr(RCX, R13); a.jcc(GE, "rt:sls.done")
    a.movzx8_rs(RDX, RBX, RCX)
    a.mov8_sr(R11, RCX, RDX)
    a.add_ri(RCX, 1); a.jmp("rt:sls.loop")
    a.label("rt:sls.done")
    a.or_ri(RAX, 1); a.ret()
    a.label("rt:sl.list")
    a.mov_rr(RDI, R13)                 # rt:make_list scales the count itself
    _push(a, R8, R9, R10, R12, R13, R15)
    a.call("rt:make_list")
    _pop(a, R8, R9, R10, R12, R13, R15)
    a.mov_rr(R11, RAX); a.and_ri(R11, -8)
    a.mov_mr(R11, 8, R13)
    a.mov_rm(RBX, R11, 24)             # dst
    a.mov_rm(RCX, R12, 24)             # src
    a.xor_rr(RDX, RDX)
    a.label("rt:sll.loop")
    a.cmp_rr(RDX, R13); a.jcc(GE, "rt:sll.done")
    a.mov_rr(R10, R9); a.add_rr(R10, RDX)
    a.mov_rs(RAX, RCX, R10, 8)
    a.mov_sr(RBX, RDX, RAX, 8)
    a.add_ri(RDX, 1); a.jmp("rt:sll.loop")
    a.label("rt:sll.done")
    a.mov_rr(RAX, R11); a.or_ri(RAX, 1); a.ret()

    if FIX:
        # ---- opt-in tag FIX_TAG: fixed-point decimal (m = value * 1000) ----
        # Payload is m<<3 exactly like integers; the tag decides the scale.
        # This whole block is emitted ONLY for programs that use the tag.
        a.label("rt:pv.fix")
        a.call("rt:fixed_str")
        a.mov_rr(RDI, RAX)
        a.jmp("rt:print_val")

        a.label("rt:arith.fixa")        # a is fixed
        a.mov_rr(R11, R10)
        a.and_ri(R11, 7)
        a.cmp_ri(R11, FIX_TAG)
        a.jcc(E, "rt:arith.fixboth")
        a.cmp_ri(R11, 0)
        a.jcc(NE, "rt:err_type")
        a.mov_ri(R12, FIX_SCALE)
        a.imul_rr(R10, R12)            # scale int payload up to fixed payload
        a.jcc(O, "rt:err_ovf")
        a.jmp("rt:arith.fixboth")

        a.label("rt:arith.intfix")     # a is int, b is fixed
        a.mov_ri(R12, FIX_SCALE)
        a.imul_rr(R9, R12)
        a.jcc(O, "rt:err_ovf")
        a.jmp("rt:arith.fixboth")

        a.label("rt:arith.fixboth")
        a.and_ri(R9, -8)
        a.and_ri(R10, -8)
        a.cmp_ri(R8, OP_ADD)
        a.jcc(NE, "rt:arith.fixsub")
        a.mov_rr(RAX, R9); a.add_rr(RAX, R10)
        a.jcc(O, "rt:err_ovf")
        a.jmp("rt:arith.fixtag")
        a.label("rt:arith.fixsub")
        a.cmp_ri(R8, OP_SUB)
        a.jcc(NE, "rt:err_type")
        a.mov_rr(RAX, R9); a.sub_rr(RAX, R10)
        a.jcc(O, "rt:err_ovf")
        a.label("rt:arith.fixtag")
        a.or_ri(RAX, FIX_TAG)
        a.ret()

        # rdi = tagged fixed -> tagged decimal string
        a.label("rt:fixed_str")
        _push(a, R12, R13, R14, R15, RBX, RCX, RDI)
        a.mov_rr(R8, RDI); a.sar_ri(R8, 3)     # m = value * 1000
        a.xor_rr(R9, R9)                        # negative flag
        a.test_rr(R8, R8); a.jcc(NS, "rt:fs.pos")
        a.neg_r(R8); a.mov_ri(R9, 1)
        a.label("rt:fs.pos")
        a.mov_rr(RAX, R8); a.xor_rr(RDX, RDX)
        a.mov_ri(R10, FIX_SCALE); a.div_r(R10) # rax = integer part, rdx = frac
        a.mov_rr(R12, RAX); a.mov_rr(R13, RDX)
        a.mov_rr(RDI, R12)
        _push(a, R8, R9, R12, R13)
        a.call("rt:num_to_buf")                 # rax = buf, rdx = len
        _pop(a, R8, R9, R12, R13)
        a.mov_rr(R14, RAX); a.mov_rr(R15, RDX)
        # fractional digit count: 3, trimmed of trailing zeros, at least 1
        a.mov_ri(RCX, 3)
        a.mov_rr(RAX, R13); a.xor_rr(RDX, RDX)
        a.mov_ri(R10, 10); a.div_r(R10)        # rdx = ones
        a.mov_rr(R11, RDX)
        a.xor_rr(RDX, RDX); a.div_r(R10)       # rdx = tens, rax = hundreds
        a.cmp_ri(R11, 0); a.jcc(NE, "rt:fs.ndone")
        a.mov_ri(RCX, 2)
        a.cmp_ri(RDX, 0); a.jcc(NE, "rt:fs.ndone")
        a.mov_ri(RCX, 1)
        a.label("rt:fs.ndone")
        # total length = q len + 1 (dot) + n digits + optional minus
        a.mov_rr(RAX, R15); a.add_rr(RAX, RCX); a.add_ri(RAX, 1); a.add_rr(RAX, R9)
        _push(a, R9, R13, R14, R15, RCX)
        a.mov_ri(RDI, TYPE_STR); a.mov_rr(RSI, RAX)
        a.call("rt:new_obj")
        _pop(a, R9, R13, R14, R15, RCX)
        a.and_ri(RAX, -8)
        # r12 was clobbered by new_obj; recompute total from saved pieces
        a.mov_rr(RBX, RAX)
        a.mov_rr(R12, R15); a.add_rr(R12, RCX); a.add_ri(R12, 1); a.add_rr(R12, R9)
        a.mov_mr(RBX, 8, R12)
        a.mov_mr(RBX, 16, R12)
        a.mov_rm(RBX, RBX, 24)                 # write cursor (data ptr)
        a.label("rt:fs.minus")
        a.cmp_ri(R9, 0); a.jcc(E, "rt:fs.intdone0")
        a.mov_ri(RDX, 45)
        a.mov8_mr(RBX, 0, RDX); a.add_ri(RBX, 1)
        a.label("rt:fs.intdone0")
        # copy integer-part digits
        a.xor_rr(R10, R10)
        a.label("rt:fs.intloop")
        a.cmp_rr(R10, R15); a.jcc(GE, "rt:fs.dot")
        a.movzx8_rs(RDX, R14, R10)
        a.mov8_mr(RBX, 0, RDX); a.add_ri(RBX, 1)
        a.add_ri(R10, 1); a.jmp("rt:fs.intloop")
        a.label("rt:fs.dot")
        a.mov_ri(RDX, 46)
        a.mov8_mr(RBX, 0, RDX); a.add_ri(RBX, 1)
        # fractional digits (most significant first)
        a.mov_ri(R10, 100)
        a.label("rt:fs.floop")
        a.cmp_ri(RCX, 0); a.jcc(E, "rt:fs.fdone")
        a.mov_rr(RAX, R13); a.xor_rr(RDX, RDX); a.div_r(R10)
        a.xor_rr(RDX, RDX); a.mov_ri(R11, 10); a.div_r(R11)
        a.add_ri(RDX, 48)
        a.mov8_mr(RBX, 0, RDX); a.add_ri(RBX, 1)
        a.mov_rr(RAX, R10); a.xor_rr(RDX, RDX); a.div_r(R11)
        a.mov_rr(R10, RAX)
        a.sub_ri(RCX, 1); a.jmp("rt:fs.floop")
        a.label("rt:fs.fdone")
        # RBX is now one-past-end; recompute object address from cursor
        a.mov_rr(RAX, RBX)
        a.sub_rr(RAX, R12)
        a.sub_ri(RAX, OBJ_HDR)
        a.or_ri(RAX, 1)
        _pop(a, R12, R13, R14, R15, RBX, RCX, RDI)
        a.ret()

    if WIN:
        # Windows-specific routines: the Linux-syscall shim, args()/env()/run()
        # implementations, and their static buffers (see winrt.py).
        winrt.emit_win_syscall(a)
        winrt.emit_win_routines(a)

    # ---------------------------------------------------------------- start
    a.label("_start")
    if not WIN:
        # The kernel hands us argc/argv/envp on the initial stack.  Capture them
        # before anything touches rsp, so args() / env() / run() can use them.
        a.mov_rm(RAX, RSP, 0)              # argc
        store_global(a, "d:argc", RAX)
        a.mov_rr(RDX, RSP); a.add_ri(RDX, 8)
        store_global(a, "d:argv", RDX)
        a.mov_rr(R8, RAX); a.add_ri(R8, 2); a.shl_ri(R8, 3); a.add_rr(R8, RSP)
        store_global(a, "d:envp", R8)
    # (Windows: the entry stack has no Linux argc/argv/envp layout; args() and
    # env() read GetCommandLineA / GetEnvironmentVariableA instead.)
    a.mov_ri(RAX, 9)                   # SYS_mmap
    a.xor_rr(RDI, RDI)
    a.mov_ri(RSI, HEAP_SIZE)
    a.mov_ri(RDX, 3)                   # PROT_READ | PROT_WRITE
    a.mov_ri(R10, 0x22)                # MAP_PRIVATE | MAP_ANONYMOUS
    a.mov_ri(R8, -1)
    a.xor_rr(R9, R9)
    a.syscall()
    a.cmp_ri(RAX, -4095)               # imm32 sign-extends to 0xFFFFFFFFFFFFF001
    a.jcc(AE, "rt:err_mmap")
    store_global(a, "d:heap_cur", RAX)
    store_global(a, "d:heap_base", RAX)
    a.mov_rr(RDX, RAX)
    a.add_ri(RDX, HEAP_SIZE)
    store_global(a, "d:heap_end", RDX)
    a.call("main")
    a.mov_ri(RAX, 60)
    a.xor_rr(RDI, RDI)
    a.syscall()


def emit_std_data(a, features=frozenset(), target="linux"):
    """Emit fixed global cells, byte strings and static string objects.

    `target="windows"` additionally emits the Win32 static buffers and Win32
    C strings used by winrt.py (appended after the shared data, so the Linux
    image is unchanged byte for byte).
    """
    a.align(8)
    a.label("d:heap_cur"); a.emit(b"\x00" * 8)
    a.label("d:heap_end"); a.emit(b"\x00" * 8)
    a.label("d:heap_base"); a.emit(b"\x00" * 8)
    a.label("d:pools"); a.emit(b"\x00" * (8 * POOL_N))
    a.label("d:psizes")
    for sz in POOL_SIZES:
        a.emit(struct.pack("<Q", sz))
    a.label("d:argc"); a.emit(b"\x00" * 8)
    a.label("d:argv"); a.emit(b"\x00" * 8)
    a.label("d:envp"); a.emit(b"\x00" * 8)
    a.label("d:scratch"); a.emit(b"\x00" * 8)
    a.label("d:run_code"); a.emit(b"\x00" * 8)
    a.label("d:pipefd"); a.emit(b"\x00" * 8)
    a.label("d:wstatus"); a.emit(b"\x00" * 8)
    a.label("d:numbuf"); a.emit(b"\x00" * 64)
    a.label("d:iobuf"); a.emit(b"\x00" * IOBUF_SIZE)
    a.label("d:resp"); a.emit(b"\x00" * 8)
    a.label("d:resp2"); a.emit(b"\x00" * 8)
    a.label("d:req"); a.emit(b"\x00" * 8)
    a.label("d:ipval"); a.emit(b"\x00" * 8)
    a.label("d:nameserver"); a.emit(b"\x00" * 8)
    a.label("d:sockaddr"); a.emit(b"\x00" * 16)
    a.label("d:timespec"); a.emit(b"\x00" * 16)
    a.label("d:cwdbuf"); a.emit(b"\x00" * 4096)
    a.label("d:dentsbuf"); a.emit(b"\x00" * 4096)
    a.label("d:resbuf"); a.emit(b"\x00" * 4096)
    a.label("d:dnsbuf"); a.emit(b"\x00" * 512)
    a.label("d:dnsbuf2"); a.emit(b"\x00" * 512)
    a.label("d:sockaddr2"); a.emit(b"\x00" * 16)
    a.label("d:addrlen"); a.emit(b"\x00" * 8)
    a.label("d:timeval"); a.emit(b"\x00" * 16)
    a.label("d:sockopt"); a.emit(b"\x00" * 8)
    a.label("d:raw"); a.emit(b"\x00" * 8)
    a.label("d:err_pc"); a.emit(b"\x00" * 8)
    a.label("d:err_rsp"); a.emit(b"\x00" * 8)
    a.label("d:err_rbp"); a.emit(b"\x00" * 8)
    a.label("d:err_msg"); a.emit(b"\x00" * 8)
    a.label("d:err_msglen"); a.emit(b"\x00" * 8)
    for name, raw in STD_STRINGS.items():
        a.label(name)
        a.emit(raw)
    a.align(8)
    for name, text in (("d:obj_true", "True"), ("d:obj_false", "False"),
                       ("d:obj_none", "None"), ("d:obj_empty", ""),
                       ("d:obj_out", "out"), ("d:obj_code", "code"),
                       ("d:obj_body", "body"), ("d:obj_get", "GET "),
                       ("d:obj_http1", " HTTP/1.0\r\nHost: "),
                       ("d:obj_conn", "\r\nConnection: close\r\n\r\n"),
                       ("d:obj_crlf2", "\r\n\r\n"),
                       ("d:obj_resolv", "/etc/resolv.conf"),
                       ("d:obj_ns", "nameserver "),
                       ("d:obj_dot", "."),
                       ("d:obj_slash", "/"),
                       ("d:obj_post", "POST "),
                       ("d:obj_clen", "\r\nContent-Length: "),
                       ("d:obj_data", "data"),
                       ("d:obj_host", "host")):
        a.label(name)
        b = text.encode()
        start = a.here()
        # object header: type, len, cap, data ptr (= self + 32)
        a.emit(struct.pack("<QQQQ", TYPE_STR, len(b), len(b), start + OBJ_HDR))
        a.emit(b)
        a.align(8)
    if target == "windows":
        try:
            from . import winrt
        except ImportError:            # pragma: no cover - imported as a script
            import winrt
        winrt.emit_win_data(a)
