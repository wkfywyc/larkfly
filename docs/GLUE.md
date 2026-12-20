# Larkfly 胶水模式指南

> Larkfly 原本是「类 Python 语法 → 裸 x86-64 机器码」的压力测试，后来扩成**能部分替代 Python 的胶水语言**：读文件、跑系统命令、切分文本、字典统计、落盘汇总、读 argv/环境变量、列目录、**直接发 syscall 收发网络包与抓 HTTP**，全在一个零依赖的静态可执行文件里完成（Linux ELF64 / Windows PE64 `.exe`）。

编译器仍只用 Python（`larkflyc.py`），产物仍不依赖 Python、libc、动态链接器。Linux 目标直接发系统调用，Windows 目标由 `winrt.py` 的 `rt:win_syscall` 垫片把同一套调用映射到 Win32/Winsock；两边都是**直接发机器码例程**，没有引入 C 运行时，也没有链接任何第三方库。

---

## 一、它现在能粘什么

```bash
python3 larkflyc.py examples/pipeline.larkfly -o pipeline --size
./pipeline one two
```

```
freq: {"alpha": 3, "beta": 2, "gamma": 1}
keys: [alpha, beta, gamma]
alpha: 3 missing: None
wc: 6 /tmp/larkfly_pipeline.txt code: 0
...
```

这组命令与输出是 Linux 写法。Windows 下把 `python3` 换成 `python`、路径用反斜杠并加 `--target windows`：`python larkflyc.py examples\pipeline.larkfly -o pipeline.exe --target windows --size`；示例里的 `/tmp/...`、`wc`、`grep`、`rmdir`、`echo hi; ...` 也都是 Linux 写法，Windows 上用 `C:/...` 路径与 cmd 命令（`find /c /v ""` 代替 `wc -l`、`&` 代替 `;`、`rmdir "..."` 等）。最后一行 `wc: 6 /tmp/...` 的 Windows 输出格式不同，且 `run()` 的 `out` 会保留 `\r\n`。

`examples/net.larkfly` 则演示另一条链：`run()` 起本地 HTTP 服务 → `http_get()` 直接构造请求、收响应、拆状态码与正文 → 原始 `tcp_open/send/recv/close` → 回收服务进程。全程没有 `subprocess`/`requests`/`socket` 模块这些概念，只有内建。

---

## 二、语言层新增

| 写法 | 说明 |
|---|---|
| `{"a": 1, "b": 2}` | 字典字面量，键/值可为任意表达式 |
| `xs[1] = v` / `xs[-1] = v` | **列表项赋值**，支持负下标，越界报 `index out of range` |
| `d[k] = v` | 字典项赋值（目标必须是具名变量，且只支持 `=`） |
| `pop(d, key)` | 删除键并返回旧值；缺键返回 `None` |

字典内部从「线性槽数组」换成了**开放寻址哈希表**：FNV-1a 风格哈希 + 线性探测 + 墓碑标记，槽数是 2 的幂，负载因子超过 3/4 自动扩容并 rehash。扩容与墓碑让大量键的插入、查找、删除保持平均常数开销；代价是 **`keys(d)` 与 `for k in d` 的顺序变成哈希槽顺序，不再是插入顺序**——别依赖顺序写逻辑。回归用例 `dict_stress` 用 200 个键做插入、删一半产生墓碑、再查与重插的压测。

编译期还会检查未定义变量（`undefined variable`，带行号）；内建函数名是保留名，不能用 `def` 重定义（`cannot redefine builtin 'x'`），普通变量仍可使用内建名，但 `len(...)` 这类调用始终解析到内建。

两个**不同**字典对象之间 `==` 恒为 `False`（同一对象仍为 `True`），暂未实现结构化字典相等。

---

## 三、API 全表

### 进程与系统（已有）

| 函数 | 返回 | 说明 |
|---|---|---|
| `args()` | 字符串列表 | 命令行参数，含 argv[0] |
| `env(name)` | 字符串或 `None` | 环境变量，缺失返回 `None` |
| `exit(n)` | 不返回 | 以退出码 `n` 结束进程 |
| `run(cmd)` | 字典 `{"out", "code"}` | Linux：`/bin/sh -c`，捕获 stdout 与退出码；Windows：`%ComSpec% /c`（缺省 `cmd.exe`），`out` 同时包含 stdout 与 stderr，字节原样（含 `\r\n`） |
| `exists(path)` | 布尔 | 文件是否存在 |
| `read(path)` | 字符串或 `None` | 读整个文件；失败返回 `None` |
| `write(path, s)` / `append(path, s)` | 字节数或 `None` | 覆盖写 / 追加写 |

**`run()` 的一个坑**（Linux）：它靠 pipe 的 EOF 判断子进程结束。后台服务必须把 stdout/stderr 重定向走，且要**用 PID 文件精确回收**，不要用 `pkill -f`（会匹配到调用方 shell 自己的命令行）。正确写法见 `examples/net.larkfly`。Windows 版 `run()` 用 `CreateProcessA` 等待子进程结束，不使用 `fork/exec`，但走的是 cmd，命令语法与引号规则要按 cmd 来。子进程的 stdin 固定为 NULL（不继承宿主），需要读 stdin 的命令会立刻拿到 EOF；要喂数据请先把内容写进文件再用命令读取。父子进程间只能交换 stdout/stderr 文本，不能通过 stdin 流式输入。`env()` 在 Windows 上对缺失或空值都返回 `None`（Linux 空值返回 `""`）。

### 新增：输入、时间、文件系统

| 函数 | 返回 | 说明 |
|---|---|---|
| `stdin()` | 字符串 | 读 fd 0 到 EOF，按 8 KB 分块 |
| `time()` | 整数 | `clock_gettime(CLOCK_REALTIME)` 秒数，失败返回 `-1` |
| `sleep(ms)` | `None` | `nanosleep`，参数是**毫秒** |
| `getcwd()` | 字符串或 `None` | `getcwd` |
| `listdir(path)` | 名字列表或 `None` | `getdents64`，自动跳过 `.` / `..` |
| `mkdir(path)` / `remove(path)` / `rename(a, b)` | 布尔 | `mkdir` / `unlink` / `rename` |

表里写的是 Linux 实现。Windows 目标由 `winrt.py` 映射到等价 Win32 调用（`GetCurrentDirectoryA`、`FindFirstFileA`/`FindNextFileA`、`CreateDirectoryA`、`DeleteFileA`、`MoveFileA`、`GetSystemTimeAsFileTime`、`Sleep` 等），语义相同；`sleep()` 受系统时钟粒度（约 15.6 ms）影响，`time()` 只取秒。

`listdir` 与 `run` 一样是「胶水友好」的：拿目录项直接转成 Larkfly 字符串对象塞进列表，没有 `dirent` 结构体暴露给用户。Windows 上同一时刻只支持一次目录遍历（目录表 16 项、套接字表 64 项、mmap 视图表 16 项，超限失败）。路径、参数、环境变量与目录项都走 ANSI（A 系列）API，非 ASCII 按系统 ANSI 代码页处理，不等同 UTF-8。

### 新增：网络

| 函数 | 返回 | 说明 |
|---|---|---|
| `tcp_open(host, port)` | fd（整数）或 `None` | `socket + connect`；host 可以是 IP 字面量，也会走 DNS 解析 |
| `tcp_send(fd, s)` | 整数 | 往 fd 写字节，返回写入数 |
| `tcp_recv(fd)` | 字符串 | 单次读，最多 8 KB |
| `tcp_close(fd)` | `None` | `close` |
| `dns(host, server, port)` | 点分 IP 字符串或 `None` | 手写 DNS A 查询报文，解析应答里的 A 记录 |
| `http_get(host, port, path)` | 字典 `{"code", "body"}` | 构造 `GET path HTTP/1.0`（带 Host、Connection: close），收完整响应后拆状态码与正文 |

DNS 是自己组装 QNAME 标签、发 UDP 查询、再逐字段解析应答（支持压缩名指针）实现的；Linux 上还会读取 `/etc/resolv.conf` 的第一个 `nameserver` 用于隐式解析。Windows 上读不到 `/etc/resolv.conf`（回落到 `127.0.0.53:53`），隐式解析实际不可用，跨平台请用 IP 字面量或显式 `dns(host, server, port)`。`http_get` 用 `\r\n\r\n` 定位正文起点，状态码从状态行第一个空格后取三位数字。

Windows 上 `socket/connect/bind/listen/accept/sendto/recvfrom/setsockopt` 由 Winsock 实现，`set_timeout` 把 Linux `timeval` 换算成 Windows `DWORD` 毫秒（`SO_RCVTIMEO`/`SO_SNDTIMEO`）；`tcp_send`/`tcp_recv`/`tcp_close` 通过内部 `read`/`write`/`close` 识别套接字句柄，自动落到 `send`/`recv`/`closesocket`。

**网络边界（很重要）**：只有明文 TCP/UDP / HTTP/1.0，**没有 TLS，所以没有 HTTPS**；DNS 只发一次 A 查询、无重试；`set_timeout` 能控制收发等待；`http_get` 不处理 chunked、重定向、gzip。这是「Larkfly 能碰网络了」，不是「Larkfly 有了 requests」。

### 字符串与文本（已有）

`split(s, sep)`、`lines(s)`、`join(sep, list)`、`strip(s)`、`find(s, sub)`、`startswith(s, pre)`、`replace(s, old, new)`、`upper(s)`、`lower(s)`。

`join` 与 `replace` 用两趟扫描单次分配，避免在无 GC 的 arena 上反复拼接。

### 原内建（已有）

`print`、`len`、`str`、`int`、`range`、`abs`、`min`、`max`、`push`、`dict()`、`keys(d)`。

### 档位机制（量体裁衣标签）

`compile_source(src, flavor)` 在发射前用 `program_features()` 全 AST 扫描：出现 `Fix` 字面量 → 该二进制启用 `fixed` 档（`FIX_TAG=3`，`FIX_SCALE=1000`），否则不发射任何相关分支。`emit_runtime(a, features)` / `emit_std_data(a, features)` 条件化发射 `rt:pv.fix`、`rt:fixed_str`、`rt:arith.fixa/intfix/fixboth`、`rt:cmp.fixa/intfix/fixint`、`rt:truthy.fix`、`rt:eq.fix`、`rt:to_str` 的 fix 分支。整数与定点混合运算把整数载荷 `imul 1000` 归一到定点载荷；同档比较走 `cmp.finish`。`--tags` 可核查，`--flavor compat/float` 可强制档位。

### 上一轮与本轮新增内建（全表）

**硬件**：`dev_open(path, mode)`、`dev_read(fd, n)`、`dev_write(fd, s)`、`dev_close(fd)`、`dev_seek(fd, off)`、`dev_ioctl(fd, req, arg)`、`dev_mmap(fd, off, size)`、`peek(addr, off)`、`poke(addr, off, val)`、`peek32(addr, off)`、`poke32(addr, off, val)`、`port_access(from, count)`、`port_in(port)`、`port_out(port, val)`。

**网络**：`tcp_listen(port)`、`tcp_accept(fd)`、`set_timeout(fd, ms)`、`udp_open(port)`、`udp_send(fd, host, port, data)`、`udp_recv(fd, n)`、`http_post(host, port, path, body)`、`http_raw(host, port, path)`。

**语法糖**：`**`、`//=`、`%=`、`**=`、链式比较、`"s" * n`、`get(d, k, default)`、`assert`、`try/except`、`error()`、切片、定点三位小数字面量、`--flavor`/`--tags` 档位、`heap_used()`、`heap_reset(mark)`。

**Windows 目标边界**：端口 I/O 不支持（`port_access` 恒 `False`、`port_in` 恒 `0`、`port_out` 无操作）；`dev_ioctl` 返回 `-ENOTTY`（未映射到 `DeviceIoControl`）；`dev_mmap` 用 `CreateFileMappingA`+`MapViewOfFile`，文件偏移需 64 KiB 对齐、映射长度超过文件时只到 EOF、写回在 `dev_close`/进程退出时 `FlushViewOfFile`/`UnmapViewOfFile`；`O_TRUNC` 未同时带 `O_CREAT` 时不截断。Linux 上这些能力保持不变（端口 I/O 仍需管理员权限）。

---

---

## 四、胶水套路速查

本节的代码块是 Linux 写法（`/tmp/...` 与 POSIX shell 命令）。Windows 上路径换成 `C:/...`，`run()` 用 cmd 命令：例如 `run("grep -c error /tmp/log.txt")` 改成 `run("findstr /c:\"error\" C:/tmp/log.txt")` 后用 `lines`/`strip` 自己数（或 `find /c /v ""` 数行），`wc -l` 改成 `find /c /v ""`，`echo a; echo b` 改成 `echo a & echo b`。Windows 上 `run()` 的 `out` 同时包含 stderr，并保留 `\r\n`。

### 1. 逐行处理文件 + 计数

```python
freq = dict()
for line in lines(read("/tmp/log.txt")):
    w = strip(line)
    if w == "":
        continue
    if w in freq:
        freq[w] = freq[w] + 1
    else:
        freq[w] = 1
print(freq)
```

### 2. 调外部命令并判断成败

```python
r = run("grep -c error /tmp/log.txt")
if r["code"] == 0:
    print("errors:", strip(r["out"]))
```

### 3. 列目录、筛选、改名

```python
for name in listdir("/tmp"):
    if startswith(name, "larkfly_"):
        print(name, remove("/tmp/" + name))
```

### 4. 抓网页

```python
r = http_get("127.0.0.1", 8080, "/index")
if r["code"] == 200:
    print(len(r["body"]), "OK" in r["body"])
```

### 5. 参数、环境、退出码

```python
a = args()
if len(a) < 2:
    print("usage:", a[0], "FILE")
    exit(2)
print("HOME:", env("HOME"))
```

---

## 五、架构上加了什么

| 层 | 新增 |
|---|---|
| `_start` | 保存内核给的 `argc` / `argv` / `envp` 到全局单元 |
| 系统调用 | 扩到约 30 个（新增 `openat/ioctl/setsockopt/bind/listen/accept/ioperm`）：`open, read, write, close, lseek, pipe, fork, dup2, execve, wait4, getdents64, clock_gettime, nanosleep, getcwd, unlink, mkdir, rename, socket, connect, sendto, recvfrom, mmap, exit` 等 |
| 值模型 | `type=3` 哈希表字典；低 3 位标签方案不变 |
| 运行时例程 | C 串与 buffer 互转、字符串处理、哈希/探测/扩容/rehash/墓碑、文件与目录、时间与休眠、DNS 报文编解码、socket 与 HTTP 拆包 |
| 前端 | 字典字面量 `{...}`、表达式左值解析（支持 `d[k]=v` 与 `xs[i]=v`） |
| 后端 | 内建表驱动分发、`rt:item_set` 统一分派列表/字典写入、`for k in d`、`k in d`、`print(d)`、字典索引 |
| 编码器 | 增加 `movzx8_rm`（disp8 字节读），修正 `rsp` 作基址需 SIB 字节、`and` 大立即数符号扩展等编码陷阱 |
| Windows 适配（v1.1） | `winpe.py` 写 PE64 与导入表；`winrt.py` 的 `rt:win_syscall` 垫片把同一套 Linux 风格系统调用映射到 Win32/Winsock；`_start`/`args`/`env`/`run` 有 Windows 专用实现，端口 I/O 在 Windows 上禁用；Linux 目标仍内联 syscall、产物逐字节不变 |

**关于"谁来管内存"（一句话版）**：管内存用的那排尺寸格子（`d:pools`/`d:psizes`）是编译时写死在程序里的一块空白，和用户写的 `[...]` / `{...}` 走的完全是两条路——后者调 `rt:make_list`/`rt:make_dict` 造对象，前者只是几个裸指针槽加一张常数表，连字典查找都没用。回收只发生在内建例程自己肚子里：`acc_cat` 扔掉刚被替换的旧字符串、`acc_cat_own` 连刚读进来的临时块一起扔、`acc_push` 扔掉被更大新列表替掉的旧列表、`clear_cell` 清空从不返回给用户的私有暂存单元。凡可能还被用户变量攥着的值，一律不碰——`glue_keep` 用例就是专门盯着这点的（先存住 `run()` 的结果，再抓网页，回头看旧结果仍完好）。代价：连续抓 3 次网页，堆占用仍是 384 → 640 → 896，剩下的增量全是"用户手里那本本子"，没有牌子记人数就不敢替人扔。

**关于 arena**：新增能力全部沿用 64 MiB bump allocator。胶水脚本通常短命，但 `join`/`replace`/`split`/`run`/`stdin`/`http_get` 都会分配；`run` 与 `http_get` 的读循环每 8 KB 一块地拼接，超大输出会持续吃堆。产物里多了若干静态缓冲区（IO 8 KB、目录 4 KB、resolv 4 KB、DNS 报文 2×512 B、cwd 4 KB），所以 Linux 目标典型二进制 **39–43 KB**（单段 `ET_EXEC`、无 dynamic section）；Windows 目标 PE64 典型 **78.5–82 KB**（单节 RWX、无重定位/无 ASLR，导入 `KERNEL32.dll` 与 `WS2_32.dll`）。

**关于寄存器**：`syscall` 会破坏 `rcx`/`r11`，运行时例程又大量复用 `r12`–`r15` 存循环状态；所有跨调用点用统一的 `_push`/`_pop` 保护。这一轮修掉的多数隐蔽 bug 都是「某次 `cat_tagged` 之后状态寄存器被覆盖」或「`and` 立即数符号扩展」这类机器码级问题。

---

## 六、和 Python 胶水脚本的对照

| Python 习惯 | Larkfly 写法 |
|---|---|
| `sys.argv` / `os.environ` | `args()` / `env("X")` |
| `subprocess.run(..., capture_output=True)` | `run(cmd)` → `{"out", "code"}` |
| `open(p).read()` / `open(p,"w").write(s)` | `read(p)` / `write(p, s)` |
| `os.listdir` / `os.getcwd` / `os.mkdir` / `os.rename` | `listdir` / `getcwd` / `mkdir` / `rename` |
| `time.time()` / `time.sleep(s)` | `time()` / `sleep(ms)` |
| `sys.stdin.read()` | `stdin()` |
| `socket.create_connection` | `tcp_open` + `tcp_send` / `tcp_recv` / `tcp_close` |
| `requests.get(url)` | `http_get(host, port, path)`（仅明文 HTTP） |
| `str.split` / `sep.join` / `.strip` / `.replace` / `.upper` | 同名函数式写法 |
| `dict` / `k in d` / `for k in d` / `d.pop(k)` | 同名同义（**顺序是哈希槽序**） |
| `collections.Counter` | `dict()` + 手写累加 |
| `sys.exit(n)` | `exit(n)` |
| `try/except` | 有 `try/except` + `error()`；`except:` 不带类型 |

**仍然不能替代 Python 的部分**：无异常类体系/Traceback（有 `try/except` + `error()`，只给一句短话）、无 import 与标准库、无类/闭包/生成器、无完整浮点（只有三位定点小数）、无结构化字典相等、无线程、无 TLS/HTTPS；目标平台为 Linux x86-64 与 Windows x64（产物只能在各自平台运行；Windows 目标另有端口 I/O、`dev_ioctl`、ANSI 代码页等限制，见 README）。它替代的是「几十行 shell 胶水 + 一点点数据结构 + 一点明文网络」那一档。

---

## 七、验证

```bash
# Linux：80 项，逐个编译成 ELF 与 Python 预言机比对
python3 tests/run_tests.py
python3 tests/test_asm.py      # 编码器 / ELF 单元测试：133 条固定断言（ELF 检查固定 target="linux"）；79,956 组往返需 capstone，缺失时自动跳过
```

```powershell
# Windows（PowerShell / cmd）：80 项，编译成原生 .exe 直接运行
python tests\run_tests.py
python tests\test_asm.py
```

Windows 目标 80/80 原生通过；Linux 目标 91 项编译产物（11 示例 + 58 CASES + 10 运行期诊断 + 12 编译期诊断）的 sha256 与 v1.0 基线逐字节一致；本版没有在真实 Linux x86-64 上重跑回归。

其中一组是胶水与扩展专项：字符串处理、字典、文件读写、子进程、argv/env、端到端流水线、语言层（字典字面量/列表项赋值/pop/时间）、文件系统（mkdir/listdir/rename/remove）、网络（`dns`/`http_get`/`tcp_*`，测试进程内自带假 DNS 与 HTTP 服务，自包含）。端到端示例见 `examples/pipeline.larkfly` 与 `examples/net.larkfly`。

## 本轮新增的硬件 / 网络 / 语法

**硬件**：Linux 上 `dev_open(路径, "r"/"w"/"rw"/"a")` 用 `openat` 打开设备文件，`dev_read/dev_write/dev_close/dev_seek/dev_ioctl` 对应读写与驱动暗号；`dev_mmap` 用 `mmap(MAP_SHARED)` 把一块贴进地址空间，只读 fd 自动降级 `PROT_READ`，`peek/poke/peek32/poke32` 按字节或四字读写；`port_access` 走 `ioperm`，`port_in/port_out` 发 `inb/outb`，需要 `CAP_SYS_RAWIO`。Windows 上文件/设备走 `CreateFileA` 等 Win32 API，`dev_mmap` 走 `CreateFileMappingA`+`MapViewOfFile`；端口 I/O 不支持，`dev_ioctl` 返回 `-ENOTTY`。**仍是用户态**：中断、未授权物理页、提权都不行。

**网络**：`tcp_listen/tcp_accept` 让 Larkfly 自己当服务端；`set_timeout` 用 `setsockopt(SO_RCVTIMEO/SO_SNDTIMEO)`；`udp_open/udp_send/udp_recv` 走 `sendto/recvfrom`，`udp_recv` 回 `{"data","host"}`；`http_post` 复用 `rt:http.read` 响应解析，`http_raw` 用独立私有单元返回完整响应文本（不回收用户可能持有的旧值）。

**语法**：链式比较（中间只算一次、短路）、`**` 右结合幂运算、`//= %= **=`、字符串 `* 整数`、`get(d,k,默认)`、`assert`、`try/except` + `error()`（`rt:die` 装了 handler 时用 setjmp/longjmp 风格恢复 rsp/rbp 直接跳，无 libc）、切片 `a[lo:hi]`、`heap_reset`。`Chain`/`Assert` 两个 AST 节点在 `frontend.py`，后端 `chain()` 用帧内临时槽保存中间值；`rt:arith` 增加 `OP_POW`（快速幂）与 `rt:str_repeat`。
