"""
Larkfly runtime -- native Windows (PE32+ x64) OS adaptation layer.

The language runtime in runtime.py is shared byte-for-byte between the Linux
ELF64 and the Windows PE64 targets.  Only the OS boundary changes, and all of
that Windows-specific machine code is emitted here:

  * ``rt:win_syscall`` -- a Windows implementation of the Linux x86-64 syscall
    ABI.  ``Asm.syscall()`` emits ``call rt:win_syscall`` when the target is
    "windows".  The shim receives (rax = number, rdi/rsi/rdx/r10/r8/r9 = args
    1..6) and returns a Linux-style result in rax (small negative errno on
    failure).  Every register except rax, rcx and r11 is preserved, which is
    exactly what the runtime's Linux syscall call sites assume.
  * ``rt:win_args`` / ``rt:win_getenv`` / ``rt:win_run`` -- replacements for
    the Linux-only argv/envp/exec implementations of args()/env()/run().
  * static Win32 buffers and C strings, emitted by ``emit_win_data``.

Win64 ABI notes used throughout: integer arguments go in rcx, rdx, r8, r9 and
then at [rsp+32], [rsp+40], ...; rsp must be 16-byte aligned at the call and the
caller owns a 32-byte shadow area at [rsp..rsp+31].  rbx, rbp, rdi, rsi and
r12-r15 are callee-saved; rax, rcx, rdx and r8-r11 are volatile.

No generated code calls a Win32 API directly: only the shim and the routines
below do, and each of them sets up alignment/shadow space itself.
"""

try:
    from .asm import *
    from . import runtime as _rt
except ImportError:                      # pragma: no cover - imported as a script
    from asm import *
    import runtime as _rt

K32 = "KERNEL32.dll"
WS2 = "WS2_32.dll"

# Linux x86-64 syscall argument registers (arg1..arg6), parked in Win64
# nonvolatile registers across API calls inside the shim.  r13 is the shim's
# stack anchor; rsi is a free nonvolatile scratch.
A1 = RBX
A2 = RBP
A3 = R12
A4 = R14
A5 = R15
A6 = RDI

# Layout constants.
DIR_ENTRY = 32          # d:win_dir entry: +0 find handle, +8 fake fd, +16 state
DIR_MAX = 16
VIEW_ENTRY = 32         # d:win_views entry: +0 file handle, +8 view, +16 length
VIEW_MAX = 16
SOCK_MAX = 64
FIND_DATA_SIZE = 592    # generous WIN32_FIND_DATA(A) buffer; cFileName @ +44
FAKE_FD_BASE = 0x7F000000
CMD_BUF_SIZE = 16384
TOK_BUF_SIZE = 4096
PATH_BUF_SIZE = 2048

# Linux open(2) flags used by the runtime.
O_WRONLY = 0x1
O_RDWR = 0x2
O_CREAT = 0x40
O_TRUNC = 0x200
O_APPEND = 0x400
O_DIRECTORY = 0x10000

# --- register helpers ------------------------------------------------------

def _push(a, *regs):
    for r in regs:
        a.push_r(r)


def _pop(a, *regs):
    for r in reversed(regs):
        a.pop_r(r)


def _prologue(a, frame=0x80):
    """Save every register we may use, then build an aligned API-ready frame.

    Entry rsp can have any alignment (generated code follows no ABI); after
    this prologue rsp is 16-byte aligned and [rsp..rsp+frame) is available
    (shadow space + stack arguments), so any WinAPI call can be made directly.
    rbp is the anchor used by _unprologue.
    """
    a.push_r(RBX)
    a.push_r(RBP)
    a.push_r(RDI)
    a.push_r(RSI)
    a.push_r(R12)
    a.push_r(R13)
    a.push_r(R14)
    a.push_r(R15)
    a.mov_rr(RBP, RSP)
    a.and_ri(RSP, -16)
    a.sub_ri(RSP, frame)


def _unprologue(a):
    """Restore rsp and the callee-saved registers (no ret)."""
    a.mov_rr(RSP, RBP)
    a.pop_r(R15)
    a.pop_r(R14)
    a.pop_r(R13)
    a.pop_r(R12)
    a.pop_r(RSI)
    a.pop_r(RDI)
    a.pop_r(RBP)
    a.pop_r(RBX)


def _epilogue(a):
    _unprologue(a)
    a.ret()


def _low32(a, dst, src):
    """dst = zero-extended low 32 bits of src."""
    if dst != src:
        a.mov_rr(dst, src)
    a.shl_ri(dst, 32)
    a.shr_ri(dst, 32)


def _s32(a, dst, src):
    """dst = sign-extended low 32 bits of src."""
    if dst != src:
        a.mov_rr(dst, src)
    a.shl_ri(dst, 32)
    a.sar_ri(dst, 32)


def _test_low32(a, dst=R10):
    """Set flags from (DWORD)rax; clobbers dst."""
    _low32(a, dst, RAX)
    a.test_rr(dst, dst)


def _ret(a):
    a.jmp("rt:wsc.ret")


# ===================================================================== shim
# Linux syscall ABI -> Win32 API mapping.
#
# entry: rax=number, rdi,rsi,rdx,r10,r8,r9 = args 1..6
# exit:  rax = result (Linux convention: >= 0 success, -1..-4095 failure)
# clobbered: rax, rcx, r11 only (everything else is saved/restored)

def _shim_prologue(a):
    a.label("rt:win_syscall")
    a.push_r(RBX)
    a.push_r(RBP)
    a.push_r(RDI)
    a.push_r(RSI)
    a.push_r(R12)
    a.push_r(R13)
    a.push_r(R14)
    a.push_r(R15)
    a.push_r(RDX)
    a.push_r(R8)
    a.push_r(R9)
    a.push_r(R10)
    a.mov_rr(R13, RSP)                 # anchor (Win64 nonvolatile)
    a.and_ri(RSP, -16)
    a.sub_ri(RSP, 0x50)                # shadow 32 + 6 stack args
    # Park the syscall arguments in Win64-nonvolatile registers.
    a.mov_rr(RBX, RDI)                 # a1
    a.mov_rr(RBP, RSI)                 # a2
    a.mov_rr(R12, RDX)                 # a3
    a.mov_rr(R14, R10)                 # a4
    a.mov_rr(R15, R8)                  # a5
    a.mov_rr(RDI, R9)                  # a6
    a.mov_rr(RSI, RAX)                 # syscall number


def _shim_epilogue(a):
    a.label("rt:wsc.ret")
    a.mov_rr(RSP, R13)
    a.pop_r(R10)
    a.pop_r(R9)
    a.pop_r(R8)
    a.pop_r(RDX)
    a.pop_r(R15)
    a.pop_r(R14)
    a.pop_r(R13)
    a.pop_r(R12)
    a.pop_r(RSI)
    a.pop_r(RDI)
    a.pop_r(RBP)
    a.pop_r(RBX)
    a.ret()


def _shim_dispatch(a):
    nums = [0, 1, 2, 3, 8, 9, 16, 35, 41, 42, 43, 44, 45, 49, 50, 54,
            60, 79, 82, 83, 87, 173, 217, 228, 257]
    for n in nums:
        a.cmp_ri(RSI, n)
        a.jcc(E, "rt:wsc.h%d" % n)
    a.mov_ri(RAX, -38)                  # -ENOSYS
    _ret(a)


# ---- helpers called from the shim (volatile regs only, 0x28 pad for APIs) -

def _emit_wsa_helper(a):
    """Ensure Winsock is initialised (once).  rax = 0 ok / -1 failure."""
    a.label("rt:wsc.wsa")
    a.sub_ri(RSP, 0x28)
    a.mov_ri_label(R10, "d:win_wsa_done")
    a.mov_rm(R11, R10, 0)
    a.cmp_ri(R11, 0); a.jcc(NE, "rt:wsc.wsa.ok")
    a.mov_ri(RCX, 0x0202)
    a.mov_ri_label(RDX, "d:win_wsa")
    a.call_import(WS2, "WSAStartup")
    _test_low32(a)
    a.jcc(NE, "rt:wsc.wsa.fail")
    a.mov_ri_label(R11, "d:win_wsa_done")
    a.mov_mi32(R11, 0, 1)
    a.label("rt:wsc.wsa.ok")
    a.xor_rr(RAX, RAX)
    a.add_ri(RSP, 0x28)
    a.ret()
    a.label("rt:wsc.wsa.fail")
    a.mov_ri(RAX, -1)
    a.add_ri(RSP, 0x28)
    a.ret()


def _emit_sock_add(a):
    """rax = SOCKET -> rax = SOCKET registered, or -1 (table full, closed)."""
    a.label("rt:wsc.sock_add")
    a.sub_ri(RSP, 0x28)
    a.mov_ri_label(R8, "d:win_socks")
    a.xor_rr(R9, R9)
    a.mov_ri(R10, SOCK_MAX)
    a.label("rt:wsc.sock_add.scan")
    a.mov_rs(R11, R8, R9, 8)
    a.cmp_ri(R11, 0); a.jcc(E, "rt:wsc.sock_add.free")
    a.add_ri(R9, 1); a.cmp_rr(R9, R10); a.jcc(L, "rt:wsc.sock_add.scan")
    # table full: close the new socket and fail
    a.mov_rr(RCX, RAX)
    a.call_import(WS2, "closesocket")
    a.mov_ri(RAX, -1)
    a.add_ri(RSP, 0x28)
    a.ret()
    a.label("rt:wsc.sock_add.free")
    a.mov_sr(R8, R9, RAX, 8)
    a.add_ri(RSP, 0x28)
    a.ret()


def _emit_sock_find(a):
    """r10 = fd -> rax = 1 if it is a registered socket, else 0."""
    a.label("rt:wsc.sock_find")
    a.mov_ri_label(R8, "d:win_socks")
    a.xor_rr(R9, R9)
    a.mov_ri(R11, SOCK_MAX)
    a.label("rt:wsc.sock_find.scan")
    a.mov_rs(RAX, R8, R9, 8)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:wsc.sock_find.nf")
    a.cmp_rr(RAX, R10); a.jcc(E, "rt:wsc.sock_find.yes")
    a.label("rt:wsc.sock_find.nf")
    a.add_ri(R9, 1); a.cmp_rr(R9, R11); a.jcc(L, "rt:wsc.sock_find.scan")
    a.xor_rr(RAX, RAX)
    a.ret()
    a.label("rt:wsc.sock_find.yes")
    a.mov_ri(RAX, 1)
    a.ret()


def _emit_sock_remove(a):
    """r10 = fd -> rax = 1 if it was a registered socket (now cleared), else 0."""
    a.label("rt:wsc.sock_remove")
    a.mov_ri_label(R8, "d:win_socks")
    a.xor_rr(R9, R9)
    a.mov_ri(R11, SOCK_MAX)
    a.label("rt:wsc.sock_remove.scan")
    a.mov_rs(RAX, R8, R9, 8)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:wsc.sock_remove.nf")
    a.cmp_rr(RAX, R10); a.jcc(E, "rt:wsc.sock_remove.yes")
    a.label("rt:wsc.sock_remove.nf")
    a.add_ri(R9, 1); a.cmp_rr(R9, R11); a.jcc(L, "rt:wsc.sock_remove.scan")
    a.xor_rr(RAX, RAX)
    a.ret()
    a.label("rt:wsc.sock_remove.yes")
    a.xor_rr(RCX, RCX)
    a.mov_sr(R8, R9, RCX, 8)
    a.mov_ri(RAX, 1)
    a.ret()


# ---- read(0) / write(1) ---------------------------------------------------

def _shim_read(a):
    a.label("rt:wsc.h0")
    a.cmp_ri(A1, 0); a.jcc(E, "rt:wsc.r0")
    a.cmp_ri(A1, 1); a.jcc(E, "rt:wsc.r1")
    a.cmp_ri(A1, 2); a.jcc(E, "rt:wsc.r2")
    a.mov_rr(R10, A1)
    a.call("rt:wsc.sock_find")
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:wsc.rfile")
    # socket -> recv(s, buf, len, 0)
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, A2)
    a.mov_rr(R8, A3)
    a.xor_rr(R9, R9)
    a.call_import(WS2, "recv")
    _s32(a, R10, RAX)
    a.mov_rr(RAX, R10)
    _ret(a)
    a.label("rt:wsc.r0"); a.mov_ri(RCX, -10); a.jmp("rt:wsc.rhandle")
    a.label("rt:wsc.r1"); a.mov_ri(RCX, -11); a.jmp("rt:wsc.rhandle")
    a.label("rt:wsc.r2"); a.mov_ri(RCX, -12); a.jmp("rt:wsc.rhandle")
    a.label("rt:wsc.rfile")
    a.mov_rr(RCX, A1)
    a.label("rt:wsc.rhandle")
    a.mov_rr(RDX, A2)
    a.mov_rr(R8, A3)
    a.mov_ri_label(R9, "d:win_num")
    a.mov_mi32(R9, 0, 0)
    a.mov_mi32(RSP, 32, 0)             # lpOverlapped
    a.call_import(K32, "ReadFile")
    _test_low32(a)
    a.jcc(E, "rt:wsc.rfail")
    a.mov_ri_label(R10, "d:win_num")
    a.mov_rm(RAX, R10, 0)
    _low32(a, R10, RAX)
    a.mov_rr(RAX, R10)
    _ret(a)
    a.label("rt:wsc.rfail")
    a.mov_ri(RAX, -1)
    _ret(a)


def _shim_write(a):
    a.label("rt:wsc.h1")
    a.cmp_ri(A1, 0); a.jcc(E, "rt:wsc.w0")
    a.cmp_ri(A1, 1); a.jcc(E, "rt:wsc.w1")
    a.cmp_ri(A1, 2); a.jcc(E, "rt:wsc.w2")
    a.mov_rr(R10, A1)
    a.call("rt:wsc.sock_find")
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:wsc.wfile")
    # socket -> send(s, buf, len, 0)
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, A2)
    a.mov_rr(R8, A3)
    a.xor_rr(R9, R9)
    a.call_import(WS2, "send")
    _s32(a, R10, RAX)
    a.mov_rr(RAX, R10)
    _ret(a)
    a.label("rt:wsc.w0"); a.mov_ri(RCX, -10); a.jmp("rt:wsc.whandle")
    a.label("rt:wsc.w1"); a.mov_ri(RCX, -11); a.jmp("rt:wsc.whandle")
    a.label("rt:wsc.w2"); a.mov_ri(RCX, -12); a.jmp("rt:wsc.whandle")
    a.label("rt:wsc.wfile")
    a.mov_rr(RCX, A1)
    a.label("rt:wsc.whandle")
    a.mov_rr(RDX, A2)
    a.mov_rr(R8, A3)
    a.mov_ri_label(R9, "d:win_num")
    a.mov_mi32(R9, 0, 0)
    a.mov_mi32(RSP, 32, 0)             # lpOverlapped
    a.call_import(K32, "WriteFile")
    _test_low32(a)
    a.jcc(E, "rt:wsc.wfail")
    a.mov_ri_label(R10, "d:win_num")
    a.mov_rm(RAX, R10, 0)
    _low32(a, R10, RAX)
    a.mov_rr(RAX, R10)
    _ret(a)
    a.label("rt:wsc.wfail")
    a.mov_ri(RAX, -1)
    _ret(a)


# ---- open(2) / openat(257) ------------------------------------------------

def _shim_open(a):
    a.label("rt:wsc.h2")
    a.jmp("rt:wsc.open")
    a.label("rt:wsc.h257")
    # openat(dirfd, path, flags, mode): ignore dirfd
    a.mov_rr(A1, A2)                   # rbx = path (was rbp)
    a.mov_rr(A2, A3)                   # rbp = flags (was r12)
    a.jmp("rt:wsc.open")

    a.label("rt:wsc.open")             # A1=path, A2=flags
    a.mov_rr(RCX, A1)
    a.call_import(K32, "GetFileAttributesA")
    a.mov_rr(R10, RAX)
    a.shl_ri(R10, 32); a.sar_ri(R10, 32)
    a.cmp_ri(R10, -1); a.jcc(E, "rt:wsc.open.notdir")
    a.mov_rr(R11, R10)
    a.and_ri(R11, 0x10)                # FILE_ATTRIBUTE_DIRECTORY
    a.cmp_ri(R11, 0); a.jcc(NE, "rt:wsc.open.dir")
    a.jmp("rt:wsc.open.notdir")

    # ---- directory: hand out a synthetic fd backed by FindFirstFileA ----
    a.label("rt:wsc.open.dir")
    a.mov_ri_label(R8, "d:win_dir")
    a.xor_rr(R9, R9)
    a.mov_ri(R10, DIR_MAX)
    a.label("rt:wsc.open.dirscan")
    a.mov_rr(R11, R9); a.shl_ri(R11, 5); a.add_rr(R11, R8)
    a.mov_rm(RAX, R11, 16)             # state
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:wsc.open.dirfree")
    a.add_ri(R9, 1); a.cmp_rr(R9, R10); a.jcc(L, "rt:wsc.open.dirscan")
    a.mov_ri(RAX, -1)
    _ret(a)
    a.label("rt:wsc.open.dirfree")
    a.mov_rr(R12, R9)                  # entry index (A3 dead from here)
    # pattern = path + "\*" (or "*" if the path already ends with a separator)
    a.mov_ri_label(R11, "d:win_path")
    a.xor_rr(RCX, RCX)
    a.label("rt:wsc.open.pcopy")
    a.movzx8_rs(RDX, A1, RCX)
    a.cmp_ri(RDX, 0); a.jcc(E, "rt:wsc.open.pdone")
    a.cmp_ri(RCX, PATH_BUF_SIZE - 8); a.jcc(GE, "rt:wsc.open.pdone")
    a.mov8_sr(R11, RCX, RDX, 1)
    a.add_ri(RCX, 1)
    a.jmp("rt:wsc.open.pcopy")
    a.label("rt:wsc.open.pdone")
    a.cmp_ri(RCX, 0); a.jcc(E, "rt:wsc.open.pbs")
    a.mov_rr(RDX, RCX); a.sub_ri(RDX, 1)
    a.movzx8_rs(RAX, R11, RDX)
    a.cmp_ri(RAX, 92); a.jcc(E, "rt:wsc.open.pstar")    # backslash
    a.cmp_ri(RAX, 47); a.jcc(E, "rt:wsc.open.pstar")    # slash
    a.label("rt:wsc.open.pbs")
    a.mov_ri(RAX, 92); a.mov8_sr(R11, RCX, RAX, 1); a.add_ri(RCX, 1)
    a.label("rt:wsc.open.pstar")
    a.mov_ri(RAX, 42); a.mov8_sr(R11, RCX, RAX, 1); a.add_ri(RCX, 1)   # '*'
    a.xor_rr(RAX, RAX); a.mov8_sr(R11, RCX, RAX, 1)
    a.mov_ri_label(RCX, "d:win_path")
    a.mov_ri_label(RDX, "d:win_finddata")
    a.call_import(K32, "FindFirstFileA")
    a.cmp_ri(RAX, -1); a.jcc(E, "rt:wsc.open.dirfail")
    a.mov_ri_label(R8, "d:win_dir")
    a.mov_rr(R9, R12); a.shl_ri(R9, 5); a.add_rr(R9, R8)
    a.mov_mr(R9, 0, RAX)               # find handle
    a.mov_ri(R11, FAKE_FD_BASE)
    a.mov_rr(R10, R12); a.shl_ri(R10, 3); a.add_rr(R10, R11)
    a.mov_mr(R9, 8, R10)               # fake fd
    a.mov_ri(R11, 1); a.mov_mr(R9, 16, R11)   # state: first entry pending
    a.mov_rr(RAX, R10)
    _ret(a)
    a.label("rt:wsc.open.dirfail")
    a.mov_ri(RAX, -1)
    _ret(a)

    # ---- regular file: CreateFileA ----
    a.label("rt:wsc.open.notdir")
    a.mov_rr(R10, A2)
    a.and_ri(R10, O_DIRECTORY)
    a.cmp_ri(R10, 0); a.jcc(NE, "rt:wsc.open.fail")      # not a directory
    # access rights from the Linux open flags (R14)
    a.mov_rr(R10, A2)
    a.and_ri(R10, O_APPEND)
    a.cmp_ri(R10, 0); a.jcc(E, "rt:wsc.open.noapp")
    # O_APPEND: FILE_APPEND_DATA makes every write append.  It must NOT be
    # combined with GENERIC_WRITE: with GENERIC_WRITE the file pointer starts
    # at 0 and the first write would overwrite the existing bytes.
    a.mov_ri(R14, 4)                                           # FILE_APPEND_DATA
    a.mov_rr(R10, A2)
    a.and_ri(R10, 3)
    a.cmp_ri(R10, 1); a.jcc(E, "rt:wsc.open.accdone")          # O_WRONLY
    a.mov_ri(R10, 0x80000000)                                  # + GENERIC_READ
    a.or_rr(R14, R10)
    a.jmp("rt:wsc.open.accdone")
    a.label("rt:wsc.open.noapp")
    a.mov_rr(R10, A2)
    a.and_ri(R10, 3)
    a.cmp_ri(R10, 0); a.jcc(E, "rt:wsc.open.accro")
    a.cmp_ri(R10, 1); a.jcc(E, "rt:wsc.open.accwo")
    a.mov_ri(R14, 0xC0000000); a.jmp("rt:wsc.open.accdone")   # READ|WRITE
    a.label("rt:wsc.open.accro")
    a.mov_ri(R14, 0x80000000); a.jmp("rt:wsc.open.accdone")   # GENERIC_READ
    a.label("rt:wsc.open.accwo")
    a.mov_ri(R14, 0x40000000)                                  # GENERIC_WRITE
    a.label("rt:wsc.open.accdone")
    # disposition from O_CREAT / O_TRUNC (R15)
    a.mov_rr(R10, A2)
    a.and_ri(R10, O_CREAT)
    a.cmp_ri(R10, 0); a.jcc(E, "rt:wsc.open.dopen")
    a.mov_rr(R10, A2)
    a.and_ri(R10, O_TRUNC)
    a.cmp_ri(R10, 0); a.jcc(NE, "rt:wsc.open.dalways")
    a.mov_ri(R15, 4); a.jmp("rt:wsc.open.ddone")               # OPEN_ALWAYS
    a.label("rt:wsc.open.dalways")
    a.mov_ri(R15, 2); a.jmp("rt:wsc.open.ddone")               # CREATE_ALWAYS
    a.label("rt:wsc.open.dopen")
    a.mov_ri(R15, 3)                                           # OPEN_EXISTING
    a.label("rt:wsc.open.ddone")
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, R14)
    a.mov_ri(R8, 3)                    # FILE_SHARE_READ|FILE_SHARE_WRITE
    a.xor_rr(R9, R9)
    a.mov_mr(RSP, 32, R15)             # dwCreationDisposition
    a.mov_ri(R10, 0x80)                # FILE_ATTRIBUTE_NORMAL
    a.mov_mr(RSP, 40, R10)
    a.mov_mi32(RSP, 48, 0)             # hTemplateFile = NULL
    a.call_import(K32, "CreateFileA")
    a.cmp_ri(RAX, -1); a.jcc(E, "rt:wsc.open.fail")
    _ret(a)
    a.label("rt:wsc.open.fail")
    a.mov_ri(RAX, -1)
    _ret(a)


# ---- close(3) -------------------------------------------------------------

def _shim_close(a):
    a.label("rt:wsc.h3")
    # synthetic directory fd? (FAKE_FD_BASE <= fd < FAKE_FD_BASE + 8*DIR_MAX)
    a.cmp_ri(A1, FAKE_FD_BASE); a.jcc(L, "rt:wsc.cl.notdir")
    a.cmp_ri(A1, FAKE_FD_BASE + 8 * DIR_MAX); a.jcc(GE, "rt:wsc.cl.notdir")
    a.mov_rr(R9, A1)
    a.mov_ri(R10, FAKE_FD_BASE)
    a.sub_rr(R9, R10); a.shr_ri(R9, 3)
    a.mov_ri_label(R8, "d:win_dir")
    a.mov_rr(R11, R9); a.shl_ri(R11, 5); a.add_rr(R11, R8)
    a.mov_rm(R10, R11, 8)
    a.cmp_rr(R10, A1); a.jcc(NE, "rt:wsc.cl.notdir")
    a.mov_rm(RCX, R11, 0)              # find handle
    a.mov_ri(R10, 0)
    a.mov_mr(R11, 0, R10)
    a.mov_mr(R11, 8, R10)
    a.mov_mr(R11, 16, R10)
    a.call_import(K32, "FindClose")
    a.xor_rr(RAX, RAX)
    _ret(a)
    a.label("rt:wsc.cl.notdir")
    # registered socket?
    a.mov_rr(R10, A1)
    a.call("rt:wsc.sock_remove")
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:wsc.cl.notsock")
    a.mov_rr(RCX, A1)
    a.call_import(WS2, "closesocket")
    _s32(a, R10, RAX)
    a.cmp_ri(R10, 0); a.jcc(NE, "rt:wsc.cl.fail")
    a.xor_rr(RAX, RAX)
    _ret(a)
    a.label("rt:wsc.cl.notsock")
    # file with a mapped view attached? flush + unmap before closing
    a.mov_ri_label(R8, "d:win_views")
    a.xor_rr(R9, R9)
    a.mov_ri(R10, VIEW_MAX)
    a.label("rt:wsc.cl.vscan")
    a.mov_rr(R11, R9); a.shl_ri(R11, 5); a.add_rr(R11, R8)
    a.mov_rm(RAX, R11, 0)
    a.cmp_rr(RAX, A1); a.jcc(E, "rt:wsc.cl.vflush")
    a.add_ri(R9, 1); a.cmp_rr(R9, R10); a.jcc(L, "rt:wsc.cl.vscan")
    a.jmp("rt:wsc.cl.handle")
    a.label("rt:wsc.cl.vflush")
    a.mov_rr(R12, R11)                 # entry ptr (A3 dead)
    a.mov_rm(RCX, R12, 8)
    a.mov_rm(RDX, R12, 16)
    a.call_import(K32, "FlushViewOfFile")
    a.mov_rm(RCX, R12, 8)
    a.call_import(K32, "UnmapViewOfFile")
    a.mov_ri(R10, 0)
    a.mov_mr(R12, 0, R10)
    a.mov_mr(R12, 8, R10)
    a.mov_mr(R12, 16, R10)
    a.label("rt:wsc.cl.handle")
    a.mov_rr(RCX, A1)
    a.call_import(K32, "CloseHandle")
    _test_low32(a)
    a.jcc(E, "rt:wsc.cl.fail")
    a.xor_rr(RAX, RAX)
    _ret(a)
    a.label("rt:wsc.cl.fail")
    a.mov_ri(RAX, -1)
    _ret(a)


# ---- lseek(8) / mmap(9) / ioctl(16) / nanosleep(35) -----------------------

def _shim_lseek(a):
    a.label("rt:wsc.h8")
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, A2)
    a.mov_ri_label(R8, "d:win_num")
    a.mov_mi32(R8, 0, 0)
    a.mov_rr(R9, A3)
    a.call_import(K32, "SetFilePointerEx")
    _test_low32(a)
    a.jcc(E, "rt:wsc.ls.fail")
    a.mov_ri_label(R10, "d:win_num")
    a.mov_rm(RAX, R10, 0)
    _ret(a)
    a.label("rt:wsc.ls.fail")
    a.mov_ri(RAX, -1)
    _ret(a)


def _shim_mmap(a):
    a.label("rt:wsc.h9")
    # A1=addr A2=len A3=prot A4=flags A5=fd A6=off
    a.cmp_ri(A5, -1); a.jcc(NE, "rt:wsc.mmap.file")
    # anonymous: VirtualAlloc(NULL, len, MEM_COMMIT|MEM_RESERVE, PAGE_READWRITE)
    a.xor_rr(RCX, RCX)
    a.mov_rr(RDX, A2)
    a.mov_ri(R8, 0x3000)
    a.mov_ri(R9, 4)
    a.call_import(K32, "VirtualAlloc")
    a.test_rr(RAX, RAX); a.jcc(E, "rt:wsc.mmap.oom")
    _ret(a)
    a.label("rt:wsc.mmap.oom")
    a.mov_ri(RAX, -12)
    _ret(a)

    a.label("rt:wsc.mmap.file")
    a.mov_rr(R10, A3)
    a.and_ri(R10, 2)                   # PROT_WRITE?
    a.cmp_ri(R10, 0); a.jcc(E, "rt:wsc.mmap.ro")
    a.mov_ri(RBX, 4)                   # PAGE_READWRITE
    a.mov_ri(R14, 6)                   # FILE_MAP_READ | FILE_MAP_WRITE
    a.jmp("rt:wsc.mmap.mk")
    a.label("rt:wsc.mmap.ro")
    a.mov_ri(RBX, 2)                   # PAGE_READONLY
    a.mov_ri(R14, 4)                   # FILE_MAP_READ (0x0004, not FILE_MAP_WRITE)
    a.label("rt:wsc.mmap.mk")
    a.mov_rr(RCX, A5)                  # hFile
    a.xor_rr(RDX, RDX)                 # lpAttributes
    a.mov_rr(R8, RBX)                  # flProtect
    a.xor_rr(R9, R9)                   # dwMaximumSizeHigh
    a.mov_mi32(RSP, 32, 0)             # dwMaximumSizeLow (0 = file size)
    a.mov_mi32(RSP, 40, 0)             # lpName
    a.call_import(K32, "CreateFileMappingA")
    a.test_rr(RAX, RAX); a.jcc(E, "rt:wsc.mmap.err")
    a.mov_rr(R12, RAX)                 # hMap (A3 dead)
    # first try the requested view length
    a.mov_rr(RCX, R12)
    a.mov_rr(RDX, R14)
    a.mov_rr(R8, A6); a.shr_ri(R8, 32)
    a.mov_rr(R9, A6); a.shl_ri(R9, 32); a.shr_ri(R9, 32)
    a.mov_mr(RSP, 32, A2)
    a.call_import(K32, "MapViewOfFile")
    a.test_rr(RAX, RAX); a.jcc(E, "rt:wsc.mmap.retry0")
    a.mov_rr(R14, RAX)
    a.jmp("rt:wsc.mmap.got")
    a.label("rt:wsc.mmap.retry0")
    # a view longer than the file is rejected; map to EOF instead (the last
    # page is still accessible and zero-filled past EOF, like mmap on Linux)
    a.mov_rr(RCX, R12)
    a.mov_rr(RDX, R14)
    a.mov_rr(R8, A6); a.shr_ri(R8, 32)
    a.mov_rr(R9, A6); a.shl_ri(R9, 32); a.shr_ri(R9, 32)
    a.mov_mi32(RSP, 32, 0)
    a.call_import(K32, "MapViewOfFile")
    a.test_rr(RAX, RAX); a.jcc(E, "rt:wsc.mmap.maperr")
    a.mov_rr(R14, RAX)
    a.xor_rr(RBP, RBP)                 # mapped length 0 => flush/unmap whole view
    a.label("rt:wsc.mmap.got")
    a.mov_rr(RCX, R12)
    a.call_import(K32, "CloseHandle")
    # record (file handle, view, length) so close() flushes and unmaps it
    a.mov_ri_label(R8, "d:win_views")
    a.xor_rr(R9, R9)
    a.mov_ri(R10, VIEW_MAX)
    a.label("rt:wsc.mmap.vscan")
    a.mov_rr(R11, R9); a.shl_ri(R11, 5); a.add_rr(R11, R8)
    a.mov_rm(RAX, R11, 0)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:wsc.mmap.vfound")
    a.add_ri(R9, 1); a.cmp_rr(R9, R10); a.jcc(L, "rt:wsc.mmap.vscan")
    a.mov_rr(RCX, R14)
    a.call_import(K32, "UnmapViewOfFile")
    a.mov_ri(RAX, -12)
    _ret(a)
    a.label("rt:wsc.mmap.vfound")
    a.mov_mr(R11, 0, A5)
    a.mov_mr(R11, 8, R14)
    a.mov_mr(R11, 16, RBP)
    a.mov_rr(RAX, R14)
    _ret(a)
    a.label("rt:wsc.mmap.maperr")
    a.mov_rr(RCX, R12)
    a.call_import(K32, "CloseHandle")
    a.label("rt:wsc.mmap.err")
    a.mov_ri(RAX, -13)
    _ret(a)


def _shim_ioctl(a):
    a.label("rt:wsc.h16")
    a.mov_ri(RAX, -25)                 # -ENOTTY: no ioctl on Windows
    _ret(a)


def _shim_nanosleep(a):
    a.label("rt:wsc.h35")
    a.mov_rm(R10, A1, 0)               # tv_sec
    a.mov_ri(R11, 1000)
    a.imul_rr(R10, R11)
    a.mov_rm(RAX, A1, 8)               # tv_nsec
    a.mov_ri(R11, 999999)
    a.add_rr(RAX, R11)
    a.xor_rr(RDX, RDX)
    a.mov_ri(RCX, 1000000)
    a.div_r(RCX)
    a.add_rr(R10, RAX)
    a.mov_rr(RCX, R10)
    a.call_import(K32, "Sleep")
    a.xor_rr(RAX, RAX)
    _ret(a)


# ---- exit(60) / getcwd(79) / rename(82) / mkdir(83) / unlink(87) ----------

def _shim_exit(a):
    a.label("rt:wsc.h60")
    a.mov_rr(RCX, A1)
    a.call_import(K32, "ExitProcess")
    a.ud2()                            # never returns


def _shim_getcwd(a):
    a.label("rt:wsc.h79")
    a.mov_rr(RCX, A2)                  # nBufferLength
    a.mov_rr(RDX, A1)                  # lpBuffer
    a.call_import(K32, "GetCurrentDirectoryA")
    _low32(a, R10, RAX)
    a.cmp_ri(R10, 0); a.jcc(E, "rt:wsc.gcw.fail")
    a.mov_rr(RAX, A1)
    _ret(a)
    a.label("rt:wsc.gcw.fail")
    a.mov_ri(RAX, -1)
    _ret(a)


def _shim_rename(a):
    a.label("rt:wsc.h82")
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, A2)
    a.call_import(K32, "MoveFileA")
    _test_low32(a); a.jcc(E, "rt:wsc.rn.fail")
    a.xor_rr(RAX, RAX)
    _ret(a)
    a.label("rt:wsc.rn.fail")
    a.mov_ri(RAX, -1)
    _ret(a)


def _shim_mkdir(a):
    a.label("rt:wsc.h83")
    a.mov_rr(RCX, A1)
    a.xor_rr(RDX, RDX)
    a.call_import(K32, "CreateDirectoryA")
    _test_low32(a); a.jcc(E, "rt:wsc.mk.fail")
    a.xor_rr(RAX, RAX)
    _ret(a)
    a.label("rt:wsc.mk.fail")
    a.mov_ri(RAX, -1)
    _ret(a)


def _shim_unlink(a):
    a.label("rt:wsc.h87")
    a.mov_rr(RCX, A1)
    a.call_import(K32, "DeleteFileA")
    _test_low32(a); a.jcc(E, "rt:wsc.un.fail")
    a.xor_rr(RAX, RAX)
    _ret(a)
    a.label("rt:wsc.un.fail")
    a.mov_ri(RAX, -1)
    _ret(a)


def _shim_ioperm(a):
    a.label("rt:wsc.h173")
    a.mov_ri(RAX, -1)                  # -EPERM
    _ret(a)


# ---- getdents64(217): one dirent per call from the open directory ----------

def _shim_getdents(a):
    a.label("rt:wsc.h217")
    # A1=fd A2=buf A3=count
    a.mov_ri_label(R8, "d:win_dir")
    a.xor_rr(R9, R9)
    a.mov_ri(R10, DIR_MAX)
    a.label("rt:wsc.gd.scan")
    a.mov_rr(R11, R9); a.shl_ri(R11, 5); a.add_rr(R11, R8)
    a.mov_rm(RAX, R11, 8)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:wsc.gd.next")
    a.cmp_rr(RAX, A1); a.jcc(E, "rt:wsc.gd.found")
    a.label("rt:wsc.gd.next")
    a.add_ri(R9, 1); a.cmp_rr(R9, R10); a.jcc(L, "rt:wsc.gd.scan")
    a.xor_rr(RAX, RAX)
    _ret(a)
    a.label("rt:wsc.gd.found")
    a.mov_rr(R15, R11)                 # entry ptr (A5 input unused here)
    a.mov_rm(RAX, R15, 16)             # state
    a.cmp_ri(RAX, 1); a.jcc(E, "rt:wsc.gd.first")
    a.cmp_ri(RAX, 2); a.jcc(NE, "rt:wsc.gd.zero")
    a.mov_rm(RCX, R15, 0)
    a.mov_ri_label(RDX, "d:win_finddata")
    a.call_import(K32, "FindNextFileA")
    _test_low32(a); a.jcc(E, "rt:wsc.gd.zero")
    a.jmp("rt:wsc.gd.build")
    a.label("rt:wsc.gd.first")
    a.mov_ri(RAX, 2)
    a.mov_mr(R15, 16, RAX)             # state: subsequent calls use FindNextFileA
    a.label("rt:wsc.gd.build")
    # finddata: dwFileAttributes @0, cFileName @44 (ANSI, NUL terminated)
    a.mov_ri_label(R8, "d:win_finddata")
    a.mov_rr(RDI, R8)
    a.add_ri(RDI, 44)
    a.xor_rr(R10, R10)                 # name length
    a.label("rt:wsc.gd.len")
    a.movzx8_rs(RAX, RDI, R10)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:wsc.gd.lend")
    a.add_ri(R10, 1)
    a.cmp_ri(R10, 259); a.jcc(L, "rt:wsc.gd.len")
    a.label("rt:wsc.gd.lend")
    # d_reclen = (19 + len + 1 + 7) & ~7
    a.mov_rr(R11, R10)
    a.add_ri(R11, 27)
    a.and_ri(R11, -8)
    a.cmp_rr(A3, R11); a.jcc(L, "rt:wsc.gd.zero")    # buffer too small
    a.xor_rr(R14, R14)                 # zero byte / value
    # zero d_ino, d_off, d_reclen and d_type bytes
    a.xor_rr(RCX, RCX)
    a.label("rt:wsc.gd.zh")
    a.cmp_ri(RCX, 19); a.jcc(GE, "rt:wsc.gd.hdr")
    a.mov8_sr(A2, RCX, R14, 1)
    a.add_ri(RCX, 1)
    a.jmp("rt:wsc.gd.zh")
    a.label("rt:wsc.gd.hdr")
    a.mov_ri(RCX, 16)
    a.mov8_sr(A2, RCX, R11, 1)         # d_reclen low
    a.mov_rr(RDX, R11); a.shr_ri(RDX, 8)
    a.mov_ri(RCX, 17)
    a.mov8_sr(A2, RCX, RDX, 1)         # d_reclen high
    a.movzx8_rm(RAX, R8, 0)            # attributes low byte
    a.mov_rr(RDX, RAX)
    a.and_ri(RDX, 0x10)
    a.mov_ri(RCX, 8)                   # DT_REG
    a.cmp_ri(RDX, 0); a.jcc(E, "rt:wsc.gd.typ")
    a.mov_ri(RCX, 4)                   # DT_DIR
    a.label("rt:wsc.gd.typ")
    a.mov_ri(RDX, 18)
    a.mov8_sr(A2, RDX, RCX, 1)
    # copy the name
    a.xor_rr(RCX, RCX)
    a.mov_ri(RDX, 19)
    a.label("rt:wsc.gd.copy")
    a.cmp_rr(RCX, R10); a.jcc(GE, "rt:wsc.gd.copyend")
    a.movzx8_rs(RAX, RDI, RCX)
    a.mov8_sr(A2, RDX, RAX, 1)
    a.add_ri(RCX, 1); a.add_ri(RDX, 1)
    a.jmp("rt:wsc.gd.copy")
    a.label("rt:wsc.gd.copyend")
    a.mov_ri(RDX, 19); a.add_rr(RDX, R10)
    a.mov8_sr(A2, RDX, R14, 1)         # NUL terminator
    a.mov_rr(RAX, R11)
    _ret(a)
    a.label("rt:wsc.gd.zero")
    a.xor_rr(RAX, RAX)
    _ret(a)


# ---- clock_gettime(228) ---------------------------------------------------

def _shim_clock_gettime(a):
    a.label("rt:wsc.h228")
    a.mov_ri_label(RCX, "d:win_ft")
    a.call_import(K32, "GetSystemTimeAsFileTime")
    a.mov_ri_label(R8, "d:win_ft")
    a.mov_rm(RAX, R8, 0)               # 100ns ticks since 1601-01-01
    a.mov_ri(R10, 116444736000000000)  # ... to the Unix epoch
    a.sub_rr(RAX, R10)
    a.xor_rr(RDX, RDX)
    a.mov_ri(RCX, 10000000)
    a.div_r(RCX)                       # rax = seconds, rdx = 100ns remainder
    a.mov_mr(A2, 0, RAX)               # tv_sec
    a.mov_ri(R10, 100)
    a.imul_rr(RDX, R10)
    a.mov_mr(A2, 8, RDX)               # tv_nsec
    a.xor_rr(RAX, RAX)
    _ret(a)


# ---- Winsock: socket(41) connect(42) accept(43) sendto(44) recvfrom(45)
#               bind(49) listen(50) setsockopt(54) --------------------------

def _shim_socket(a):
    a.label("rt:wsc.h41")
    a.call("rt:wsc.wsa")
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:wsc.sock.fail")
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, A2)
    a.mov_rr(R8, A3)
    a.call_import(WS2, "socket")
    a.cmp_ri(RAX, -1); a.jcc(E, "rt:wsc.sock.fail")   # INVALID_SOCKET
    a.call("rt:wsc.sock_add")
    _ret(a)
    a.label("rt:wsc.sock.fail")
    a.mov_ri(RAX, -1)
    _ret(a)


def _shim_connect(a):
    a.label("rt:wsc.h42")
    a.call("rt:wsc.wsa")
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:wsc.cn.fail")
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, A2)
    a.mov_rr(R8, A3)
    a.call_import(WS2, "connect")
    _s32(a, R10, RAX)
    a.cmp_ri(R10, 0); a.jcc(E, "rt:wsc.cn.ok")
    a.label("rt:wsc.cn.fail")
    a.mov_ri(RAX, -1)
    _ret(a)
    a.label("rt:wsc.cn.ok")
    a.xor_rr(RAX, RAX)
    _ret(a)


def _shim_accept(a):
    a.label("rt:wsc.h43")
    a.call("rt:wsc.wsa")
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:wsc.ac.fail")
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, A2)
    a.mov_rr(R8, A3)
    a.call_import(WS2, "accept")
    a.cmp_ri(RAX, -1); a.jcc(E, "rt:wsc.ac.fail")
    a.call("rt:wsc.sock_add")
    _ret(a)
    a.label("rt:wsc.ac.fail")
    a.mov_ri(RAX, -1)
    _ret(a)


def _shim_sendto(a):
    a.label("rt:wsc.h44")
    a.call("rt:wsc.wsa")
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:wsc.st.fail")
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, A2)
    a.mov_rr(R8, A3)
    a.mov_rr(R9, A4)
    a.mov_mr(RSP, 32, A5)              # to
    a.mov_mr(RSP, 40, A6)              # tolen
    a.call_import(WS2, "sendto")
    _s32(a, R10, RAX)
    a.mov_rr(RAX, R10)
    _ret(a)
    a.label("rt:wsc.st.fail")
    a.mov_ri(RAX, -1)
    _ret(a)


def _shim_recvfrom(a):
    a.label("rt:wsc.h45")
    a.call("rt:wsc.wsa")
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:wsc.rf.fail")
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, A2)
    a.mov_rr(R8, A3)
    a.mov_rr(R9, A4)
    a.mov_mr(RSP, 32, A5)              # from
    a.mov_mr(RSP, 40, A6)              # fromlen
    a.call_import(WS2, "recvfrom")
    _s32(a, R10, RAX)
    a.mov_rr(RAX, R10)
    _ret(a)
    a.label("rt:wsc.rf.fail")
    a.mov_ri(RAX, -1)
    _ret(a)


def _shim_bind(a):
    a.label("rt:wsc.h49")
    a.call("rt:wsc.wsa")
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:wsc.bd.fail")
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, A2)
    a.mov_rr(R8, A3)
    a.call_import(WS2, "bind")
    _s32(a, R10, RAX)
    a.cmp_ri(R10, 0); a.jcc(E, "rt:wsc.bd.ok")
    a.label("rt:wsc.bd.fail")
    a.mov_ri(RAX, -1)
    _ret(a)
    a.label("rt:wsc.bd.ok")
    a.xor_rr(RAX, RAX)
    _ret(a)


def _shim_listen(a):
    a.label("rt:wsc.h50")
    a.call("rt:wsc.wsa")
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:wsc.ln.fail")
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, A2)
    a.call_import(WS2, "listen")
    _s32(a, R10, RAX)
    a.cmp_ri(R10, 0); a.jcc(E, "rt:wsc.ln.ok")
    a.label("rt:wsc.ln.fail")
    a.mov_ri(RAX, -1)
    _ret(a)
    a.label("rt:wsc.ln.ok")
    a.xor_rr(RAX, RAX)
    _ret(a)


def _shim_setsockopt(a):
    a.label("rt:wsc.h54")
    # A1=s A2=level A3=optname A4=optval A5=optlen
    a.call("rt:wsc.wsa")
    a.cmp_ri(RAX, 0); a.jcc(L, "rt:wsc.so.fail")
    # Linux SOL_SOCKET (1) -> Winsock SOL_SOCKET (0xFFFF)
    a.mov_rr(R10, A2)
    a.cmp_ri(R10, 1); a.jcc(NE, "rt:wsc.so.lv")
    a.mov_ri(R10, 0xFFFF)
    a.label("rt:wsc.so.lv")
    a.mov_rr(A2, R10)
    a.cmp_ri(R10, 0xFFFF); a.jcc(NE, "rt:wsc.so.call")
    # Linux option names -> Winsock option names
    a.cmp_ri(A3, 2); a.jcc(NE, "rt:wsc.so.t20")
    a.mov_ri(A3, 4)                    # SO_REUSEADDR
    a.jmp("rt:wsc.so.call")
    a.label("rt:wsc.so.t20")
    a.cmp_ri(A3, 20); a.jcc(E, "rt:wsc.so.rcv")     # SO_RCVTIMEO
    a.cmp_ri(A3, 21); a.jcc(E, "rt:wsc.so.snd")     # SO_SNDTIMEO
    a.jmp("rt:wsc.so.call")
    a.label("rt:wsc.so.rcv")
    a.mov_ri(A3, 0x1006)
    a.jmp("rt:wsc.so.to")
    a.label("rt:wsc.so.snd")
    a.mov_ri(A3, 0x1005)
    a.label("rt:wsc.so.to")
    # Linux timeval {sec, usec} -> Windows DWORD milliseconds in d:win_ms
    a.mov_rm(R10, A4, 0)
    a.mov_ri(R11, 1000)
    a.imul_rr(R10, R11)
    a.mov_rm(RAX, A4, 8)
    a.xor_rr(RDX, RDX)
    a.mov_ri(RCX, 1000)
    a.div_r(RCX)
    a.add_rr(R10, RAX)
    a.mov_ri_label(RDI, "d:win_ms")
    a.mov_mr(RDI, 0, R10)
    a.mov_rr(A4, RDI)
    a.mov_ri(A5, 4)
    a.label("rt:wsc.so.call")
    a.mov_rr(RCX, A1)
    a.mov_rr(RDX, A2)
    a.mov_rr(R8, A3)
    a.mov_rr(R9, A4)
    a.mov_mr(RSP, 32, A5)
    a.call_import(WS2, "setsockopt")
    _s32(a, R10, RAX)
    a.cmp_ri(R10, 0); a.jcc(E, "rt:wsc.so.ok")
    a.label("rt:wsc.so.fail")
    a.mov_ri(RAX, -1)
    _ret(a)
    a.label("rt:wsc.so.ok")
    a.xor_rr(RAX, RAX)
    _ret(a)


def emit_win_syscall(a):
    """Emit the Linux-syscall shim (rt:win_syscall) and its helpers."""
    _shim_prologue(a)
    _shim_dispatch(a)
    _shim_read(a)
    _shim_write(a)
    _shim_open(a)
    _shim_close(a)
    _shim_lseek(a)
    _shim_mmap(a)
    _shim_ioctl(a)
    _shim_nanosleep(a)
    _shim_socket(a)
    _shim_connect(a)
    _shim_accept(a)
    _shim_sendto(a)
    _shim_recvfrom(a)
    _shim_bind(a)
    _shim_listen(a)
    _shim_setsockopt(a)
    _shim_exit(a)
    _shim_getcwd(a)
    _shim_rename(a)
    _shim_mkdir(a)
    _shim_unlink(a)
    _shim_ioperm(a)
    _shim_getdents(a)
    _shim_clock_gettime(a)
    _shim_epilogue(a)
    _emit_wsa_helper(a)
    _emit_sock_add(a)
    _emit_sock_find(a)
    _emit_sock_remove(a)


# ============================================================ Windows routines

def _emit_win_args(a):
    """rt:args for Windows: parse GetCommandLineA() into a list of strings.

    Separators are spaces and tabs; double quotes group a token, and "" inside
    a quoted token is a literal quote.  argv[0] is the program path (the
    command line's first token), matching the Linux argv layout.
    """
    a.label("rt:win_args")
    _prologue(a, 0x80)
    a.call_import(K32, "GetCommandLineA")
    a.mov_rr(R12, RAX)                 # cursor into the command line
    a.mov_ri(RDI, 8)
    a.call("rt:make_list")
    a.mov_rr(R13, RAX)                 # tagged result list
    a.label("rt:win_args.outer")
    a.movzx8_rm(RAX, R12, 0)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:win_args.done")
    a.cmp_ri(RAX, 32); a.jcc(E, "rt:win_args.skip")
    a.cmp_ri(RAX, 9); a.jcc(NE, "rt:win_args.tok")
    a.label("rt:win_args.skip")
    a.add_ri(R12, 1)
    a.jmp("rt:win_args.outer")
    a.label("rt:win_args.tok")
    a.xor_rr(R14, R14)                 # token length
    a.xor_rr(RBX, RBX)                 # in_quote flag
    a.mov_ri_label(R11, "d:win_tok")   # token scratch buffer
    a.label("rt:win_args.tloop")
    a.movzx8_rm(RAX, R12, 0)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:win_args.tend")
    a.test_rr(RBX, RBX); a.jcc(NE, "rt:win_args.quoted")
    a.cmp_ri(RAX, 32); a.jcc(E, "rt:win_args.tend")
    a.cmp_ri(RAX, 9); a.jcc(E, "rt:win_args.tend")
    a.cmp_ri(RAX, 34); a.jcc(E, "rt:win_args.openq")
    a.jmp("rt:win_args.put")
    a.label("rt:win_args.openq")
    a.mov_ri(RBX, 1)
    a.add_ri(R12, 1)
    a.jmp("rt:win_args.tloop")
    a.label("rt:win_args.quoted")
    a.cmp_ri(RAX, 34); a.jcc(NE, "rt:win_args.put")
    a.movzx8_rm(RCX, R12, 1)
    a.cmp_ri(RCX, 34); a.jcc(NE, "rt:win_args.closeq")
    # "" inside a quoted token is a literal quote
    a.mov_ri(RAX, 34)
    a.add_ri(R12, 2)
    a.jmp("rt:win_args.putq")
    a.label("rt:win_args.closeq")
    a.xor_rr(RBX, RBX)
    a.add_ri(R12, 1)
    a.jmp("rt:win_args.tloop")
    a.label("rt:win_args.put")
    a.add_ri(R12, 1)
    a.label("rt:win_args.putq")
    a.mov8_sr(R11, R14, RAX, 1)
    a.add_ri(R14, 1)
    a.cmp_ri(R14, TOK_BUF_SIZE - 1); a.jcc(GE, "rt:win_args.tend")
    a.jmp("rt:win_args.tloop")
    a.label("rt:win_args.tend")
    _push(a, R12, R14)
    a.mov_ri_label(RDI, "d:win_tok")
    a.mov_rr(RSI, R14)
    a.call("rt:str_from_buf")
    a.mov_rr(RSI, RAX)
    a.mov_rr(RDI, R13)
    a.call("rt:list_push")
    _pop(a, R12, R14)
    a.mov_rr(R13, RAX)                 # new (possibly grown) list
    a.jmp("rt:win_args.outer")
    a.label("rt:win_args.done")
    a.mov_rr(RAX, R13)
    _epilogue(a)


def _emit_win_getenv(a):
    """rt:getenv for Windows via GetEnvironmentVariableA."""
    a.label("rt:win_getenv")           # rdi = tagged name
    _prologue(a, 0x80)
    a.call("rt:to_cstr")               # rdi still tagged name -> rax = cstr
    a.mov_rr(R12, RAX)
    a.mov_rr(RCX, R12)
    a.mov_ri_label(RDX, "d:win_envbuf")
    a.mov_ri(R8, 4096)
    a.call_import(K32, "GetEnvironmentVariableA")
    _low32(a, R10, RAX)
    a.cmp_ri(R10, 0); a.jcc(E, "rt:win_getenv.none")
    a.cmp_ri(R10, 4096); a.jcc(LE, "rt:win_getenv.cap")
    a.mov_ri(R10, 4096)
    a.label("rt:win_getenv.cap")
    a.mov_rr(RSI, R10)
    a.mov_ri_label(RDI, "d:win_envbuf")
    a.call("rt:str_from_buf")
    _epilogue(a)
    a.label("rt:win_getenv.none")
    a.mov_ri(RAX, _rt.NONE)
    _epilogue(a)


def _emit_win_run(a):
    """rt:run for Windows: cmd.exe /c <cmd> with stdout+stderr captured.

    On success d:run_code = exit code << 3 and d:scratch = captured output;
    failure jumps to the shared rt:run.fail / rt:run.build tail.
    """
    a.label("rt:win_run")              # rdi = tagged cmd
    _prologue(a, 0x80)
    # zero the pipe handle cells so early failures close nothing harmful
    a.mov_ri_label(R10, "d:win_hr"); a.mov_mi32(R10, 0, 0)
    a.mov_ri_label(R10, "d:win_hw"); a.mov_mi32(R10, 0, 0)
    a.call("rt:to_cstr")               # rdi still tagged cmd
    a.mov_rr(R12, RAX)                 # cmd cstr

    # cmdline = %ComSpec% (or "cmd.exe") + " /c " + cmd, in d:win_cmd
    a.mov_ri_label(RCX, "d:win_c_comspec")
    a.mov_ri_label(RDX, "d:win_envbuf")
    a.mov_ri(R8, 4096)
    a.call_import(K32, "GetEnvironmentVariableA")
    _low32(a, R10, RAX)
    a.mov_ri_label(R13, "d:win_cmd")   # destination base
    a.xor_rr(R14, R14)                 # output length
    a.test_rr(R10, R10); a.jcc(NE, "rt:win_run.comp")
    # default shell name: "cmd.exe"
    a.mov_ri_label(R8, "d:win_c_cmdexe")
    a.xor_rr(R9, R9)
    a.label("rt:win_run.defcopy")
    a.movzx8_rs(RAX, R8, R9)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:win_run.compadd")
    a.mov8_sr(R13, R14, RAX, 1)
    a.add_ri(R9, 1); a.add_ri(R14, 1)
    a.jmp("rt:win_run.defcopy")
    a.label("rt:win_run.comp")
    a.cmp_ri(R10, 4000); a.jcc(LE, "rt:win_run.compok")
    a.mov_ri(R10, 4000)
    a.label("rt:win_run.compok")
    a.mov_ri_label(R8, "d:win_envbuf")
    a.xor_rr(R9, R9)
    a.label("rt:win_run.comp2")
    a.cmp_rr(R9, R10); a.jcc(GE, "rt:win_run.compadd")
    a.movzx8_rs(RAX, R8, R9)
    a.mov8_sr(R13, R14, RAX, 1)
    a.add_ri(R9, 1); a.add_ri(R14, 1)
    a.jmp("rt:win_run.comp2")
    a.label("rt:win_run.compadd")
    a.mov_ri_label(R8, "d:win_c_cslashc")   # " /c "
    a.xor_rr(R9, R9)
    a.label("rt:win_run.add1")
    a.movzx8_rs(RAX, R8, R9)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:win_run.add1done")
    a.mov8_sr(R13, R14, RAX, 1)
    a.add_ri(R9, 1); a.add_ri(R14, 1)
    a.jmp("rt:win_run.add1")
    a.label("rt:win_run.add1done")
    a.xor_rr(R9, R9)
    a.label("rt:win_run.add2")
    a.movzx8_rs(RAX, R12, R9)
    a.cmp_ri(RAX, 0); a.jcc(E, "rt:win_run.add2done")
    a.mov8_sr(R13, R14, RAX, 1)
    a.add_ri(R9, 1); a.add_ri(R14, 1)
    a.cmp_ri(R14, CMD_BUF_SIZE - 4); a.jcc(GE, "rt:win_run.add2done")
    a.jmp("rt:win_run.add2")
    a.label("rt:win_run.add2done")
    a.xor_rr(RAX, RAX)
    a.mov8_sr(R13, R14, RAX, 1)        # NUL terminator

    # SECURITY_ATTRIBUTES {nLength=24, NULL, bInheritHandle=TRUE}
    a.mov_ri_label(R10, "d:win_sa")
    a.mov_mi32(R10, 0, 24)
    a.mov_mi32(R10, 8, 0)
    a.mov_mi32(R10, 16, 1)
    a.mov_ri_label(RCX, "d:win_hr")
    a.mov_ri_label(RDX, "d:win_hw")
    a.mov_ri_label(R8, "d:win_sa")
    a.xor_rr(R9, R9)
    a.call_import(K32, "CreatePipe")
    _test_low32(a)
    a.jcc(E, "rt:win_run.fail")

    # STARTUPINFOA (104 bytes), all zero, then the std handles
    a.mov_ri_label(R10, "d:win_si")
    for off in range(0, 104, 8):
        a.mov_mi32(R10, off, 0)
    a.mov_mi32(R10, 0, 104)            # cb
    a.mov_mi32(R10, 60, 0x100)         # dwFlags = STARTF_USESTDHANDLES
    # Give the child a NULL stdin. `run()` has no way to feed stdin, and
    # inheriting the host's stdin makes console commands that probe/read it
    # (find, more, sort, ...) block forever when the host is driven by a pipe
    # or a test harness. A NULL handle makes them see EOF immediately.
    a.xor_rr(RAX, RAX)
    a.mov_ri_label(R10, "d:win_si")
    a.mov_mr(R10, 80, RAX)             # hStdInput = NULL, never inherited
    a.mov_ri_label(R11, "d:win_hw")
    a.mov_rm(RAX, R11, 0)
    a.mov_mr(R10, 88, RAX)             # hStdOutput
    a.mov_mr(R10, 96, RAX)             # hStdError

    # CreateProcessA(NULL, cmdline, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi)
    a.xor_rr(RCX, RCX)
    a.mov_ri_label(RDX, "d:win_cmd")
    a.xor_rr(R8, R8)
    a.xor_rr(R9, R9)
    a.mov_mi32(RSP, 32, 1)             # bInheritHandles = TRUE
    a.mov_mi32(RSP, 40, 0)             # dwCreationFlags
    a.mov_mi32(RSP, 48, 0)             # lpEnvironment
    a.mov_mi32(RSP, 56, 0)             # lpCurrentDirectory
    a.mov_ri_label(R10, "d:win_si"); a.mov_mr(RSP, 64, R10)
    a.mov_ri_label(R10, "d:win_pi"); a.mov_mr(RSP, 72, R10)
    a.call_import(K32, "CreateProcessA")
    _test_low32(a)
    a.jcc(E, "rt:win_run.failproc")

    # parent: close the write end, then read until EOF
    a.mov_ri_label(R10, "d:win_hw")
    a.mov_rm(RCX, R10, 0)
    a.call_import(K32, "CloseHandle")
    a.mov_ri_label(RAX, "d:obj_empty"); a.or_ri(RAX, 1)
    store_global(a, "d:scratch", RAX)
    a.label("rt:win_run.read")
    a.mov_ri_label(R10, "d:win_hr")
    a.mov_rm(RCX, R10, 0)
    a.mov_ri_label(RDX, "d:iobuf")
    a.mov_ri(R8, _rt.IOBUF_SIZE)
    a.mov_ri_label(R9, "d:win_num")
    a.mov_mi32(R9, 0, 0)
    a.mov_mi32(RSP, 32, 0)             # lpOverlapped
    a.call_import(K32, "ReadFile")
    _test_low32(a); a.jcc(E, "rt:win_run.readdone")
    a.mov_ri_label(R10, "d:win_num")
    a.mov_rm(RAX, R10, 0)
    _low32(a, R10, RAX)
    a.test_rr(R10, R10); a.jcc(E, "rt:win_run.readdone")
    a.mov_rr(RSI, R10)
    a.mov_ri_label(RDI, "d:iobuf")
    a.call("rt:str_from_buf")
    a.mov_rr(RSI, RAX)
    a.mov_ri_label(RDI, "d:scratch")
    a.call("rt:acc_cat_own")
    a.jmp("rt:win_run.read")
    a.label("rt:win_run.readdone")
    a.mov_ri_label(R10, "d:win_hr")
    a.mov_rm(RCX, R10, 0)
    a.call_import(K32, "CloseHandle")

    # wait for the child, then take its exit code
    a.mov_ri_label(R10, "d:win_pi")
    a.mov_rm(RCX, R10, 0)
    a.mov_ri(RDX, 0xFFFFFFFF)          # INFINITE (DWORD)
    a.call_import(K32, "WaitForSingleObject")
    a.mov_ri_label(R10, "d:win_pi")
    a.mov_rm(RCX, R10, 0)
    a.mov_ri_label(RDX, "d:win_num")
    a.mov_mi32(RDX, 0, 0)
    a.call_import(K32, "GetExitCodeProcess")
    _test_low32(a)
    a.jcc(E, "rt:win_run.failproc2")
    a.mov_ri_label(R10, "d:win_num")
    a.mov_rm(RAX, R10, 0)
    _low32(a, R10, RAX)
    a.shl_ri(R10, 3)                   # tagged exit code
    store_global(a, "d:run_code", R10)
    a.mov_ri_label(R10, "d:win_pi")
    a.mov_rm(RCX, R10, 0)
    a.call_import(K32, "CloseHandle")  # hProcess
    a.mov_ri_label(R10, "d:win_pi")
    a.mov_rm(RCX, R10, 8)
    a.call_import(K32, "CloseHandle")  # hThread
    _unprologue(a)
    a.jmp("rt:run.build")

    a.label("rt:win_run.failproc2")
    a.mov_ri_label(R10, "d:win_pi")
    a.mov_rm(RCX, R10, 0)
    a.call_import(K32, "CloseHandle")
    a.mov_ri_label(R10, "d:win_pi")
    a.mov_rm(RCX, R10, 8)
    a.call_import(K32, "CloseHandle")
    _unprologue(a)
    a.jmp("rt:run.fail")

    a.label("rt:win_run.failproc")
    a.mov_ri_label(R10, "d:win_hr")
    a.mov_rm(RCX, R10, 0)
    a.call_import(K32, "CloseHandle")
    a.mov_ri_label(R10, "d:win_hw")
    a.mov_rm(RCX, R10, 0)
    a.call_import(K32, "CloseHandle")
    a.label("rt:win_run.fail")
    _unprologue(a)
    a.jmp("rt:run.fail")


def emit_win_routines(a):
    """Emit rt:win_args, rt:win_getenv and rt:win_run."""
    _emit_win_args(a)
    _emit_win_getenv(a)
    _emit_win_run(a)


# ================================================================ static data

def emit_win_data(a):
    """Append the Win32 static buffers and C strings (Windows target only)."""
    a.align(8)
    for name, size in (
        ("d:win_wsa", 512),                # WSADATA
        ("d:win_wsa_done", 8),
        ("d:win_num", 8),                  # DWORD/QWORD API scratch
        ("d:win_envbuf", 4096),
        ("d:win_finddata", FIND_DATA_SIZE),
        ("d:win_dir", DIR_ENTRY * DIR_MAX),
        ("d:win_socks", 8 * SOCK_MAX),
        ("d:win_views", VIEW_ENTRY * VIEW_MAX),
        ("d:win_si", 104),                 # STARTUPINFOA
        ("d:win_pi", 24),                  # PROCESS_INFORMATION
        ("d:win_sa", 24),                  # SECURITY_ATTRIBUTES
        ("d:win_ms", 8),
        ("d:win_cmd", CMD_BUF_SIZE),
        ("d:win_ft", 8),                   # FILETIME
        ("d:win_tok", TOK_BUF_SIZE),
        ("d:win_path", PATH_BUF_SIZE),
        ("d:win_hr", 8),
        ("d:win_hw", 8),
    ):
        a.label(name)
        a.emit(b"\x00" * size)
    a.align(8)
    for name, raw in (
        ("d:win_c_comspec", b"ComSpec\x00"),
        ("d:win_c_cmdexe", b"cmd.exe\x00"),
        ("d:win_c_cslashc", b" /c \x00"),
    ):
        a.label(name)
        a.emit(raw)
    a.align(8)
