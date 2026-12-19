# 参与 Larkfly

欢迎提 issue、改文档、加示例或改编译器。这是个刻意保持极简的教学型项目，几条约定先说在前面。

## 本地跑起来

```bash
python3 larkflyc.py examples/hello.larkfly -o hello --run
python3 tests/run_tests.py        # 80 项回归，改任何编译器代码后必跑（需要 Linux x86-64）
python3 tests/test_asm.py         # 编码器 / ELF 单元测试：133 条固定断言任何平台都能跑；79,956 组往返组合需 capstone（pip install -r requirements-dev.txt），缺失时自动跳过
make examples                    # 确认全部示例仍能编译
```

需要 Linux x86-64 + Python 3.8+（CI 验证的是 3.11）。生成的 ELF 只在 Linux x86-64 上能跑。

`tests/test_asm.py` 的固定断言只需 Python；往返性质测试需要可选的开发依赖 `capstone`（`pip install -r requirements-dev.txt`，CI 已安装），缺失时自动跳过。

## 改代码前要知道的

- 编译器是 `larkfly/` 下四个文件 + `larkflyc.py`，没有外部依赖，也不调用 gcc/汇编器/链接器。
- `larkfly/runtime.py` 里的"函数"其实是**用 Python 发射机器码字节**；改它要懂一点 x86-64 编码（REX / ModRM / SIB / rel32 回填）。
- 值模型是 64 位 tagged word（低 3 位为标签），整数是 `n<<3`；**任何新种类都要先想清楚它占哪个标签号**，以及是否走 `--flavor` 档位条件化发射。
- 运行时例程用 `_push/_pop` 保护寄存器状态；`syscall` 会破坏 `rcx/r11`。
- 静态推断走"证明不了就动态兜底"的路线，别为了速度赌语义。

## 加功能的最小流程

1. `larkfly/frontend.py`：加 AST 节点 / 词法 / 语法。
2. `larkfly/codegen.py`：加到 `program_features()` 的遍历、各分析器（`collect_names`、`collect_calls_expr`、`collect_assign_info`、`count_uses` 等）、语句与表达式发射、内建表。新增内建函数必须同时登记到 `Compiler.GLUE_BUILTINS`（表驱动分发）或 `Compiler.SPECIAL_BUILTINS`（`call()` 里单独处理）；`BUILTIN_NAMES` 由两者派生，漏登记会让 `def` 重定义检查漏掉它，也可能让静态类型推断误优化。
3. `larkfly/runtime.py`：加机器码例程（若需新系统调用，注意错误返回的 `-errno` 约定）。
4. **新算术要接溢出检测**：整数结果超出 61 位（`-2^60 … 2^60-1`）、定点载荷 `m = value*1000` 超出 61 位，都要走 `rt:err_ovf`，让 `Larkfly runtime error: integer overflow` 可作为可被 `try/except` 捕获的运行时诊断；同时补正常值与溢出边界的用例。
5. `tests/run_tests.py`：加一个 `case(name, 源码, Python 预言机)`，与 Python 输出逐字节对齐；改编码器或 ELF 写入器时，同时补 `tests/test_asm.py` 的字节向量 / ELF 断言并运行它（当前 133 条固定断言 + 79,956 组往返组合）；改编码器/ELF 时先 `pip install -r requirements-dev.txt`，再完整跑 `tests/test_asm.py`。
6. 更新 `README.md`、`docs/`，并在 `CHANGELOG.md` 记录语义变化；改语义要同时更新文档与 `CHANGELOG.md`，必要时加 `examples/` 示例。
7. `make ci` 全绿再提交。

## 提交建议

- PR 里说清"改了哪一层、代价挪到哪、哪些边界没动"。
- 性能数字请附机器与测法；本项目拒绝把营销式倍数当结论。
- 保持产物零依赖、无 libc、无动态链接；这条是立身之本，不因加功能让步。
