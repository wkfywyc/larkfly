# Larkfly

![Python](https://img.shields.io/badge/Python-3.8%2B-blue)
![Platform](https://img.shields.io/badge/platform-Linux%20x86--64-orange)
![Tests](https://img.shields.io/badge/tests-80%20cases-informational)
![License](https://img.shields.io/badge/license-MIT-green)

**写着像 Python，编译出来是真正的 x86-64 机器码。**

Larkfly 是一门从零实现的自创编程语言，最初作为「压力大测试」而写，后来扩成**能部分替代 Python 的胶水语言**：读文件、跑系统命令、切分文本、哈希字典统计、落盘汇总、列目录、读输入与时间、收发 TCP/UDP、当服务端、查 DNS、抓明文 HTTP，以及把设备当文件读写与映射——全部在一个**零依赖静态 ELF** 里完成。

整个工具链不调用 gcc、不调用汇编器、不链接 libc、不依赖任何外部运行时：缩进敏感的词法/语法分析、带标签的值模型、以机器码发射的运行时、x86-64 指令编码器、ELF64 可执行文件写入器，都是本项目自己的代码。产物只通过 Linux 系统调用与外界交互，`readelf -d` 显示没有 dynamic section。

| 想看什么 | 去哪 |
|---|---|
| 零基础从 Hello 学到小数与档位（18 课，第 0–17 课） | [入门教程](docs/Larkfly入门教程.md) |
| 能干什么 / 明确不能干什么 / 一页速查 | [功能介绍](docs/Larkfly功能介绍.md) |
| 胶水套路、硬件与网络内建全表、内存管理边界 | [GLUE 指南](docs/GLUE.md) |
| 想直接改编译器 | 本文「编译器架构」一节 + [贡献说明](CONTRIBUTING.md) |

---

## 快速开始

要求：**Linux x86-64** + Python 3.8+（CI 验证的是 3.11；**只有编译时用到**，生成的二进制不装 Python 也能跑）。

```bash
# 编译并运行第一个程序
python3 larkflyc.py examples/hello.larkfly -o hello --run --size
# hello: 40032 bytes
# Hello, Larkfly!

# 看这个程序启用了哪些"格子"（值标签档）
python3 larkflyc.py examples/fixed.larkfly -o fixed --run --tags
# fixed: tags = int, ptr, bool, none, fixed

# 自己验一遍：80 项（编译 + 运行 + 诊断核对，需要 Linux x86-64）
python3 tests/run_tests.py
```

`larkflyc.py` 参数：

| 参数 | 作用 |
|---|---|
| `source` | `.larkfly` 源码路径 |
| `-o / --output` | 输出可执行文件（默认与源码同名去扩展名） |
| `--run` | 编译后立刻执行并回显输出 |
| `--size` | 打印产物字节数 |
| `--tags` | 打印该程序启用的值标签档 |
| `--flavor auto\|compat\|float` | 选择发行档（见下） |

更多可用 `make help`，或 `python3 larkflyc.py --help`。

---

## 语言速查

```python
# 缩进分块、注释、无类型声明
x = 1 + 2 * 3
name = "Larkfly" "!"          # 相邻字符串字面量自动拼接

def fib(n):                 # 函数、递归
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)

for i in range(10):         # for / while / break / continue / pass
    if i % 2 == 0:
        continue
    print(i)

# 列表、负下标、拼接、嵌套、推导式、项赋值、切片
a = [1, 2, 3] + [4]
a[-1] = 99
print(a[-1], [[1], [2]][0][0], a[1:3])
squares = [x * x for x in range(1, 11)]

# 字典字面量、下标读写、键成员判断、按键遍历、删除
d = {"k": 1, "other": "text"}
d["new"] = 2
print(d, d["k"], "k" in d, keys(d), pop(d, "new"))

# 定点小数（最多三位，按程序量体裁衣地启用）
print(12.5 + 0.25, 1.5 < 2.0, str(3.75))

# 出错能拦下来
try:
    print(1 // 0)
except:
    print("caught:", error())

# 系统胶水
write("/tmp/t.txt", "hi\n")
print(read("/tmp/t.txt"), run("echo hello")["code"])

# 网络（明文 TCP / DNS / HTTP）
print(http_get("127.0.0.1", 8080, "/")["code"])
```

**已支持**：整数四则运算（`/` 与 `//` 同为向下取整除法，余数符号跟随除数，与 Python 一致）、`**`、链式比较、`and`/`or`/`not`、短真值、`True`/`False`/`None`、字符串（转义、拼接、字典序、索引、`in`、切分/连接/去空白/查找/替换/大小写）、列表（拼接、索引、嵌套、相等、`in`、推导式、项赋值）、字典（开放寻址哈希表、键遍历、删除、打印）、函数与递归、`if/elif/else`、`while`、`for-in`、`break`/`continue`/`pass`/`return`、增强赋值、`assert`、`try/except` + `error()`、切片、定点小数、`heap_used`/`heap_reset`，以及 69 个内建函数（完整清单见 [功能介绍](docs/Larkfly功能介绍.md)）。`try` 里的 `return` 会保留返回值，`return`/`break`/`continue` 都会卸载已安装的 handler；handler 内再抛错会向外层 handler 传播。

**已知限制**：整数是 61 位有符号（-2^60 … 2^60-1，无大整数），字面量越界与含越界字面量的常量表达式是编译期错误；`-2 ** 60` 解析为 `-(2**60)`，运行期报溢出，`-1152921504606846976` 这种字面量才可直接写最小值；`int()` 与常量折叠同样按 61 位检查（`int("-1152921504606846976")` 合法，`(2^60-1+1)-1` 这类表达式会报可捕获的溢出）；小数是三位定点而非完整浮点，范围 `-1152921504606846.976 … 1152921504606846.975`（载荷 `m = value*1000` 是 61 位有符号数；正的越界字面量编译期报错，`-1152921504606846.976` 合法）；内建函数名是保留名，不能用 `def` 重定义（普通变量仍可用内建名，但 `len(...)` 这类调用始终解析到内建）；未定义变量是编译期错误（带行号）；不支持嵌套函数、闭包、类、切片步长、异常类体系、关键字参数、`import`/标准库、结构化字典相等；无垃圾回收（bump allocator，64 MiB 堆）；错误信息是简短固定诊断串（编译期错误带行号；运行期整数溢出等错误默认 stderr + 退出码 1，可被 `try/except` 接住）；网络仅明文 TCP/UDP / HTTP 1.0，无 TLS/HTTPS、无内建重试与跳转；端口 I/O 需管理员权限；仅 Linux x86-64。

---

## 发行档：同一份源码，不同产物

编译前先做一次**全程序扫描**，决定这个二进制需要哪些可选值标签；没用到的档位，其运行时分支与例程**一个字节都不发射**。

```bash
python3 larkflyc.py examples/hello.larkfly -o h0 --tags             # int, ptr, bool, none
python3 larkflyc.py examples/fixed.larkfly -o h1 --tags             # ... , fixed
python3 larkflyc.py examples/hello.larkfly -o h2 --flavor float --tags  # 强制装小数档
python3 larkflyc.py examples/fixed.larkfly -o h3 --flavor compat   # 报错：小数被禁
```

| 档 | 规矩 |
|---|---|
| `auto`（默认） | 量体裁衣：出现小数点字面量才启用 `fixed` 档 |
| `compat` | 只认基础四档，见到小数直接编译期报错，产物最小 |
| `float` | 不管用没用都装上小数档 |

`fixed` 档：值表示为 `(m << 3) | 3`（`m = value * 1000`），三位定点（范围 `-1152921504606846.976 … 1152921504606846.975`；`m` 是 61 位有符号数，正的越界字面量是编译期错误，`-1152921504606846.976` 合法），加减/比较/打印/`str()`/真假判断可用，**不进堆、不额外借库**。实测同一份 `hello.larkfly` 不装档 40032 字节、强装 40848 字节（多 816 字节），运行时间无差别。整数与定点小数的顺序比较（`< <= > >=`）按数值大小，`2 < 2.0` 为 `False`、`2 >= 2.0` 为 `True`；`==`/`!=` 仍按“整数与小数类型不同、恒不相等”处理（`2 == 2.0` 为 `False`）。不支持小数乘除与负号作用于变量——规则详见[教程第 17 课](docs/Larkfly入门教程.md)。

---

## 值模型

所有 Larkfly 值都是一个 64 位带标签的字（tagged word）：

| 低 3 位 | 含义 | 载荷 |
|---|---|---|
| `000` | 整数 | `n << 3`，61 位有符号（-2^60 … 2^60-1） |
| `001` | 堆对象指针 | `addr = v & ~7` |
| `010` | 布尔 | `False=0x02`，`True=0x0A` |
| `011` | 定点小数（可选档） | `m << 3`，`m = value * 1000`（`m` 也须装进 61 位） |
| `100` | None | `0x04` |

堆对象（字符串/列表/字典）为 32 字节头 + 数据区：`type, len, cap, data_ptr`。`type`：1=字符串、2=列表、3=字典。列表元素与字典键值也是 tagged word，因此可自然嵌套。字典是开放寻址哈希表（FNV 风格哈希 + 线性探测 + 墓碑 + 2 的幂槽数 + 3/4 负载因子扩容 rehash），`keys(d)`/`for k in d` 给出的是哈希槽顺序，**不是插入顺序**。

分配器是 64 MiB 匿名 `mmap` 上的 bump pointer；内建类型另配按尺寸分格的对象池，只回收例程内部确定无人再用的临时块（**与用户写的列表字典完全分开**）。列表扩容采用复制式追加（`push` 返回新列表），`join`/`replace` 用两趟扫描单次分配以减少 arena 消耗。真值规则与 Python 一致；缺键的字典索引返回 `None`。

---

## 编译器架构

```
源码 -> 缩进感知词法器 -> Pratt 解析器 -> AST
     -> 后端直接发射 x86-64 指令字节（无 IR 文本、无汇编步骤）
     -> 标签回填 -> ELF64 头 + 单个 PT_LOAD 段
```

| 文件 | 职责 |
|---|---|
| `larkfly/frontend.py` | 缩进栈、词法、Pratt 表达式解析、AST 节点、字典字面量与下标赋值 |
| `larkfly/asm.py` | x86-64 指令编码器（REX/ModRM/SIB/立即数）、标签与回填、ELF64 写出 |
| `larkfly/runtime.py` | 以机器码发射的运行时：系统调用、分配器、算术/比较/相等、字符串/列表/哈希表、打印、文件/目录/进程/环境/时间、DNS/socket/HTTP、设备与端口、`_start` |
| `larkfly/codegen.py` | 档位扫描、槽位分配、静态类型推断、语句与表达式代码生成、内建与用户函数调用 |
| `larkflyc.py` | 命令行入口 |

关键实现选择：

- **固定加载地址** `0x400000` 的 `ET_EXEC`，全部绝对寻址，无需重定位表、动态链接器与 GOT。
- **无 libc**：直接使用约 30 个 Linux 系统调用；`_start` 先保存 `argc/argv/envp`，再 `mmap` 堆，最后 `call main`。
- **寄存器约定**：前 6 个参数走 `rdi,rsi,rdx,rcx,r8,r9`，返回值 `rax`；热点局部变量可驻留 `r13-r15`；`syscall` 会破坏 `rcx/r11`，运行时例程用统一 `_push/_pop` 保护状态。
- **编译期静态推断**：局部整数变量不动点分析 + 全程序参数整数推断（乐观最大不动点）+ 条件整数比较原生跳转；推断不确定一律走动态分派以保证语义等价。
- **最短指令编码**与 `rep stosq` 帧批量初始化；分支统一 rel32 回填。
- **优化实话**：指令数下降约 20%，但墙钟时间无可靠差异——现代 CPU 会隐藏这部分开销；`gcc -O2` 能把整个循环在编译期算成常数。Larkfly 不含整套循环优化器。

---

## 性能

基准脚本：`python3 benchmarks/bench.py`（Larkfly 原生二进制 vs CPython 3.12 vs `gcc -O2`，取 3 次最优；**gcc 仅作对照，不参与 Larkfly 编译**）。最近一次结果见 [`benchmarks/results.json`](benchmarks/results.json)：

| 任务 | Larkfly 原生 | CPython | C -O2 | Larkfly / CPython |
|---|---|---|---|---|
| `fib(32)` 递归 | 14.8 ms | 168.0 ms | 4.3 ms | **11.4×** |
| 1e7 次整数累加循环 | 13.8 ms | 608.9 ms | 5.7 ms | **44.1×** |

> 以上为单机实测，数字会随机器负载波动；相对倍数比绝对毫秒更值得看。

编译产物典型 **39–43 KB**（小数档 +约 0.8 KB），含完整运行时、网络例程与静态缓冲；早期纯计算版为 4.6–7.4 KB。实测 `examples/hello.larkfly` 40032 字节、`examples/fixed.larkfly` 41704 字节，11 个示例在 **40032–43800** 字节之间（约 39–43 KB）。从首版到当前，`fib(32)` 由约 153 ms 降到 15 ms 量级，主要优化依次为帧批量初始化、最短立即数/地址编码、布尔真值静态快路径、寄存器传参、局部整数推断、全程序参数整数推断；扩功能未造成回退。

---

## 验证

```bash
make test        # 或 python3 tests/run_tests.py（需要 Linux x86-64）
make unittest    # 或 python3 tests/test_asm.py（固定断言纯 Python、任何平台；往返需 capstone，缺失时自动跳过）
make examples    # 逐个编译 examples/*.larkfly
make bench       # 需要 gcc，仅用于对照
```

`tests/run_tests.py` 共 **80** 条：58 条把 Larkfly 程序编译成真 ELF、真跑起来，输出与 Python 预言机逐字节比对；10 条核对运行期诊断（stderr 文案与退出码 1）；12 条核对编译期诊断（报错文案里的关键字）。整套回归需要 **Linux x86-64**。覆盖：算术与优先级、向下取整除法与取模符号、字符串、列表与嵌套、推导式、真值短路、控制流、递归与嵌套调用、类型转换、成员判断、动态类型边界、胶水字符串处理/字典/文件/子进程/argv/env/端到端流水线/语言层/文件系统、网络（自带假 DNS、假 HTTP、假 TCP 客户端、假 UDP 发送方，**不连外网、不用管理员权限**）、自当 TCP 服务端、UDP 收发、HTTP POST、原始响应、设备文件与 mmap 读写、端口授权、错误可捕获、`try/except` 向外传播与 `try` 内 `return`/`break`/`continue`、切片、HTTP 跳转跟随、堆刻度重置、定点小数标签档与定点溢出、整数边界与整数溢出、超过 6 个参数的调用与实参从左到右求值、寄存器驻留安全、`dict_stress`（200 键字典：插入触发多轮扩容、删一半产生墓碑、再查与重插），以及除零/类型错误/越界/断言失败的运行时诊断和未定义变量、内建名重定义等编译期诊断。

`tests/test_asm.py` 是编码器 / ELF 单元测试：**133 条固定向量/ELF 断言**覆盖指令编码向量、标签回填、ELF 头/程序头与真实产物不变量，**只需 Python、不依赖 Linux，任何平台都能跑**；**79,956 组编码往返组合**用 `capstone` 解码校验，需要 `pip install -r requirements-dev.txt`（CI 已安装），未安装时该段自动跳过并打印 SKIP 说明，固定断言照常运行。

**交付验证**：v1.0 交付前，这套 80 项回归在 Windows 上通过 x86-64 用户态模拟器（Unicorn + BusyBox-w32 作为 `/bin/sh` + 真实回环 socket）完整跑过：修复后的代码 **80/80 通过**；修复前的预发布快照在当时的 70 条检查上有 **14 项失败**（`try` 内再抛错无限重入、整数静默回绕、多参数栈偏移错、寄存器驻留被冲掉等）。真实 Linux x86-64 仍是参考环境，建议用 `make ci` 复跑。

CI 见 [`.github/workflows/ci.yml`](.github/workflows/ci.yml)，在 Ubuntu x86-64 上自动跑回归、编码器/ELF 单元测试与全示例编译（跑单元测试前会安装 `requirements-dev.txt`）。

---

## 目录

```
larkflyc.py                    编译器 CLI
larkfly/                       编译器与运行时（Python 实现，仅编译期使用）
docs/Larkfly入门教程.md        零基础 18 课教程（第 0–17 课）
docs/Larkfly功能介绍.md        功能清单与边界
docs/GLUE.md                胶水模式指南与内建全表
examples/                   11 个 .larkfly 示例 + 1 个辅助服务脚本
tests/run_tests.py          80 项回归（编译 + 运行 + 逐字节比对，需要 Linux x86-64）
tests/test_asm.py           编码器 / ELF 写入器单元测试（固定断言纯 Python，133 条；79,956 组往返需 capstone，缺失时跳过）
requirements-dev.txt        开发依赖（仅 tests/test_asm.py 的 capstone 往返测试）
benchmarks/                 基准脚本与结果记录
.github/workflows/ci.yml    GitHub Actions
Makefile / CONTRIBUTING.md / CHANGELOG.md / LICENSE
```

---

## 许可

[MIT](LICENSE) — 编译器与运行时均为本项目原创实现；`examples/redirect_server.py` 与测试中的假服务脚本同样在此许可下。
