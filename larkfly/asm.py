"""
Larkfly compiler -- x86-64 instruction encoder + ELF64 / PE32+ writers.

No assembler, no linker, no libc.  The compiler emits bytes directly.
Everything is absolutely addressed (ET_EXEC / fixed ImageBase, non-PIE), which
removes the need for relocations entirely.

Two containers share the same absolute-address model:

  * ELF64 (Linux): the header is 0x78 bytes (ehdr + one phdr);
  * PE32+ (Windows x64): the header is 0x1000 bytes and the single `.text`
    section starts at RVA = file offset 0x1000, so file offset == RVA.
  In both cases `VA = base + offset` holds, so labels, `mov r32, imm32` label
  loads and `here()` work unchanged.  PE image writing lives in winpe.py.
"""

import struct

try:
    from . import winpe
except ImportError:                  # pragma: no cover - imported as a script
    import winpe

BASE = 0x400000
EHDR_SIZE = 64
PHDR_SIZE = 56
CODE_START = EHDR_SIZE + PHDR_SIZE   # 0x78 (ELF header reservation)
PE_HEADER_SIZE = winpe.PE_HEADER_SIZE   # 0x1000 (PE header reservation)
PE_IMAGE_BASE = winpe.PE_IMAGE_BASE     # 0x400000, fixed ImageBase

# ---------------------------------------------------------------- registers
RAX, RCX, RDX, RBX, RSP, RBP, RSI, RDI = range(8)
R8, R9, R10, R11, R12, R13, R14, R15 = range(8, 16)
REGS = ["rax", "rcx", "rdx", "rbx", "rsp", "rbp", "rsi", "rdi",
        "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15"]

# condition codes (x86 encoding)
O, NO, B, AE, E, NE, BE, A, S, NS, P, NP, L, GE, LE, G = range(16)
CC = {"e": E, "ne": NE, "l": L, "ge": GE, "le": LE, "g": G,
      "b": B, "ae": AE, "be": BE, "a": A, "s": S, "ns": NS}


def _rex(w=1, r=0, x=0, b=0):
    return 0x40 | (w << 3) | (r << 2) | (x << 1) | b


def _modrm(mod, reg, rm):
    return (mod << 6) | ((reg & 7) << 3) | (rm & 7)


def _sib(scale, index, base):
    assert scale in (1, 2, 4, 8)
    return ({1: 0, 2: 1, 4: 2, 8: 3}[scale] << 6) | ((index & 7) << 3) | (base & 7)


def _mem_sib(base):
    """rm=100 selects SIB addressing; rsp as base needs an explicit 0x24 SIB."""
    return 0x24 if (base & 7) == RSP else None


def _imm32(v):
    return struct.pack("<I", v & 0xFFFFFFFF)


def _imm64(v):
    return struct.pack("<Q", v & 0xFFFFFFFFFFFFFFFF)


class Asm:
    def __init__(self, base=BASE, header_size=CODE_START, target="linux"):
        # reserve the output header so that buf offsets equal virtual-address
        # offsets; absolute label addresses then need no fixups.  ELF reserves
        # CODE_START (0x78) bytes, PE reserves PE_HEADER_SIZE (0x1000) bytes.
        assert header_size >= 0, header_size
        self.buf = bytearray(header_size)
        self.header_size = header_size
        self.base = base
        # "linux" emits real `syscall` instructions for the Linux x86-64 ABI;
        # "windows" routes every system call through the runtime's
        # `rt:win_syscall` shim (winrt.py), which emulates the Linux ABI with
        # Win32 API calls.  The default keeps every existing Linux emitter and
        # test byte-identical.
        self.target = target
        self.labels = {}          # name -> absolute virtual address
        self.fixups = []          # (name, offset_of_rel32, kind)
        self.data_labels = {}
        self.imports = {}         # dll name -> [func name, ...] (first-seen order)

    # ------------------------------------------------------------- raw output
    def emit(self, *chunks):
        for c in chunks:
            if isinstance(c, int):
                self.buf.append(c & 0xFF)
            elif isinstance(c, (bytes, bytearray)):
                self.buf.extend(c)
            else:
                raise TypeError(c)
        return self

    def here(self):
        return self.base + len(self.buf)

    def label(self, name):
        assert name not in self.labels, name
        self.labels[name] = self.here()
        return self

    def align(self, n=8):
        while len(self.buf) % n:
            self.buf.append(0)
        return self

    def bytes_at(self, addr, data):
        """Place literal bytes at an absolute address (must be current end)."""
        assert addr == self.here()
        self.emit(data)
        return self

    def fix32(self, name):
        """Emit a rel32 placeholder bound to a label."""
        self.fixups.append((name, len(self.buf)))
        self.emit(b"\x00\x00\x00\x00")
        return self

    def fix64(self, name):
        """Emit an absolute 64-bit placeholder bound to a label."""
        self.fixups.append((name, len(self.buf), "abs64"))
        self.emit(b"\x00" * 8)
        return self

    def resolve(self):
        for item in self.fixups:
            name, off = item[0], item[1]
            kind = item[2] if len(item) > 2 else "rel32"
            assert name in self.labels, "undefined label: " + name
            target = self.labels[name]
            if kind == "abs64":
                self.buf[off:off + 8] = _imm64(target)
            elif kind == "abs32":
                assert target < 0x100000000, "absolute address exceeds 32 bits"
                self.buf[off:off + 4] = _imm32(target)
            else:
                # rel32 is relative to the END of the rel32 field
                rel = target - (self.base + off + 4)
                assert -0x80000000 <= rel < 0x80000000, "rel32 out of range"
                self.buf[off:off + 4] = _imm32(rel)
        self.fixups.clear()

    # ----------------------------------------------------------- instructions
    def mov_rr(self, dst, src):
        """mov dst, src  (64-bit)"""
        return self.emit(_rex(r=src >> 3, b=dst >> 3), 0x89, _modrm(3, src, dst))

    def mov_rm(self, dst, base, disp=0):
        """mov dst, [base + disp]"""
        rex = _rex(r=dst >> 3, b=base >> 3)
        sib = _mem_sib(base)
        rm = 4 if sib is not None else base
        if disp == 0 and (base & 7) != RBP:
            return self.emit(rex, 0x8B, _modrm(0, dst, rm), *([sib] if sib is not None else []))
        if -128 <= disp < 128:
            return self.emit(rex, 0x8B, _modrm(1, dst, rm),
                             *([sib] if sib is not None else []), disp & 0xFF)
        return self.emit(rex, 0x8B, _modrm(2, dst, rm),
                         *([sib] if sib is not None else []), _imm32(disp))

    def mov_mr(self, base, disp, src):
        """mov [base + disp], src"""
        rex = _rex(r=src >> 3, b=base >> 3)
        sib = _mem_sib(base)
        rm = 4 if sib is not None else base
        if disp == 0 and (base & 7) != RBP:
            return self.emit(rex, 0x89, _modrm(0, src, rm), *([sib] if sib is not None else []))
        if -128 <= disp < 128:
            return self.emit(rex, 0x89, _modrm(1, src, rm),
                             *([sib] if sib is not None else []), disp & 0xFF)
        return self.emit(rex, 0x89, _modrm(2, src, rm),
                         *([sib] if sib is not None else []), _imm32(disp))

    def mov_ri(self, dst, imm):
        """mov dst, imm -- pick the shortest correct encoding."""
        imm &= 0xFFFFFFFFFFFFFFFF
        if imm == 0:
            # xor r32, r32 clears the full 64-bit register
            return self.emit(_rex(w=0, r=dst >> 3, b=dst >> 3), 0x31,
                             _modrm(3, dst, dst))
        if imm < 0x80000000 or imm >= 0xFFFFFFFF80000000:
            # mov r/m64, sign-extended-imm32
            return self.emit(_rex(b=dst >> 3), 0xC7, _modrm(3, 0, dst),
                             _imm32(imm))
        return self.emit(_rex(b=dst >> 3), 0xB8 + (dst & 7), _imm64(imm))

    def mov_mi32(self, base, disp, imm):
        """mov qword [base+disp], imm32 (sign extended)"""
        assert -0x80000000 <= imm <= 0x7FFFFFFF, "immediate out of signed 32-bit range"
        rex = _rex(b=base >> 3)
        sib = _mem_sib(base)
        rm = 4 if sib is not None else base
        if -128 <= disp < 128:
            self.emit(rex, 0xC7, _modrm(1, 0, rm),
                      *([sib] if sib is not None else []), disp & 0xFF)
        else:
            self.emit(rex, 0xC7, _modrm(2, 0, rm),
                      *([sib] if sib is not None else []), _imm32(disp))
        return self.emit(_imm32(imm))

    def mov_rs(self, dst, base, idx, scale=8):
        """mov dst, [base + idx*scale]"""
        assert idx != RSP, "rsp cannot be encoded as an index register"
        rex = _rex(r=dst >> 3, x=idx >> 3, b=base >> 3)
        mod = 1 if (base & 7) == RBP else 0   # base=rbp needs disp8=0
        self.emit(rex, 0x8B, _modrm(mod, dst, 4), _sib(scale, idx, base))
        if mod:
            self.emit(0)
        return self

    def mov_sr(self, base, idx, src, scale=8):
        """mov [base + idx*scale], src"""
        assert idx != RSP, "rsp cannot be encoded as an index register"
        rex = _rex(r=src >> 3, x=idx >> 3, b=base >> 3)
        mod = 1 if (base & 7) == RBP else 0
        self.emit(rex, 0x89, _modrm(mod, src, 4), _sib(scale, idx, base))
        if mod:
            self.emit(0)
        return self

    def movzx8_rr(self, dst, src):
        """movzx dst, src (byte)"""
        return self.emit(_rex(r=dst >> 3, b=src >> 3), 0x0F, 0xB6, _modrm(3, dst, src))

    def movzx8_rs(self, dst, base, idx, scale=1):
        """movzx dst, byte [base + idx*scale]"""
        assert idx != RSP, "rsp cannot be encoded as an index register"
        rex = _rex(r=dst >> 3, x=idx >> 3, b=base >> 3)
        mod = 1 if (base & 7) == RBP else 0
        self.emit(rex, 0x0F, 0xB6, _modrm(mod, dst, 4), _sib(scale, idx, base))
        if mod:
            self.emit(0)
        return self

    def movzx8_rm(self, dst, base, disp=0):
        """movzx dst, byte [base + disp8]"""
        rex = _rex(w=1, r=dst >> 3, b=base >> 3)
        sib = _mem_sib(base)
        rm = 4 if sib is not None else base
        assert -128 <= disp < 128
        return self.emit(rex, 0x0F, 0xB6, _modrm(1, dst, rm),
                         *([sib] if sib is not None else []), disp & 0xFF)

    def mov8_sr(self, base, idx, src, scale=1):
        """mov byte [base + idx*scale], src"""
        assert idx != RSP, "rsp cannot be encoded as an index register"
        rex = _rex(r=src >> 3, x=idx >> 3, b=base >> 3)
        mod = 1 if (base & 7) == RBP else 0
        self.emit(rex, 0x88, _modrm(mod, src, 4), _sib(scale, idx, base))
        if mod:
            self.emit(0)
        return self

    def mov8_mr(self, base, disp, src):
        """mov byte [base + disp], src"""
        rex = _rex(w=0, r=src >> 3, b=base >> 3)
        sib = _mem_sib(base)
        rm = 4 if sib is not None else base
        if disp == 0 and (base & 7) != RBP:
            return self.emit(rex, 0x88, _modrm(0, src, rm), *([sib] if sib is not None else []))
        if -128 <= disp < 128:
            return self.emit(rex, 0x88, _modrm(1, src, rm),
                             *([sib] if sib is not None else []), disp & 0xFF)
        return self.emit(rex, 0x88, _modrm(2, src, rm),
                         *([sib] if sib is not None else []), _imm32(disp))

    def div_r(self, src):
        """unsigned div: rdx:rax / src"""
        return self.emit(_rex(b=src >> 3), 0xF7, _modrm(3, 6, src))

    def mov_ri_label(self, dst, name):
        """mov dst, <absolute address of label> (patched later).

        Larkfly images are loaded at 0x400000 and are far below 4 GiB, so a
        5-byte `mov r32, imm32` (zero-extending) suffices.
        """
        if dst >= 8:
            self.emit(0x41)                 # REX.B
        self.emit(0xB8 + (dst & 7))
        self.fixups.append((name, len(self.buf), "abs32"))
        return self.emit(b"\x00" * 4)

    # ------------------------------------------------------------- PE imports
    def import_slot(self, dll, func):
        """Register the import `dll!func` and return its IAT slot label name.

        The label is defined by pe(); use `mov_ri_label(reg, slot)` to load the
        address of the 8-byte IAT slot and `call_rm(reg)` to call through it.
        Imports are emitted in first-registration order, one descriptor per DLL.
        """
        slot = winpe.iat_slot_name(dll, func)
        funcs = self.imports.setdefault(dll, [])
        if func not in funcs:
            funcs.append(func)
        return slot

    def call_rm(self, base, disp=0):
        """call qword [base + disp]  (FF /2)"""
        rex = _rex(b=base >> 3)
        sib = _mem_sib(base)
        rm = 4 if sib is not None else base
        if disp == 0 and (base & 7) != RBP:
            return self.emit(rex, 0xFF, _modrm(0, 2, rm), *([sib] if sib is not None else []))
        if -128 <= disp < 128:
            return self.emit(rex, 0xFF, _modrm(1, 2, rm),
                             *([sib] if sib is not None else []), disp & 0xFF)
        return self.emit(rex, 0xFF, _modrm(2, 2, rm),
                         *([sib] if sib is not None else []), _imm32(disp))

    def call_import(self, dll, func):
        """Call an imported Windows API through its IAT slot.

        Emits `mov r11d, imm32(slot); call qword [r11]`.  r11 is the internal
        scratch register and is clobbered, like every other volatile register
        at a call boundary.
        """
        slot = self.import_slot(dll, func)
        self.mov_ri_label(R11, slot)
        return self.call_rm(R11)


    def alu_rr(self, op, dst, src):
        """op dst, src   op in {add:0x01, or:0x09, and:0x21, sub:0x29, xor:0x31, cmp:0x39, test:0x85, mov:0x89}"""
        return self.emit(_rex(r=src >> 3, b=dst >> 3), op, _modrm(3, src, dst))

    def add_rr(self, d, s): return self.alu_rr(0x01, d, s)
    def or_rr(self, d, s): return self.alu_rr(0x09, d, s)
    def and_rr(self, d, s): return self.alu_rr(0x21, d, s)
    def sub_rr(self, d, s): return self.alu_rr(0x29, d, s)
    def xor_rr(self, d, s): return self.alu_rr(0x31, d, s)
    def cmp_rr(self, d, s): return self.alu_rr(0x39, d, s)
    def test_rr(self, d, s): return self.alu_rr(0x85, d, s)

    def alu_ri(self, ext, dst, imm):
        """0x83 /ext dst, imm8 when possible, else 0x81 /ext dst, imm32."""
        assert -0x80000000 <= imm <= 0x7FFFFFFF, "immediate out of signed 32-bit range"
        if -128 <= imm < 128:
            return self.emit(_rex(b=dst >> 3), 0x83, _modrm(3, ext, dst), imm & 0xFF)
        return self.emit(_rex(b=dst >> 3), 0x81, _modrm(3, ext, dst), _imm32(imm))

    def add_ri(self, d, i): return self.alu_ri(0, d, i)
    def or_ri(self, d, i): return self.alu_ri(1, d, i)
    def and_ri(self, d, i): return self.alu_ri(4, d, i)
    def sub_ri(self, d, i): return self.alu_ri(5, d, i)
    def xor_ri(self, d, i): return self.alu_ri(6, d, i)
    def cmp_ri(self, d, i): return self.alu_ri(7, d, i)

    def imul_rr(self, dst, src):
        return self.emit(_rex(r=dst >> 3, b=src >> 3), 0x0F, 0xAF, _modrm(3, dst, src))

    def idiv_r(self, src):
        return self.emit(_rex(b=src >> 3), 0xF7, _modrm(3, 7, src))

    def cqo(self):
        return self.emit(_rex(), 0x99)

    def neg_r(self, r):
        return self.emit(_rex(b=r >> 3), 0xF7, _modrm(3, 3, r))

    def not_r(self, r):
        return self.emit(_rex(b=r >> 3), 0xF7, _modrm(3, 2, r))

    def shift_ri(self, ext, r, n):
        assert 0 <= n < 256
        return self.emit(_rex(b=r >> 3), 0xC1, _modrm(3, ext, r), n)

    def shl_ri(self, r, n): return self.shift_ri(4, r, n)
    def shr_ri(self, r, n): return self.shift_ri(5, r, n)
    def sar_ri(self, r, n): return self.shift_ri(7, r, n)

    def setcc_r(self, cc, r):
        if r >= 8:
            self.emit(_rex(w=0, b=1))
        elif r >= 4:
            # ModRM rm=4..7 means spl/bpl/sil/dil only with a REX prefix;
            # without one the same encoding selects ah/ch/dh/bh.
            self.emit(_rex(w=0))
        return self.emit(0x0F, 0x90 + cc, _modrm(3, 0, r))

    def cmovcc_rr(self, cc, dst, src):
        return self.emit(_rex(r=dst >> 3, b=src >> 3), 0x0F, 0x40 + cc, _modrm(3, dst, src))

    def push_r(self, r):
        if r >= 8:
            self.emit(_rex(w=0, b=1))
        return self.emit(0x50 + (r & 7))

    def pop_r(self, r):
        if r >= 8:
            self.emit(_rex(w=0, b=1))
        return self.emit(0x58 + (r & 7))

    def push_i32(self, v):
        assert -0x80000000 <= v <= 0x7FFFFFFF, "immediate out of signed 32-bit range"
        return self.emit(0x68, _imm32(v))

    def jmp(self, lbl):
        return self.emit(0xE9).fix32(lbl)

    def jcc(self, cc, lbl):
        return self.emit(0x0F, 0x80 + cc).fix32(lbl)

    def call(self, lbl):
        return self.emit(0xE8).fix32(lbl)

    def ret(self): return self.emit(0xC3)
    def leave(self): return self.emit(0xC9)
    def syscall(self):
        if self.target == "windows":
            # Inline `call rt:win_syscall`: the shim saves/restores every
            # register except rax, rcx and r11, exactly like the real
            # instruction's ABI contract used by the runtime.
            return self.call("rt:win_syscall")
        return self.emit(0x0F, 0x05)
    def nop(self): return self.emit(0x90)
    def ud2(self): return self.emit(0x0F, 0x0B)

    # ------------------------------------------------------------- ELF output
    def elf(self, entry_label):
        if self.header_size != CODE_START:
            raise ValueError(
                "elf() needs the default 0x%X-byte header (got 0x%X); use pe() "
                "for images built with a different header size"
                % (CODE_START, self.header_size))
        self.resolve()
        entry = self.labels[entry_label]
        total = len(self.buf)
        ident = b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 8
        ehdr = ident + struct.pack(
            "<HHIQQQIHHHHHH",
            2,            # e_type = ET_EXEC
            62,           # e_machine = EM_X86_64
            1,            # e_version
            entry,        # e_entry
            EHDR_SIZE,    # e_phoff
            0,            # e_shoff
            0,            # e_flags
            EHDR_SIZE,    # e_ehsize
            PHDR_SIZE,    # e_phentsize
            1,            # e_phnum
            0, 0, 0,      # no section headers
        )
        assert len(ehdr) == EHDR_SIZE
        phdr = struct.pack(
            "<IIQQQQQQ",
            1,            # PT_LOAD
            7,            # PF_R | PF_W | PF_X
            0,            # p_offset
            self.base,    # p_vaddr
            self.base,    # p_paddr
            total,        # p_filesz
            total,        # p_memsz
            0x1000,       # p_align
        )
        assert len(phdr) == PHDR_SIZE
        return bytes(ehdr + phdr + self.buf[CODE_START:])

    # ------------------------------------------------------------- PE output
    def pe(self, entry_label):
        """Resolve labels and return a complete PE32+ (x64) image.

        Requires `Asm(header_size=PE_HEADER_SIZE)`: the header occupies the
        first 0x1000 bytes and the single RWX `.text` section starts at
        RVA = file offset 0x1000, so `VA = base + offset` still holds.  The
        imports registered via import_slot/call_import are appended after the
        code and static data; the image has a fixed ImageBase (0x400000) and no
        relocation directory.
        """
        if self.header_size != PE_HEADER_SIZE:
            raise ValueError(
                "pe() needs Asm(header_size=PE_HEADER_SIZE) (0x%X); got 0x%X"
                % (PE_HEADER_SIZE, self.header_size))
        if self.base != PE_IMAGE_BASE:
            raise ValueError(
                "pe() requires base=0x%X (the PE ImageBase), got 0x%X"
                % (PE_IMAGE_BASE, self.base))
        if getattr(self, "_pe_emitted", False):
            raise RuntimeError("pe() can only be called once per Asm")
        self._pe_emitted = True
        layout = winpe.write_imports(self, self.imports)
        self.resolve()
        # The whole image model assumes 32-bit absolute addresses; the image
        # would be silently truncated in a mov r32, imm32 if any label escaped.
        for name, addr in self.labels.items():
            if not (self.base <= addr < 0x100000000):
                raise ValueError(
                    "label %r at 0x%X is outside the 32-bit image range "
                    "0x%X..0x100000000" % (name, addr, self.base))
        return winpe.build_image(self, entry_label, layout)


def load_global(a, dst, label):
    a.mov_ri_label(R11, label)
    a.mov_rm(dst, R11, 0)


def store_global(a, label, src):
    a.mov_ri_label(R11, label)
    a.mov_mr(R11, 0, src)
