"""
Larkfly compiler -- native Windows PE32+ (x64) image writer.

This module is the PE counterpart of the ELF64 writer in asm.py.  The whole
compiler keeps its simple absolute-address model:

  * the image is loaded at a fixed ImageBase of 0x400000 (no relocations, no
    DYNAMIC_BASE), so every label is a plain 32-bit virtual address and the
    existing `mov r32, imm32` label loads keep working;
  * the PE header reserves exactly 0x1000 bytes and the single section starts
    at RVA = PointerToRawData = 0x1000, so file offset == RVA everywhere,
    which keeps `VA = BASE + offset` true just like in the ELF image;
  * code, static data and the import table all live in one RWX `.text`
    section.

The import table is reconstructed at image-write time from the imports that
the code registered through `Asm.import_slot` / `Asm.call_import`:

    descriptors -> ILT arrays -> IAT arrays -> hint/name entries -> DLL names

all 8-byte aligned (hint/name entries and DLL names only need 2-byte
alignment).  The caller (Asm.pe) has already appended this to the section and
resolved the label fixups by the time `build_image` runs.
"""

import struct

# ---------------------------------------------------------------- PE layout
PE_HEADER_SIZE = 0x1000          # DOS + PE headers; file offset == RVA
PE_IMAGE_BASE = 0x400000         # fixed load address (matches asm.BASE)
SECTION_ALIGNMENT = 0x1000       # VirtualAddress / SizeOfImage granularity
FILE_ALIGNMENT = 0x200           # SizeOfRawData granularity
SECTION_RVA = 0x1000             # the single .text section
PE_SIGNATURE_OFFSET = 0x80       # e_lfanew
PE_OPTIONAL_HEADER_SIZE = 0xF0   # PE32+ optional header incl. 16 directories

MACHINE_AMD64 = 0x8664
CHARACTERISTICS = 0x0022         # EXECUTABLE_IMAGE | LARGE_ADDRESS_AWARE
OPTIONAL_MAGIC_PE32PLUS = 0x20B
SUBSYSTEM_CUI = 3
# NX_COMPAT | TERMINAL_SERVER_AWARE.  Deliberately no DYNAMIC_BASE (0x0040)
# and no HIGH_ENTROPY_VA (0x0020): the image is fixed at 0x400000.
DLL_CHARACTERISTICS = 0x8100
SECTION_CHARACTERISTICS = 0xE0000020   # CNT_CODE | MEM_EXECUTE | MEM_READ | MEM_WRITE
STACK_RESERVE = 0x100000
STACK_COMMIT = 0x1000
HEAP_RESERVE = 0x100000
HEAP_COMMIT = 0x1000
NUMBER_OF_RVA_AND_SIZES = 16
DIR_IMPORT = 1
DIR_IAT = 12


def align_up(value, alignment):
    return (value + alignment - 1) // alignment * alignment


def iat_slot_name(dll, func):
    """Label name under which the IAT slot for `dll!func` is published."""
    return "iat:%s!%s" % (dll, func)


class ImportLayout:
    """RVAs/sizes of the two data directories that describe the imports."""

    __slots__ = ("import_rva", "import_size", "iat_rva", "iat_size")

    def __init__(self, import_rva=0, import_size=0, iat_rva=0, iat_size=0):
        self.import_rva = import_rva
        self.import_size = import_size
        self.iat_rva = iat_rva
        self.iat_size = iat_size


def _rva(a, offset):
    """File offset in `a.buf` -> RVA (file offset == RVA for PE sections)."""
    return a.base + offset - PE_IMAGE_BASE


def write_imports(a, imports):
    """Append the import directory to `a.buf` and publish the IAT labels.

    `imports` is an ordered mapping {dll_name: [func_name, ...]} in first-seen
    order.  Every IAT slot gets a label ``iat:{dll}!{func}`` pointing at its
    absolute virtual address, so `mov r32, label; call qword ptr [r32]` finds
    the slot the loader fills in.  Returns an ImportLayout.
    """
    if not imports:
        return ImportLayout()

    def rva(offset):
        return _rva(a, offset)

    # 1. IMAGE_IMPORT_DESCRIPTOR array (one per DLL + a zero terminator).
    a.align(8)
    desc_off = len(a.buf)
    a.emit(b"\x00" * (20 * (len(imports) + 1)))

    # 2. Import Lookup Table (ILT) arrays, each 8-byte entries, zero terminated.
    ilt_off = {}
    for dll, funcs in imports.items():
        a.align(8)
        ilt_off[dll] = len(a.buf)
        a.emit(b"\x00" * (8 * (len(funcs) + 1)))

    # 3. Import Address Table (IAT) arrays, contiguous so one data directory
    #    entry describes them all.  Each slot is a label for the code.
    a.align(8)
    iat_start_off = len(a.buf)
    iat_off = {}
    for dll, funcs in imports.items():
        iat_off[dll] = len(a.buf)
        a.emit(b"\x00" * (8 * (len(funcs) + 1)))
        for i, func in enumerate(funcs):
            a.labels[iat_slot_name(dll, func)] = a.base + iat_off[dll] + 8 * i
    iat_size = len(a.buf) - iat_start_off

    # 4. IMAGE_IMPORT_BY_NAME entries: 2-byte hint (0) + ASCIIZ name.
    hintname_rva = {}
    for dll, funcs in imports.items():
        for func in funcs:
            a.align(2)
            off = len(a.buf)
            hintname_rva[(dll, func)] = rva(off)
            a.emit(b"\x00\x00" + func.encode("ascii") + b"\x00")

    # 5. DLL names: ASCIIZ.
    name_rva = {}
    for dll in imports:
        a.align(2)
        off = len(a.buf)
        name_rva[dll] = rva(off)
        a.emit(dll.encode("ascii") + b"\x00")

    # Fill the descriptors: OriginalFirstThunk, TimeDateStamp, ForwarderChain,
    # Name, FirstThunk; the terminator was already zeroed.
    for i, (dll, funcs) in enumerate(imports.items()):
        off = desc_off + 20 * i
        a.buf[off:off + 20] = struct.pack(
            "<IIIII", rva(ilt_off[dll]), 0, 0, name_rva[dll], rva(iat_off[dll]))

    # Fill ILT and IAT with the hint/name RVAs (the loader overwrites the IAT
    # with the resolved function addresses; the ILT is left untouched as the
    # name table for the loader).  Terminators stay zero.
    for dll, funcs in imports.items():
        for i, func in enumerate(funcs):
            value = struct.pack("<Q", hintname_rva[(dll, func)])
            lo = ilt_off[dll] + 8 * i
            a.buf[lo:lo + 8] = value
            io = iat_off[dll] + 8 * i
            a.buf[io:io + 8] = value

    return ImportLayout(
        import_rva=rva(desc_off),
        import_size=20 * (len(imports) + 1),
        iat_rva=rva(iat_start_off),
        iat_size=iat_size,
    )


def _dos_header():
    """64-byte DOS header with e_lfanew pointing at the PE signature."""
    dos = bytearray(PE_SIGNATURE_OFFSET)
    # Classic minimal DOS header; only MZ (0x00) and e_lfanew (0x3C) matter.
    struct.pack_into("<2sHHHHHHHHHHHHH", dos, 0,
                     b"MZ",   # e_magic
                     0x0090,  # e_cblp
                     0x0003,  # e_cp
                     0x0000,  # e_crlc
                     0x0004,  # e_cparhdr
                     0x0000,  # e_minalloc
                     0xFFFF,  # e_maxalloc
                     0x0000,  # e_ss
                     0x00B8,  # e_sp
                     0x0000,  # e_csum
                     0x0000,  # e_ip
                     0x0000,  # e_cs
                     0x0040,  # e_lfarlc
                     0x0000)  # e_ovno
    struct.pack_into("<I", dos, 0x3C, PE_SIGNATURE_OFFSET)   # e_lfanew
    return bytes(dos)


def _optional_header(entry_rva, size_of_image, size_of_code, layout):
    directories = bytearray(8 * NUMBER_OF_RVA_AND_SIZES)
    if layout.import_rva:
        struct.pack_into("<II", directories, 8 * DIR_IMPORT,
                         layout.import_rva, layout.import_size)
    if layout.iat_rva:
        struct.pack_into("<II", directories, 8 * DIR_IAT,
                         layout.iat_rva, layout.iat_size)
    opt = struct.pack(
        "<HBBIIIIIQIIHHHHHHIIIIHHQQQQII",
        OPTIONAL_MAGIC_PE32PLUS,        # Magic
        1, 0,                           # Major/MinorLinkerVersion
        size_of_code,                   # SizeOfCode
        0,                              # SizeOfInitializedData
        0,                              # SizeOfUninitializedData
        entry_rva,                      # AddressOfEntryPoint
        SECTION_RVA,                    # BaseOfCode
        PE_IMAGE_BASE,                  # ImageBase
        SECTION_ALIGNMENT,              # SectionAlignment
        FILE_ALIGNMENT,                 # FileAlignment
        6, 0,                           # Major/MinorOperatingSystemVersion
        0, 0,                           # Major/MinorImageVersion
        6, 0,                           # Major/MinorSubsystemVersion
        0,                              # Win32VersionValue
        size_of_image,                  # SizeOfImage
        PE_HEADER_SIZE,                 # SizeOfHeaders
        0,                              # CheckSum
        SUBSYSTEM_CUI,                  # Subsystem
        DLL_CHARACTERISTICS,            # DllCharacteristics
        STACK_RESERVE,                  # SizeOfStackReserve
        STACK_COMMIT,                   # SizeOfStackCommit
        HEAP_RESERVE,                   # SizeOfHeapReserve
        HEAP_COMMIT,                    # SizeOfHeapCommit
        0,                              # LoaderFlags
        NUMBER_OF_RVA_AND_SIZES,        # NumberOfRvaAndSizes
    )
    assert len(opt) == 112
    return opt + bytes(directories)


def build_image(a, entry_label, layout):
    """Pack the PE headers and `a.buf` (from 0x1000 on) into a PE32+ image."""
    if entry_label not in a.labels:
        raise ValueError("undefined entry label: %s" % entry_label)
    entry_rva = a.labels[entry_label] - PE_IMAGE_BASE
    content = bytes(a.buf[PE_HEADER_SIZE:])
    virtual_size = len(content)
    if not (SECTION_RVA <= entry_rva < SECTION_RVA + virtual_size):
        raise ValueError(
            "entry point 0x%x is outside the .text section (RVA 0x%x..0x%x)"
            % (entry_rva, SECTION_RVA, SECTION_RVA + virtual_size))
    raw_size = align_up(virtual_size, FILE_ALIGNMENT)
    size_of_image = align_up(SECTION_RVA + virtual_size, SECTION_ALIGNMENT)

    optional = _optional_header(entry_rva, size_of_image, raw_size, layout)
    coff = struct.pack(
        "<HHIIIHH",
        MACHINE_AMD64,
        1,                          # NumberOfSections
        0, 0, 0,                    # TimeDateStamp, PtrToSymbolTable, NumSymbols
        PE_OPTIONAL_HEADER_SIZE,
        CHARACTERISTICS,
    )
    section = struct.pack(
        "<8sIIIIIIHHI",
        b".text",
        virtual_size,               # VirtualSize
        SECTION_RVA,                # VirtualAddress
        raw_size,                   # SizeOfRawData
        SECTION_RVA,                # PointerToRawData (== RVA)
        0, 0,                       # relocations, line numbers
        0, 0,
        SECTION_CHARACTERISTICS,
    )
    header = bytearray(PE_HEADER_SIZE)
    header[0:PE_SIGNATURE_OFFSET] = _dos_header()
    header[PE_SIGNATURE_OFFSET:PE_SIGNATURE_OFFSET + 4] = b"PE\x00\x00"
    coff_off = PE_SIGNATURE_OFFSET + 4
    header[coff_off:coff_off + len(coff)] = coff
    opt_off = coff_off + len(coff)
    header[opt_off:opt_off + len(optional)] = optional
    sect_off = opt_off + len(optional)
    header[sect_off:sect_off + len(section)] = section
    assert sect_off + len(section) <= PE_HEADER_SIZE

    padding = b"\x00" * (raw_size - virtual_size)
    image = bytes(header) + content + padding
    assert len(image) == PE_HEADER_SIZE + raw_size
    return image
