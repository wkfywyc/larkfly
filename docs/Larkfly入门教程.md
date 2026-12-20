# Larkfly 入门教程

> 给只学过一点 Python（列表、字典，还没学类）的人看。
> 全程大白话，每个例子都配了输出，照着敲就能对上。

---

## 第 0 课：这东西到底是什么

**一句话**：Larkfly 是一门长得像 Python 的小语言。你写 `.larkfly` 文件，用一个叫 `larkflyc.py` 的"翻译器"把它变成一个能直接双击运行的程序。

打个比方：

- Python 写好代码后，要请一位"翻译员"（Python 解释器）一句一句念给电脑听，所以运行你程序的机器上必须装 Python。
- Larkfly 写好代码后，"翻译器"一次性把整篇翻成电脑自己就懂的话，翻译完就可以把翻译器扔了——**生成的程序谁都不靠**，直接跑。

你需要什么：

- 一台 Linux x86-64 或 Windows x64 机器
- 电脑上有 Python 3（**只有翻译的时候用**，翻完的程序不需要它）

怎么跑（在项目根目录下；下面是 Linux 示例）：

```bash
python3 larkflyc.py examples/hello.larkfly -o hello --run --size
```

Windows 上（PowerShell 或 cmd；Windows 宿主上 `--target` 默认就是 `windows`，可省略）：

```powershell
python larkflyc.py examples\hello.larkfly --target windows -o hello.exe --run --size
```

`-o hello` 是给生成的文件起名字（Windows 目标会给没有扩展名的输出自动补 `.exe`）；`--run` 是翻完立刻跑给你看；`--size` 是告诉你这个文件多大。不加 `--run` 也行，Linux 上之后直接 `./hello` 就能跑，Windows 上运行 `hello.exe` 即可。`--target` 可选 `linux` 或 `windows`（默认 `auto` = 宿主平台）；纯 Python 编译器可以在任一平台交叉产出另一种格式，但 **Windows 产物只能在 Windows 上运行，Linux 产物只能在 Linux x86-64 上运行**。

**第一课要记住的只有一句**：`.larkfly` 是给你看的，`hello` 那种没扩展名的文件是给电脑看的。

---

## 第 1 课：第一行代码

新建 `a.larkfly`：

```python
print("Hello, Larkfly!")
print(1 + 2 * 3, (1 + 2) * 3)
```

```
Hello, Larkfly!
7 9
```

三条规矩：

1. **缩进就是分组**：冒号 `:` 后面往下缩进几格，就表示"这几行是一伙的"。不用大括号，不用分号。
2. `#` 后面是注释，写给自已看，电脑不理。
3. `print` 可以一次打好几个东西，中间自动加空格，最后自动换行。

字符串用引号包起来，单引号双引号都行。

---

## 第 2 课：数字、判断、真假

```python
print(7 // 2, 7 % 2, -7 // 2, -7 % 2)
print(2 < 3, 3 == 3, True, False, None)
print(0 or 5, 3 and "yes", not [], not [1])
```

```
3 1 -4 1
True True True False None
```

- `//` 是"除完向下取整"，`%` 是"除完剩多少"。**和 Python 一样**，连负数都一样：`-7 // 2` 得 `-4`（往小了靠），`-7 % 2` 得 `1`。
- `/` 和 `//` 在 Larkfly 里是一回事，都是向下取整；小数是单独的三位定点（最多三位），第 17 课再讲。这点跟 Python 不一样，Python 的 `/` 会给 `3.5` 这种。
- `True` / `False` 是"对/错"，`None` 是"啥也没有"。
- 判断真假也跟 Python 一个脾气：`0`、空文字 `""`、空列表 `[]`、`False`、`None` 都算"假"，别的都算"真"。

**`and` / `or` 有个小脾气**：它们不给你"对/错"，而是把**其中一个原样交回来**。

```
0 or 5      → 5       （0 是假，只能看右边）
3 and "yes" → "yes"   （3 是真，还得看右边）
```

这叫"短路"，后面讲到循环时能省不少事。

**一个提醒**：`1 < 2 < 3` 这种连比在 Larkfly 里也支持（中间只算一次），不过入门时写 `1 < 2 and 2 < 3` 更容易读；第 15 课还会再提。

---

## 第 3 课：装东西的盒子（变量）

```python
x = 10
x += 5
print(x)
```

```
15
```

变量就是贴了名字的盒子，不用提前说"这是装数字的"。`+= -= *= /=` 都能用。

没赋过值的盒子，里面是 `None`，不会崩。

**背后一点小聪明（看不懂可跳过）**：翻译器会偷看你每个盒子从头到尾装过什么。如果全是数字，它就把加减法直接翻成电脑最快的一条指令；一旦发现你往里塞过文字，就自动换成"先看看是啥再决定怎么加"的稳妥办法。所以 `文字 + 文字` 能拼起来，`文字 + 数字` 会明确报错，不会算错。

---

## 第 4 课：让程序拐弯、转圈

```python
i = 0
total = 0
while True:
    i += 1
    if i > 10:
        break
    if i % 2 == 0:
        continue
    total += i
print("odd sum:", total, "i:", i)
```

```
odd sum: 25 i: 11
```

读一遍：`while True` 是"一直转"；`break` 是"不转了，出去"；`continue` 是"这轮剩下的跳过，回去接着转"。`if / elif / else` 跟 Python 一样。

还有一个更省事的转法：

```python
for x in ["a", "b", "c"]:
    print(x)
```

```
a
b
c
```

`for 名字 in 一排东西` 就是"挨个拿出来，放进这个盒子里"。一排东西可以是列表、文字（一个字一个字给）、`range(...)`，也可以是字典（给的是**名字**，不是值）。

---

## 第 5 课：把一段活儿起个名（函数）

```python
def fib(n):
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)
print(fib(10))
print([fib(x) for x in range(8)])
```

```
55
[0, 1, 1, 2, 3, 5, 8, 13]
```

`def` 起个名，`return` 把结果交回去。函数里还能调自己（上面这个算斐波那契数就是），这叫递归。

`range(8)` 给你 `[0, 1, 2, 3, 4, 5, 6, 7]`；也能写 `range(2, 10, 3)` 表示"从 2 到 10 之前、每次加 3"→ `[2, 5, 8]`。

`[fib(x) for x in range(8)]` 读成"把每个 x 都算一遍，攒成一排"，后面还能加 `if 条件` 挑一挑。

**限制**：函数只能写在最外层（不能函数里套函数），没有默认值参数，没有 `*args` 那套。

---

## 第 6 课：一排格子（列表）

```python
a = [1, 2, 3]
print(a, a[-1], len(a))
a[1] = 99
print(a + [4, 5], a)
xs = []
i = 0
while i < 5:
    xs = push(xs, i * i)
    i += 1
print(xs)
print([x * 2 for x in xs if x > 4])
print(range(2, 10, 3), range(4))
```

```
[1, 2, 3] 3 3
[1, 99, 3, 4, 5] [1, 99, 3]
[0, 1, 4, 9, 16]
[18, 32]
[2, 5, 8] [0, 1, 2, 3]
```

你学过的列表知识基本都能直接用：`[0]` 取第一个，`[-1]` 取最后一个，`+` 拼起来，里面还能再套列表 `[[1,2],[3]]`，`x in 列表` 问"在不在"。

**两个不一样的地方**：

1. `a[1] = 99` **能改**了（这版加上的），但只能改已存在的位置，越界会报 `index out of range`。
2. 往后面加东西用 `push(xs, 值)`，而且**必须接住返回值**：`xs = push(xs, 值)`。它给你的是一排**新**格子，老的那排原地不动。这跟 Python 的 `append` 不一样，忘了写 `xs =` 就等于白干。

**为什么这么别扭**？因为 Larkfly 没有"扫地阿姨"（自动回收）。它给程序划了一大片空地，用一块就往前挪一点，从不回头捡。所以"加一个"最省事的做法是另开一排把旧的抄过去。往后第 11 课会讲它怎么补救。

---

## 第 7 课：带名字的格子（字典）

```python
d = {"a": 1, "b": 2}
d["c"] = 3
print(d, d["a"], len(d))
print("a" in d, "zz" in d)
print(keys(d), pop(d, "a"), d)
```

```
{"a": 1, "b": 2, "c": 3} 1 3
True False
[a, b, c] 1 {"b": 2, "c": 3}
```

字典就是"名字 → 东西"的对照表。`d["a"]` 取，`d["c"] = 3` 加或改，`名字 in d` 只查**名字**在不在，`keys(d)` 把名字攒成一排，`pop(d, "a")` 删掉并把原来那个值交还给你（没有就给 `None`）。`for k in d` 是一个个给名字。

`len(d)` 是"有几对"，`print(d)` 长得很像 Python 的字典。

**注意**：`keys(d)` 和 `for k in d` 给出来的**顺序不保证是你放进去的顺序**。它内部为了查得快，按名字算了个数决定放哪格（像给每本书算个架号），取的时候按架号顺序走。写程序时别依赖顺序。

另外：两个**长得一模一样但分别造的**字典，`==` 目前会说"不相等"；只有同一个字典跟自己比才是"相等"。暂时别拿字典整体做比较。

---

## 第 8 课：文字处理

```python
s = "Larkfly" "!"
print(s, s[0], s[-1], len(s))
print("ark" in s, "zz" not in s)
print(split("a,b,c", ","), join("-", ["a", "b"]))
print(strip(" hi "), upper("larkfly"), replace("a-b", "-", "+"))
print(str(42) + "!", int("-17") + 1, abs(-9), min(3, 8), max(3, 8))
```

```
Larkfly! L ! 5
True True
[a, b, c] a-b
hi LARKFLY a+b
42! -16 9 3 8
```

- 两个字符串挨着写，编译时自动接起来：`"Larkfly" "!"` 就是 `"Larkfly!"`。
- 转义：`\n` 换行、`\t` 制表符、`\\` 反斜杠、`\"` 引号、`\0` 空字符。
- `s[0]` 取出来是**一个字的新字符串**，不是数字，也不是字符类型。
- `"ark" in s` 是问"这段文字里有没有它"；对列表则是问"有没有这个元素"。
- 打印字符串**不带引号**（上面 `hi`、`a+b` 都是裸的），打印字典才带引号。

常用的文字工具：

| 写法 | 干什么 |
|---|---|
| `split(s, 分隔符)` | 切成一排 |
| `lines(s)` | 按换行切开 |
| `join(分隔符, 一排)` | 用分隔符合起来 |
| `strip(s)` | 去掉两头空白 |
| `find(s, 要找的)` | 找到在第几位，没有给 -1 |
| `startswith(s, 开头)` | 是不是这个开头 |
| `replace(s, 旧的, 新的)` | 全替换 |
| `upper(s)` / `lower(s)` | 全大写 / 全小写 |
| `len(s)` | 有几个字节 |
| `str(x)` / `int(x)` | 转成文字 / 转成整数 |

`min` / `max` **只收两个数字**，不能写 `max(一排)`。

---

## 第 9 课：开始干正事（这才是"胶水"）

所谓"胶水语言"，就是把**别人已经做好的工具**粘在一起：读个文件、跑个命令、把结果整理一下、再存回去。Python 常干这活，Larkfly 现在也能干。

```python
print(args(), env("HOME"), exists("/etc/hostname"))
print(getcwd(), listdir("/tmp"))
write("/tmp/t.txt", "hi\n")
append("/tmp/t.txt", "there\n")
print(read("/tmp/t.txt"))
r = run("echo hello")
print(r["out"], r["code"])
print(time() > 0, sleep(10))
```

真实输出（时间、目录会变）：

```
[./a, one, two] /root True
/tmp [larkfly_test_fs, ...]
2
2
hi
there

hello
0
True None
```

这组代码与输出是 Linux 写法（`/tmp`、`env("HOME")`、`/etc/hostname`、`echo hello`）。Windows 上把路径换成 `C:/...`（例如 `write("C:/tmp/t.txt", "hi\n")`），`run()` 用 cmd 命令（如 `run("dir")`、`run("echo hello")`），`env()` 的变量名换成 Windows 环境变量（如 `USERPROFILE`），`/etc/hostname` 换成实际存在的 `C:/...` 文件；Windows 上 `run()` 的 `out` 会同时包含 stdout 与 stderr，并保留 `\r\n`。

逐个说：

| 写法 | 大白话 |
|---|---|
| `args()` | 命令行带的参数，攒成一排（第 0 个是程序自己的名字） |
| `env("HOME")` | 看环境变量，没有给 `None` |
| `exists(路径)` | 文件在不在 |
| `read(路径)` | 整个文件读成一段文字；读不到给 `None` |
| `write(路径, 文字)` / `append(...)` | 覆盖写 / 往后追加，返回写了几个字节 |
| `mkdir` / `remove` / `rename` | 建文件夹 / 删文件 / 改名，返回"成没成" |
| `listdir(路径)` | 里面有哪些名字，攒成一排 |
| `getcwd()` | 现在在哪个目录 |
| `stdin()` | 把管道喂进来的内容全读成一段文字 |
| `time()` | 现在的秒数（一个很大的整数） |
| `sleep(毫秒)` | 歇一会儿，**单位是毫秒**，不是秒 |
| `exit(数字)` | 带着退出码结束 |
| `run("命令")` | Linux 交给 `/bin/sh` 跑；Windows 交给 `%ComSpec% /c`（缺省 `cmd.exe`）跑。回一个字典：`out` 是屏幕输出（Windows 上 stdout 与 stderr 合并），`code` 是退出码 |

`run` 最常用，比如判断一条命令成没成：

```python
r = run("grep -c error /tmp/log.txt")
if r["code"] == 0:
    print("errors:", strip(r["out"]))
```

这段命令是 Linux 写法。Windows 上换成 cmd 的等价写法，例如用 `find /c /v "" C:/tmp/log.txt` 数行，或用 `findstr /c:"error" C:/tmp/log.txt` 后再用 `lines`/`strip` 自己数；输出格式与 `grep -c` 不同。

**`run` 的一个坑**（Linux）：它靠"对方把话说完了没有"来判断命令结束。所以起后台服务时必须把输出挪走，并且用文件记下进程号，最后按号关掉——别用 `pkill -f`，那会连叫它的那层一起误伤。正确写法见 `examples/net.larkfly`。Windows 版 `run()` 用 `CreateProcessA` 等待子进程结束，命令语法与引号规则按 cmd 来。

---

## 第 10 课：上网（一点点）

```python
r = http_get("127.0.0.1", 8080, "/index")
print(r["code"], r["body"])
```

`http_get(地址, 端口, 路径)` 直接把网页取回来，给一个字典：`code` 是状态码（200 就是成功），`body` 是正文。

想更底层一点：

```python
fd = tcp_open("127.0.0.1", 8080)
print(tcp_send(fd, "GET / HTTP/1.0\r\n\r\n"))
print(tcp_recv(fd))
tcp_close(fd)
print(dns("example.test", "127.0.0.1", 5354))
```

`tcp_open` 给你一个"线头"（叫 fd 的整数），`tcp_send`/`tcp_recv` 收发，`tcp_close` 挂掉；`dns(名字, 服务器, 端口)` 问"这个名字对应哪个 IP"，回一段点分文字如 `1.2.3.4`。地址那一栏也能直接写 `1.2.3.4`。

**边界很实在**：只有普通明文网页（HTTP/1.0），**没有 https**；没有重试、不处理跳转和压缩；网络操作默认会**一直等到有结果**（第 15 课会讲用 `set_timeout` 设等待上限）。够写个小工具探探本地服务，不够刷网页。

完整的自带服务示例是 `examples/net.larkfly`：它先起一个本地小服务，抓一次，再用最原始的方式收发一次，最后按进程号关掉。

---

## 第 11 课：内存那点事（用两本本子讲）

你可能会问：既然没有"扫地阿姨"，程序跑久了不是撑爆吗？

把内存想成**两本本子**：

- **你那本**：你写的 `xs = [...]`、`d = {...}`，是给你装数据的，程序结束前一直得在。翻译器不敢替你扔，因为**每个值上没贴"现在还有几个人拿着我"的小牌子**——万一你后面还要用呢？
- **管内存那本**：是我为了记"哪块地方空出来了"自己画的一排小格子，旁边配张尺寸表（64 一格、128 一格……）。它跟你写的列表字典**完全是两回事**，只是听起来都像"列表字典在管东西"。

这一版做了几件补救：

1. 内建功能用完的**临时草稿纸**（比如拼到一半的旧字符串、被更大新列表替掉的旧列表）当场放回小格子，下次接着用。
2. 给"抓网页"单独发了两个**从不交到你手上**的草稿格，用完立刻清空。
3. 你可以用 `heap_used()` 看"到现在一共占了多少字节"。

效果实测（连抓三次网页）：

```
早先：512 → 1024 → 1536   （每次涨 512）
现在：384 → 640 → 896     （每次涨 256，砍掉一半）
```

砍掉的半数是草稿纸；**剩下的 256 是你自己攥着的结果**，不敢动，也不该动。

所以规矩很直白：

> **能回收的只有内建功能自己肚子里的草稿纸；你写的列表字典，因为没有小牌子记人数，永远不自动扔。**

Python 那边恰恰是给每个值都挂了牌子，还专门请了人收拾互相引用的情况，所以长跑程序内存能稳住。Larkfly 选了另一头：**牌子不挂、扫地阿姨不请，换来的是程序特别小（三四十 KB）、跑得特别快、谁都不靠**。这是取舍，不是缺陷。

实际写程序时记住：别在超长循环里疯狂拼字符串或反复 `push`；胶水脚本一般短命，够用。

---

## 第 12 课：常踩的坑，一页收好

| 坑 | 正确写法 |
|---|---|
| `push` 忘了接返回值 | `xs = push(xs, v)` |
| 以为不能写 `1 < 2 < 3` | 支持连比，中间只算一次；也可写 `1 < 2 and 2 < 3` |
| 用 `def` 重定义内建名（如 `def len(...)`） | 内建名是保留名，编译期报 `cannot redefine builtin`；普通变量仍可用内建名，但 `len(...)` 这类调用始终解析到内建；未定义变量会报 `undefined variable` |
| 以为 `/` 给小数 | Larkfly 的 `/` 就是 `//`；要小数请写小数字面量（定点三位，第 17 课） |
| 以为 `keys(d)` 按放入顺序 | 顺序看内部架号，别依赖 |
| 拿两个字典整体 `==` | 暂不支持，比内容请逐个比键 |
| `sleep(1)` 以为睡一秒 | 单位是毫秒，一秒写 `sleep(1000)` |
| `run` 起后台服务后收不干净 | 用进程号文件，别用 `pkill -f` |
| 以为能 `import` / 写类 | 都没有；失败靠 `None` 和返回码判断；运行时错误可用 `try/except` 接住（第 16 课） |
| 越界下标、拿文字加数字 | 会打印一句短错误然后退出，比如 `index out of range`、`type mismatch` |
| 断言没过 | 打印 `assertion failed` 后退出，没有 Python 那种长回溯 |
| 只读文件 `dev_mmap` 后 `poke` | 映射自动降级成只读，往里写会被系统拦下；要写请用 `"rw"` 打开 |

**目前没有的东西**（写之前先知道）：超大整数（整数是 61 位有符号，-2^60 … 2^60-1；小数是三位定点，范围 -1152921504606846.976 … 1152921504606846.975）、类、嵌套函数、闭包、生成器、切片步长（`a[::2]`）、`import` 和标准库、异常类体系（有 `try/except` 与 `error()`，但只给一句短话）、关键字参数、线程/异步、https、Windows/macOS 支持。

整数字面量越界、未定义变量、用 `def` 重定义内建名、函数名拼错、参数个数不对，都是**翻译的时候**就告诉你，还带行号；运行时出错（除零、类型不对、下标越界、整数溢出等）默认是一句短话加退出，没有 Python 那种长长的一串回溯——想接住可以用 `try/except`（第 16 课）。

---

## 第 13 课：结业小项目

把函数、循环、列表、字典、文字、判断全用上——找出 50 以内的素数：

```python
def is_prime(n):
    if n < 2:
        return False
    d = 2
    while d * d <= n:
        if n % d == 0:
            return False
        d += 1
    return True

def primes_upto(n):
    out = []
    for x in range(2, n + 1):
        if is_prime(x):
            out = push(out, x)
    return out

p = primes_upto(50)
print(p, len(p))
print("late:", [x for x in p if x > 30])
print(47 in p, 49 in p, min(p[0], p[1]), max(p[0], p[1]))
print("prime" in "Larkfly prime numbers", "zz" not in "Larkfly")
print(str(len(p)) + " primes", int("100") // 7, range(2, 12, 3))
```

```
[2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47] 15
late: [31, 37, 41, 43, 47]
True False 2 3
True True
15 primes 14 [2, 5, 8, 11]
```

等价的 Python 程序可以直接对照——这就是"语法仿 Python"最直观的样子。

---

## 第 14 课：练习题

1. 输出 1–30 的 FizzBuzz 一排：3 的倍数写 `"Fizz"`、5 的倍数 `"Buzz"`、15 的倍数 `"FizzBuzz"`，其余写数字（用 `str`）。
2. 用 `push` 攒前 20 个三角数（1, 3, 6, 10…），再挑出其中的偶数。
3. 写个 `gcd(a, b)` 递归求最大公约数，打印 `gcd(1071, 462)` 和 `[gcd(x, 12) for x in range(1, 9)]`。
4. 判断一段文字里同时有 `L`、`a`、`k` 且没有 `z`，写成一个表达式。
5. 想一想：为什么 `xs = push(xs, v)` 在长循环里比"原地往后加"更费地方？

**答案要点**：1 → `if/elif/else` 三分支 + 推导式；2 → 别忘了 `xs = push(xs, ...)`；3 → `21` 与 `[1, 2, 3, 4, 1, 6, 1, 4]`；4 → `"L" in s and "a" in s and "k" in s and "z" not in s`；5 → 每次扩容都得另开一排把旧的抄过去，老排当场作废但**没人来收**，所以占的是"一辈子用过的总量"，不是"现在活着的总量"——正是第 11 课那两本本子的分界。

---

## 第 15 课：这一版新加的东西（速览）

### 更像 Python 的写法

```python
print(2 ** 10, 2 ** 3 ** 2)     # 幂运算，右结合
print("ab" * 3, 3 * "xy")       # 字符串重复
n = 25
n //= 4
n %= 3
print(1 < 2 < 3, 3 > 2 > 1)    # 连着比，中间只算一次
d = {"a": 7}
print(get(d, "a", 9), get(d, "zz", 9))   # 取不到就给默认值
assert 0 < 2 < 3                # 不成立就报 assertion failed
```

```
1024 512
ababab xyxyxy
True True
7 9
```

链式比较最直观：`1 < x < 10` 不再需要拆成 `1 < x and x < 10`，而且 `x` 只算一次。`assert` 是写小工具时最顺手的"不对就停"。

### 硬件：从"想清楚"到"能碰了"

以前只推演过，这版真做了。记住一句：**柜台上能递条子的都能干，伸手进柜台后面的还是不行。**

```python
f = dev_open("/tmp/demo.txt", "w")
dev_write(f, "ABCDE")
dev_close(f)
f = dev_open("/tmp/demo.txt", "rw")
m = dev_mmap(f, 0, 4096)
print(peek(m, 0), peek32(m, 0))
poke(m, 0, 90)
dev_close(f)
```

```
65 1145258561
```

Windows 上把 `/tmp/demo.txt` 换成 `C:/...` 路径即可（`dev_open` 等由 Win32 API 实现）；端口 I/O 与 `dev_ioctl` 在 Windows 上不支持，见下。

- `dev_open(路径, 模式)`：模式是 `"r"` / `"w"` / `"rw"` / `"a"`，给你一个"线头"（叫 fd 的整数），失败给 `None`。
- `dev_read(线头, 几个字节)` / `dev_write(线头, 文字)` / `dev_close` / `dev_seek`：跟普通文件一模一样，因为 Linux 里**设备就是文件**。GPIO、串口、传感器很多都能这么读写。Windows 目标也能对普通文件做同样的读写与 mmap，但 `port_in` 等端口 I/O 不可用。
- `dev_ioctl(线头, 命令号, 参数)`：跟设备驱动"说暗号"的那个口子。**Windows 目标不支持**，调用返回 `-ENOTTY`（Linux 上保留）。
- `dev_mmap(线头, 偏移, 大小)`：把设备或文件的一块直接贴进程序能看的地址，返回地址数字；再用 `peek` / `peek32` 读、`poke` / `poke32` 写。只读文件会自动降级成只读映射，要写请用 `"rw"` 打开。Windows 上文件偏移需 64 KiB 对齐、映射长度超过文件时只映射到 EOF，写回在 `dev_close`/进程退出时完成。
- `port_access(起始, 个数)` / `port_in(端口)` / `port_out(端口, 值)`：老的端口指令。**仅 Linux**，且要管理员权限，普通账号第一步就返回 `False`；**Windows 目标不支持**：`port_access` 恒 `False`、`port_in` 恒 `0`、`port_out` 无操作。

### 网络：从"客户端"补到"两头都能站"

| 新写法 | 大白话 |
|---|---|
| `tcp_listen(端口)` / `tcp_accept(线头)` | 自己当服务，等别人连进来 |
| `set_timeout(线头, 毫秒)` | 收不到就别死等 |
| `udp_open(端口)` / `udp_send(线头, 地址, 端口, 内容)` / `udp_recv(线头, 上限)` | UDP 收发；`udp_recv` 回字典 `{"data": ..., "host": ...}` |
| `http_post(地址, 端口, 路径, 正文)` | 提交一段内容，回 `{"code", "body"}` |
| `http_raw(地址, 端口, 路径)` | 连响应头一起原样拿回来，自己想怎么拆都行 |

一个最小的"自己当服务"：

```python
s = tcp_listen(18091)
c = tcp_accept(s)
print(tcp_recv(c))
tcp_send(c, "PONG")
tcp_close(c)
tcp_close(s)
```

**仍然没有的**：https（加密那套没做）、跳转与重试、压缩与分块。这些要真做，就得把"极简、谁都不靠"拆掉，是另一个项目了。

生成的文件典型约 **39–43 KB**，还是单个、静态、无依赖。

## 第 16 课：出错了别直接死、截一段、自己收草稿区

### 出错了怎么办

以前 `1 // 0` 会打印一句短话然后整个程序结束。现在可以拦下来：

```python
try:
    print(1 // 0)
    print("不会走到")
except:
    print("接住了:", error())
```

```
接住了: Larkfly runtime error: division by zero

```

（`error()` 给回来的那段话自带换行，所以空了一行。）

`try` 里面包着的任何一句出错——除零、类型不对、下标越界、堆用光、整数溢出、断言没过——都会跳到 `except`。`try` 可以套 `try`，各自接各自的；**`except` 里再出错会往外层 `try` 的 `except` 传**（没有外层就终止程序）；`try` 里的 `return` 会保留返回值；`return`/`break`/`continue` 跳出 `try` 时会正确卸掉这一层的 handler，可以放心用。性能提示：程序里只要出现 `try`，整个程序都不把局部变量放进寄存器（长跳回来时寄存器里的值不可靠）——这是速度取舍，不是使用限制。

### 截一段（切片）

```python
a = [1, 2, 3, 4, 5]
print(a[1:3], a[:2], a[3:], a[-2:])
s = "Larkfly!"
print(s[1:4], s[:2], s[-1:])
```

```
[2, 3] [1, 2] [4, 5] [4, 5]
ark La !
```

跟 Python 一样：`[起:止]` 不含"止"，负数从末尾数，超出的部分自动收紧，起比止大就给空的。**给的是新的一排/新的一段文字**，老的没动。暂时不支持 `a[::2]` 那种带步长的。

### 自己收草稿区

`heap_used()` 看现在占了多少字节，`heap_reset(数字)` 把它倒回那个数：

```python
m = heap_used()
x = str(1234)
print(heap_used() > m)
heap_reset(m)
print(heap_used() == m)
```

```
True
True
```

**这条要小心**：倒回去之后，从 `m` 那一刻起分配的所有东西**一律作废**。如果你还留着 `x` 再用，就是拿一块已经被别人覆盖的地方当数据，结果乱七八糟甚至崩。它适合"一大段临时活儿干完、中间结果一个都不留"的场合；拿不准就别用。

### 顺手搭出"跟着跳转走"

有了完整响应 + 切片 + 递归函数，HTTP 跳转不用等语言自带，自己就能写。`examples/redirect.larkfly` 是完整的演示：起一个会回 302 的小服务 → 用 `http_raw` 拿完整响应 → `find` 找 `Location:` → 切片截出路径 → 再抓一次 → 顺手演示 `try/except`。

```
first is 302: True
last is 200: True
body: ARRIVED
handled: Larkfly runtime error: division by zero
```

### 关于速度，说句实话

这一版给编译器加了两样"少干活"的本事：把最常用的两三个变量攥在 CPU 手心里（不再每轮跑书架），以及条件里的整数比较直接跳、不再绕一圈造"对/错"再验。反汇编数过，那个千万次循环的每轮指令从约 24 条降到约 19 条。

**但实测墙钟时间基本没变**（同一台机器反复跑，差值淹没在波动里）。原因是现代 CPU 很会把内存读写和几条指令的开销藏起来；真正拉开的差距在别处——`gcc -O2` 直接把整个循环在编译期算成答案，运行时一条循环指令都不跑。所以上一轮那句结论更结实了：**机器码只保证没有翻译员，快不快靠的是编译器会不会"整块偷懒"，而那是一整套优化器的活，不是几条指令的事。**

## 第 17 课：被删掉的"小数"，又能请回来了

第 2 课为了先讲整数，说 `/` 不产生小数；其实更准确的说法是：**以前那个货架上，没给小数留格子，这版把它请回来了。**

### 八个格子，只用了四个

回想第 1 课：每个值是个 64 位的字，最后 3 位当"格子编号"，一共能编 8 个号。Larkfly 一直只用 4 个：整数、指针（文字/列表/字典）、对与错、啥也没有。**另外 4 个号是空的**——不是不够用，是当初没去用。

这版编译器开编前多做了一件事：**先把你这份程序从头翻一遍**。翻到 `3.5` 这样的写法，才把空着的 3 号格子借给"小数"，并在机器码里装上对应那一小段处理代码；翻不到，这个格子就**根本不造**，那段代码一个字节都不发。

用 `--tags` 能亲眼看：

```bash
python3 larkflyc.py examples/hello.larkfly -o h0 --tags
# h0: tags = int, ptr, bool, none
python3 larkflyc.py examples/fixed.larkfly -o h1 --tags
# h1: tags = int, ptr, bool, none, fixed
```

同一份源码，换一句命令就能发成不同档：

| 命令多说一句 | 这档的规矩 |
|---|---|
| 不加（默认 `auto`） | 量体裁衣：用了小数才装格子 |
| `--flavor compat` | 只认老四档，见到小数直接编译报错；产物最小 |
| `--flavor float` | 不管用没用都把小数格子装上 |

实测 `hello.larkfly`：Linux 目标不装格子 40064 字节、强装 40880 字节（**多 816 字节**）；Windows 目标不装 80384 字节、强装 80896 字节（**多 512 字节**）。多出来的是那些分支和小例程，跑起来的时间没差别。这就是"没人用的东西一分钱不花"。

### 小数怎么写

```python
price = 12.5
tax = 0.075
print("unit:", price, "tax:", tax)
print("subtotal:", price + 0.5)
print(1.5 + 2.25, -1.5, str(13.25))
print(1.5 < 2.0, 2.0 > 1, not 0.0)
```

```
unit: 12.5 tax: 0.075
subtotal: 13.0
3.75 -1.5 13.25
True True True
```

**规矩先说清**：

- 最多 **3 位小数**，内部按"乘 1000 存整数"的定点法；**范围 `-1152921504606846.976 … 1152921504606846.975`**（载荷 `m = value*1000` 是 61 位有符号数），正的越界字面量是编译期错误，`-1152921504606846.976` 是合法的最小值；加减、比较、`str()`、真假判断、打印都行。
- 整数与小数：`<`、`<=`、`>`、`>=` **按数值大小**比较（`2 < 2.0` 为 `False`、`2 >= 2.0` 为 `True`）；但 `==` / `!=` 仍按类型不同处理：`2 == 2.0` 给 `False`（Python 里是 `True`）。这不是 bug，是"两种格子"的边界，写比较时心里有数。
- 不做乘除、幂、取余、下标；`1.5 * 2` 会报类型不对。
- 负号只认字面量：`-1.5` 行，`x = 1.5` 之后再 `-x` 不行。
- 它**不进堆、不请阿姨、不借任何库**，跟整数一样直接待在寄存器里。打印时临时造一小段文字，用完就留在那张大桌子上。

### 为什么这事值得单开一课

因为它回答了那个老问题："**为什么不能又有 Python 的写法、又有 C 的机器码**"。答案不是"不能做"，是"做的时候得有人先把话说清楚"。这里说清楚的地方很省：**编译器翻一遍你的程序**，就够了——不用你写类型标注、不用跑一会儿预热、不用挂小牌子记人数。

代价也明明白白：只肯借出**一个**格子、只肯认**三位**小数、只肯做**加减比较**。想要完整浮点、想要任意精度、想要 `2 == 2.0`，那就得再付别的账。天底下没有白拿的格子，但有"只在你要的时候才摆出来"的格子。

## 一页速查

```
# 注释                      def f(a, b): ... return x
try: ... except: ...        error()  # 出错了怎么办
x = v    x += v  x -= v  x *= v  x /= v
if/elif/else:   while:   for x in 一排:   break  continue  pass
+ - * / // % **   == != < <= > >=    in  not in    and or not
1 < x < 10   x //= 2   x %= 3   x **= 2   "ab" * 3   assert 条件
"文字"  [ ]  {"键": 值}   3.5  0.075   # 小数（定点，最多三位）   a[i]  a[-1]  a[1:3]  a[:2]  a+b   True False None
[x for x in 一排 if 条件]   push(a,v)   len str int range abs min max print
split lines join strip find startswith replace upper lower
args env exit run exists read write append stdin time sleep getcwd listdir
mkdir remove rename dict keys pop get error heap_used heap_reset
--flavor auto/compat/float   --tags   # 看这个程序启用了哪些"格子"
tcp_open tcp_send tcp_recv tcp_close tcp_listen tcp_accept dns
set_timeout udp_open udp_send udp_recv http_get http_post http_raw
dev_open dev_read dev_write dev_close dev_seek dev_ioctl dev_mmap
peek poke peek32 poke32 port_access port_in port_out
```

命令速查：

```bash
# Linux
python3 larkflyc.py 源文件.larkfly -o 输出名 [--target auto|linux|windows] [--run] [--size]   # 翻译
python3 tests/run_tests.py                                # 自己验一遍（80 项，Linux 上编 ELF 原生跑）
python3 tests/test_asm.py                                 # 编码器/ELF 单元测试（固定断言任何平台；ELF 检查固定 target="linux"；往返 79,956 组需 capstone，缺失自动跳过）
python3 benchmarks/bench.py                               # 跟 Python 比个快慢
```

```powershell
# Windows（--target 默认就是 windows，可省略）
python larkflyc.py 源文件.larkfly --target windows -o 输出名.exe [--run] [--size]
python tests\run_tests.py                                 # 80 项，编译成 .exe 原生跑
python tests\test_asm.py
```

Windows 目标下 80 项回归原生通过；Linux 目标 91 项编译产物的 sha256 与 v1.0 基线逐字节一致（本版没有在真实 Linux x86-64 上重跑回归）。

想看更细的功能清单 → [功能介绍](Larkfly功能介绍.md)；想看胶水套路与内部说明 → [GLUE 指南](GLUE.md)；想看整体手册 → [README](../README.md)。
