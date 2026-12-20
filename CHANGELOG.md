# 更新记录

## v1.1 — Windows 原生目标（PE64 + Win32/Winsock 运行时）

在 v1.0 的 Linux ELF64 目标之外，新增**原生 Windows x64（PE64）目标**：同一份 `.larkfly` 源码，编译器仍是纯 Python，语言语义不变；新增 `--target auto|linux|windows`（默认 `auto` = 宿主平台：Windows→windows，其它→linux）。

**PE64 写出器与导入表（`larkfly/winpe.py`，配合 `asm.py`）**：PE32+ 镜像，固定 `ImageBase=0x400000`、单节 RWX、无重定位/无 ASLR；DOS/COFF/PE32+ 头、节表与导入表（descriptors → ILT → IAT → hint/name → DLL 名）全部自己拼；导入仅系统 `KERNEL32.dll` 与 `WS2_32.dll`（`examples/hello.larkfly` 实测 28+12=40 个函数），不依赖 Python/WSL/外部 C 运行时或额外 DLL。`Asm.import_slot` / `Asm.call_import` / `Asm.call_rm` / `Asm.pe` 是新的发射接口。

**Windows 系统调用适配层（`larkfly/winrt.py`）**：`rt:win_syscall` 垫片按 Linux x86-64 syscall ABI 接收（`rax` 号 + `rdi,rsi,rdx,r10,r8,r9` 参数），用 Win32/Winsock 实现同一套运行时语义：`CreateFileA`/`ReadFile`/`WriteFile`/`SetFilePointerEx`/`CreateFileMappingA`+`MapViewOfFile`、`FindFirstFileA`/`FindNextFileA`、`GetCurrentDirectoryA`、`MoveFileA`/`CreateDirectoryA`/`DeleteFileA`、Winsock `socket/connect/accept/send/recv/sendto/recvfrom/bind/listen/setsockopt`（`set_timeout` 把 Linux `timeval` 换算成 Windows `DWORD` 毫秒）、`Sleep`、`ExitProcess` 等；`read`/`write`/`close` 识别内部套接字表，`tcp_send`/`tcp_recv`/`tcp_close` 因此自动落到 Winsock。`_start`、`args`（`GetCommandLineA`，含程序路径为 `args()[0]`）、`env`（`GetEnvironmentVariableA`，缺失或空值返回 `None`）、`run`（`%ComSpec%` + ` /c ` + 命令，`CreateProcessA` 起子进程，stdout 与 stderr 合并进 `out`、字节原样含 `\r\n`）都有 Windows 专用实现；端口 I/O 在 Windows 上禁用（`port_access` 恒 `False`、`port_in` 恒 `0`、`port_out` 无操作），`dev_ioctl` 返回 `-ENOTTY`。

**CLI / 输出**：`larkflyc.py` 新增 `--target auto|linux|windows`；Windows 目标默认输出 `<源码基名>.exe`，`-o` 给了无扩展名路径也自动补 `.exe`；`--run` 直接执行生成的 `.exe`。`compile_source`/`compile_with_report` 新增 `target=None`（None=宿主平台），非法值抛 `CompileError`。Linux 目标仍产出 ELF64，行为与 v1.0 一致。

**测试与验证**：

- `tests/run_tests.py` 跨平台化：按宿主平台生成临时路径、`run()` 命令与 `.exe` 后缀（Windows 上用 `C:/...`、cmd 写法、`find /c /v ""` 代替 `wc -l`）；Windows 上原生 **80/80 通过**（58 CASES + 10 ERROR_CASES + 12 COMPILE_ERROR_CASES）。
- `tests/test_asm.py` 中依赖 ELF 产物的 `compile_source` 调用固定为 `target="linux"`；133 条固定断言在 Windows 上同样通过（退出码 0），capstone 未安装时 79,956 组往返段自动 SKIP。
- `iteration`/`slices` 两个用例的 Python oracle 与源码中的 `Larkfly` 对齐（语言改名后的测试修正）。
- Linux 目标 91 项编译产物（11 个示例 + 58 CASES + 10 ERROR_CASES + 12 COMPILE_ERROR_CASES）的 sha256 与 v1.0 基线**逐字节一致**（Windows 功能只在 `target=="windows"` 分支生效）。本版没有在真实 Linux x86-64 上重跑回归，以上述哈希一致为据（此前在 Linux/用户态模拟器下验证过）。
- 示例实测：Linux `hello` 40064 字节、`--flavor float` 40880 字节、`fixed` 41736 字节，11 个示例 40064–43840 字节；Windows `hello.exe` 80384 字节、`--flavor float` 80896 字节、`fixed.exe` 81920 字节，11 个示例 80384–83968 字节。README/教程中原先的 40032/40848/41704/43800 为更早的文档记录，已按当前实测更新；v1.0 一节保留当时数字。
- **已知限制**：Windows 目标端口 I/O 不支持，`dev_ioctl` 仅返回 `-ENOTTY`；路径/参数/环境变量/目录项走 ANSI（A 系列）API，非 ASCII 按系统 ANSI 代码页而不等同于 UTF-8；`run()` 走 `cmd.exe /c`（优先 `%ComSpec%`）且 stderr 并入 `out`；`env()` 空值与缺失都返回 `None`；`mmap` 文件偏移需 64 KiB 对齐、映射长度超过文件时只映射到 EOF、写回在 `dev_close`/进程退出时 Flush/Unmap；目录/套接字/mmap 固定表上限 16/64/16，同一时刻只支持一次目录遍历；`O_TRUNC` 未同时带 `O_CREAT` 时不截断；PE 固定基址、单节 RWX、无重定位/无 ASLR，导入仅 `KERNEL32.dll`/`WS2_32.dll`；`pipe/fork/execve/wait4` 不经 shim 暴露（`run()` 已用 `CreateProcessA` 重写）。详见 README「已知限制」。

**文档与 CI**：README、CONTRIBUTING、GLUE、入门教程、功能介绍补充 Windows 目标说明、`--target` 用法、cmd 示例与限制；CI 新增 `windows` job（`windows-latest`、Python 3.11）跑 `tests/test_asm.py` 与 `tests/run_tests.py`。

## v1.0 — 可交付版本

一门类 Python 语法、直接编译成 x86-64 机器码的独立语言，产物为零依赖静态 ELF（典型 39–43 KB，无 dynamic section）。

**语言**：缩进分块、函数与递归、if/elif/else、while、for-in、break/continue/pass、增强赋值、链式比较、`**`、`assert`、`try/except` + `error()`、切片、列表与字典字面量、推导式、定点三位小数。

**值模型**：64 位 tagged word（整数 / 对象指针 / 布尔 / None / 可选定点档）；整数是 61 位有符号（`-2^60 … 2^60-1`）；整数不进堆；堆对象 32 字节头 + 数据区；字典为开放寻址哈希表。

**内存**：64 MiB 匿名 mmap 上的 bump allocator，无 GC / 无 free；内建类型自带按尺寸对象池，只回收确定无人引用的临时块；`heap_used()` / `heap_reset(mark)` 提供显式刻度。

**系统能力**：约 30 个直接发出的 Linux 系统调用，69 个内建函数，覆盖文件、目录、进程、环境、参数、时间、明文 TCP/UDP/DNS/HTTP、设备文件读写与 mmap、端口访问（需权限）。

**编译期**：局部整数变量不动点推断、全程序参数整数推断、条件整数比较原生跳转、热点局部变量寄存器驻留（程序含 `try` 时整程序禁用）、最短指令编码；全程序扫描决定值标签档（默认 `auto`，另有 `compat` / `float`），未启用档位的运行时分支完全不发射。未定义变量（带行号）与用 `def` 重定义内建函数名是编译期错误；内建名是保留名。

**测试与验证**：`tests/run_tests.py` 共 **80** 条 = 58 条运行用例（编译成真 ELF → 执行 → 与 Python 预言机逐字节比对）+ 10 条运行期诊断 + 12 条编译期诊断；`tests/test_asm.py` 有 **133 条固定向量/ELF 断言**与 **79,956 组编码往返组合**；11 个示例、18 课（第 0–17 课）零基础教程、CI 与 Makefile。产物大小实测：`hello.larkfly` 40032 字节（约 39.1 KB），`--flavor float` 40848 字节，`examples/fixed.larkfly` 41704 字节；11 个示例 40032–43800 字节（约 39–43 KB）。

**交付前修复（本轮）**：

- **`try/except` 语义**：handler 内再抛错向**外层** handler 传播（没有外层就终止程序）；`try` 里的 `return` 保留返回值；`break`/`continue`/`return` 正确卸载已安装的 handler。
- **整数范围纠正为 61 位**：带标签整数的载荷 61 位有符号（`-2^60 … 2^60-1`）；字面量越界是编译期错误（带行号）；新增可被 `try/except` 捕获的运行时诊断 `Larkfly runtime error: integer overflow`（未捕获时 stderr + 退出码 1），覆盖 `+ - * ** // %`、`abs`、一元负号与 `int()`；`int("-1152921504606846976")` 是合法的最小值。
- **定点小数**：值为 `(m << 3) | 3`，`m = value * 1000` 是 61 位有符号数，范围 `-1152921504606846.976 … 1152921504606846.975`；正的越界字面量编译期报错，`-1152921504606846.976` 合法；定点与整数的混合加减按 61 位 `m` 检查溢出。
- **整数与定点小数的比较**：`< <= > >=` 按数值大小比较（`2 < 2.0` 为 `False`、`2 >= 2.0` 为 `True`）；`==` / `!=` 仍按"整数与小数类型不同、恒不相等"处理（`2 == 2.0` 为 `False`）。
- **含 `try` 的程序禁用寄存器驻留**：程序里只要出现 `try`，整个程序都不把局部变量放进寄存器（性能提示，不是使用限制）。
- **运行时例程调用保护 `r13`–`r15`**：调用运行时例程时保存/恢复驻留寄存器，避免覆盖调用方驻留的局部变量。
- **`>6` 个参数的函数**：第 7 个及以后的参数按正确栈偏移读取；实参从左到右求值（与 ≤6 参数一致）。
- **常量折叠**：每个子表达式都按 61 位范围检查；含越界字面量的常量表达式成为编译期错误，`(2^60-1+1)-1` 这类运行期才溢出的表达式会报可捕获的溢出，不再被折叠吞掉；`-2 ** 60` 解析为 `-(2**60)`，运行期报溢出。
- **分配尺寸回绕护栏**：分配尺寸在 `+7`、`+对象头`、`列表容量 * 8` 等加法/乘法处检查回绕，回绕时报 `out of heap memory`。
- **编码器 `setcc_r` 的 REX 前缀缺陷**：修正 `spl/bpl/sil/dil` 四寄存器的编码。
- **其它运行时/代码生成修复**：未定义变量编译期诊断；内建名保留（不能用 `def` 重定义，普通变量仍可用内建名）；`fold` 中间溢出；整数/定点混合比较标签位；`int()` 符号处理（`-2^60` 合法）；`rt:slice` 列表路径多余的 8 倍分配；空串重复提前返回；定点最小值字面量。
- **回归与单元测试**：新增 `dict_stress`（200 键：插入触发多轮扩容、删一半产生墓碑、再查与重插）、`fixed_min_literal` 等运行与编译期诊断用例；`tests/test_asm.py` 扩充为 133 条固定向量/ELF 断言 + 79,956 组往返组合；`Makefile` 有 `unittest` 目标并纳入 `ci`，CI 有对应步骤。
- **文档对齐**：统一整数位宽、测试数量、断言/往返数字、内建函数计数、产物大小与功能清单，去掉过期的"无小数 / 无 `try/except` / 无切片"等表述。
- **zip 中文文件名编码修正**：打包 zip 时中文文件名编码修正。
- **编码器往返测试的 capstone 依赖已声明**：新增 `requirements-dev.txt`（`capstone>=5`），CI 在跑 `tests/test_asm.py` 前安装；固定断言仍只需 Python、任何平台可跑，缺少 capstone 时往返段给出 SKIP 而非失败（退出码 0），有 capstone 时照常校验 79,956 组往返组合。

## 预发布阶段记录（v1.0 之前）

> 这一节是 v1.0 交付前的历史记录；其中的"62 位整数 / 46 项回归 / 约 90 个内建函数"等数字与当时的实际不符，已在 v1.0 一节更正，仅作历史保留。

一门类 Python 语法、直接编译成 x86-64 机器码的独立语言，产物为零依赖静态 ELF（典型 39–43 KB，无 dynamic section）。

**语言**：缩进分块、函数与递归、if/elif/else、while、for-in、break/continue/pass、增强赋值、链式比较、`**`、`assert`、`try/except` + `error()`、切片、列表与字典字面量、推导式、定点三位小数。

**值模型**：64 位 tagged word（整数 / 对象指针 / 布尔 / None / 可选定点档）；整数不进堆；堆对象 32 字节头 + 数据区；字典为开放寻址哈希表。

**内存**：64 MiB 匿名 mmap 上的 bump allocator，无 GC / 无 free；内建类型自带按尺寸对象池，只回收确定无人引用的临时块；`heap_used()` / `heap_reset(mark)` 提供显式刻度。

**系统能力**：约 30 个直接发出的 Linux 系统调用，约 90 个内建函数，覆盖文件、目录、进程、环境、参数、时间、明文 TCP/UDP/DNS/HTTP、设备文件读写与 mmap、端口访问（需权限）。

**编译期**：局部整数变量不动点推断、全程序参数整数推断、条件整数比较原生跳转、热点局部变量寄存器驻留、最短指令编码；全程序扫描决定值标签档（默认 `auto`，另有 `compat` / `float`），未启用档位的运行时分支完全不发射。

**验证**：46 项回归（编译成真 ELF → 执行 → 与 Python 预言机逐字节比对，自带假服务、不连外网）、11 个示例、18 课（第 0–17 课）零基础教程、CI 与 Makefile。

**已知边界**：62 位整数、三位定点而非完整浮点、无 GC、无异常类体系、无类/闭包/import/切片步长、仅明文 HTTP（无 TLS）、当时仅 Linux x86-64（v1.1 起新增 Windows x64 原生目标）。详见 [功能介绍](docs/Larkfly功能介绍.md)。

## 早期阶段（已归档在历史产物中）

1. 纯计算版：4.6–7.4 KB，整数/字符串/列表/推导式/函数递归。
2. 胶水版：加入文件、命令、文本处理、字典与对象池。
3. 硬件与网络版：直接发 syscall 的 TCP/UDP/DNS/HTTP、设备文件与 mmap、端口指令。
4. 语法体验与档位版：`try/except`、切片、跳转跟随、堆刻度、量体裁衣的定点小数标签档。
