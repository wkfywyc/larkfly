.PHONY: help test unittest examples demo bench ci clean

PYTHON ?= python3
OUT    := build/examples

help:
	@echo "make test      跑 80 项回归（Linux 上编译成 ELF、Windows 上编译成 .exe，各自原生运行）"
	@echo "make unittest  跑编码器 / ELF 单元测试（固定断言 133 条纯 Python、任何平台；ELF 检查固定 target=linux；往返 79,956 组需 capstone，缺失时 SKIP）"
	@echo "make examples  编译 examples/ 下所有 .larkfly 到 $(OUT)/"
	@echo "make demo      编译并运行 hello 与定点小数示例"
	@echo "make bench     跑性能基准（需要 gcc，仅作对照）"
	@echo "make ci        test + unittest + examples（unittest 的往返段需 capstone，缺失时 SKIP）"
	@echo "make clean     删除本地生成的二进制"
	@echo "Windows 上没有 make：直接用 python tests\\run_tests.py 与 python tests\\test_asm.py 原生跑"

test:
	$(PYTHON) tests/run_tests.py

unittest:
	$(PYTHON) tests/test_asm.py

examples:
	@mkdir -p $(OUT)
	@for f in examples/*.larkfly; do \
		n=$$(basename $$f .larkfly); \
		$(PYTHON) larkflyc.py $$f -o $(OUT)/$$n --size || exit 1; \
	done

demo:
	$(PYTHON) larkflyc.py examples/hello.larkfly -o build/hello --run --size
	$(PYTHON) larkflyc.py examples/fixed.larkfly -o build/fixed --run --size --tags

bench:
	$(PYTHON) benchmarks/bench.py

ci: test unittest examples

clean:
	rm -rf build benchmarks/bin
