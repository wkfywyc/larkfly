# 参与 Larkfly

欢迎提 issue、改文档、加示例或改编译器。这是个刻意保持极简的教学型项目，几条约定先说在前面。

## 本地跑起来

```bash
# Linux
python3 larkflyc.py examples/hello.larkfly -o hello --run
python3 tests/run_tests.py        # 80 项回归，改任何编译器代码后必跑（Linux 上编 ELF）
python3 tests/test_asm.py         # 编码器 / ELF 单元测试：133 条固定断言任何平台都能跑；79,956 组往返组合需 capstone（pip install -r requirements-dev.txt），缺失时自动跳过
make examples                    # 确认全部示例仍能编译

# Windows（PowerShell / cmd）：原生 .exe，不需要 make
python larkflyc.py examples\hello.larkfly --target windows -o hello.exe --run
python tests\run_tests.py         # 80 项回归，Windows 上直接跑 .exe
python tests\test_asm.py          # 固定断言在 Windows 上同样校验 ELF（target="linux"），往返段需 capstone
```

需要 Python 3.8+（CI 验证的是 3.11）；编译器是纯 Python，可在 Linux、Windows（以及 macOS）上运行。默认 `--target auto` 按宿主平台产出：Windows→PE64 `.exe`，其它→ELF64；`--target linux` / `--target windows` 可显式选择或交叉编译，但生成的 ELF 只能在 Linux x86-64 上跑，PE64 只能在 Windows 上跑。

`tests/test_asm.py` 的固定断言只需 Python；往返性质测试需要可选的开发依赖 `capstone`（`pip install -r requirements-dev.txt`，CI 已安装），缺失时自动跳过。

## 两个后端

Larkfly 有两个输出后端，共享同一套前端、代码生成器与绝大部分运行时机器码：

- **Linux**（`--target linux`，非 Windows 宿主上的默认）：`runtime.py` 直接内联 Linux x86-64 `syscall`，`asm.py` 写 ELF64。
- **Windows**（`--target windows`，Windows 宿主上的默认）：`asm.py` 写 PE64；`runtime.py` 只在 OS 边界按 `target` 分支；`winrt.py` 的 `rt:win_syscall` 垫片与 Windows 专用例程（`_start`、`args`、`env`、`run`、端口 I/O 禁用）用 Win32/Winsock 实现同一套运行时语义；只有垫片与这些例程调用 WinAPI。

新增或修改系统相关功能（文件、目录、进程、环境、时间、socket、设备、mmap 等）时，**两条路径都要考虑**：Linux 侧看 `runtime.py` 里的内联 syscall/例程，Windows 侧看 `winrt.py` 的 shim 映射与 Windows 专用例程（以及是否需要新的 PE 导入）。只改 Linux 分支，Windows 目标会在运行时得到 `-ENOSYS` 或错误结果。

改 `runtime.py`、`asm.py`、`codegen.py` 时**不要改变 Linux 目标产物**：对 `examples/` 与测试用例源以 `target="linux"` 编译，和 v1.0 基线逐项比对 sha256（开发工作区可用 `win-work\linux_hash_check.py` / `win-work\baseline_hashes.py`，或自写哈希对比）。注意 `tests/run_tests.py` 的用例源会按宿主平台改写路径与命令（Windows 上 `WIN=True`），在 Windows 上直接导入得到的 `CASES` 不是 Linux 基线源；复核 Linux 字节时要么在 Linux 上跑，要么强制 `WIN=False` 还原 Linux 用例文本（`win-work\linux_hash_check.py` 就是这么做的）。

## 改代码前要知道的

- 编译器是 `larkfly/` 下六个文件（`frontend.py`、`asm.py`、`runtime.py`、`codegen.py`、`winpe.py`、`winrt.py`）+ `larkflyc.py`，没有外部依赖，也不调用 gcc/汇编器/链接器。
- `larkfly/runtime.py` 里的"函数"其实是**用 Python 发射机器码字节**；改它要懂一点 x86-64 编码（REX / ModRM / SIB / rel32 回填）。
- 值模型是 64 位 tagged word（低 3 位为标签），整数是 `n<<3`；**任何新种类都要先想清楚它占哪个标签号**，以及是否走 `--flavor` 档位条件化发射。
- 运行时例程用 `_push/_pop` 保护寄存器状态；`syscall` 会破坏 `rcx/r11`。Windows 目标的 `rt:win_syscall` 垫片保持除 `rax/rcx/r11` 外的寄存器；只有它与 Windows 专用例程在调用 WinAPI 时遵守 Win64 ABI（`rcx,rdx,r8,r9` + 32 字节影子空间、16 字节栈对齐），生成代码不直接调 WinAPI。
- 静态推断走"证明不了就动态兜底"的路线，别为了速度赌语义。

## 加功能的最小流程

1. `larkfly/frontend.py`：加 AST 节点 / 词法 / 语法。
2. `larkfly/codegen.py`：加到 `program_features()` 的遍历、各分析器（`collect_names`、`collect_calls_expr`、`collect_assign_info`、`count_uses` 等）、语句与表达式发射、内建表。新增内建函数必须同时登记到 `Compiler.GLUE_BUILTINS`（表驱动分发）或 `Compiler.SPECIAL_BUILTINS`（`call()` 里单独处理）；`BUILTIN_NAMES` 由两者派生，漏登记会让 `def` 重定义检查漏掉它，也可能让静态类型推断误优化。
3. `larkfly/runtime.py`：加机器码例程（若需新系统调用，注意错误返回的 `-errno` 约定）；若这个系统调用/例程在两个目标上行为不同，同时补 `larkfly/winrt.py` 的映射或 Windows 专用例程。`winrt.py` 里的 `rt:win_syscall` 按 Linux syscall ABI 收参并返回 `rax`（失败为小负数 errno），所以有时 Windows 这一侧只需要加一条映射；如果 Windows 没有对应能力，就按现有做法返回明确的 `-errno` 或在文档写明不支持。
4. **新算术要接溢出检测**：整数结果超出 61 位（`-2^60 … 2^60-1`）、定点载荷 `m = value*1000` 超出 61 位，都要走 `rt:err_ovf`，让 `Larkfly runtime error: integer overflow` 可作为可被 `try/except` 捕获的运行时诊断；同时补正常值与溢出边界的用例。
5. `tests/run_tests.py`：加一个 `case(name, 源码, Python 预言机)`，与 Python 输出逐字节对齐；用例若涉及路径/命令，按 `WIN` 分支生成（Linux 用 `/tmp/...` 与 POSIX shell，Windows 用 `C:/...` 与 cmd），让两个平台都能原生跑。改编码器或 ELF 写入器时，同时补 `tests/test_asm.py` 的字节向量 / ELF 断言并运行它（当前 133 条固定断言 + 79,956 组往返组合）；`test_asm.py` 里检查 ELF 产物的 `compile_source` 固定传 `target="linux"`，这样在 Windows 上跑也校验 ELF 而不是宿主 PE；改编码器/ELF 时先 `pip install -r requirements-dev.txt`，再完整跑 `tests/test_asm.py`。
6. 更新 `README.md`、`docs/`，并在 `CHANGELOG.md` 记录语义变化；改语义要同时更新文档与 `CHANGELOG.md`，必要时加 `examples/` 示例。
7. `make ci` 全绿再提交；Windows 上没有 make 时按 CI 的 `windows` job 跑 `python tests\test_asm.py` 与 `python tests\run_tests.py`。

## 提交建议

- PR 里说清"改了哪一层、代价挪到哪、哪些边界没动"。
- 性能数字请附机器与测法；本项目拒绝把营销式倍数当结论。
- 保持产物零依赖、无 libc、无动态链接：Linux 目标只发 Linux syscall，Windows 目标只导入系统 `KERNEL32.dll`/`WS2_32.dll`；这条是立身之本，不因加功能让步。
