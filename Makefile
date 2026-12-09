CC      ?= gcc
# PATH 上的 python3 可能是缺标准库的托管运行时，显式给默认值
PYTHON  ?= /usr/bin/python3
# CFLAGS 只放编译选项，头文件路径单独一个变量。
# 命令行覆盖 CFLAGS（严格重编译、sanitizer 构建）时，include 不会跟着丢。
CFLAGS  ?= -std=c99 -Wall -Wextra
INC     := -I. -Isrc/util -Isrc/channel -Isrc/route -Isrc/diag -Isrc/uplink -Ithirdparty
LDLIBS  += -lpthread

# MQTT 宏放在 CPPFLAGS：命令行传 CFLAGS=... 时不会覆盖掉，
# 否则会编出没有 MQTT 的版本而测试照常"通过"。
HAVE_MQTT := $(shell test -f /usr/include/MQTTClient.h && echo 1)
ifeq ($(HAVE_MQTT),1)
CPPFLAGS += -DGW_HAVE_MQTT
LDLIBS   += -lpaho-mqtt3c
endif

.PHONY: coverage all test clean sanitize lint demo

all: gateway test

# PC 侧单元测试，不依赖 CAN 接口
# 用例列表由 test/*_test.c 自动推出：新加一个用例不必再改这里，
# 逐个列举的写法必然会漏（以前漏过）
TEST_SRCS := $(wildcard test/*_test.c)
TESTS     := $(patsubst test/%.c,test/%,$(TEST_SRCS))

test: $(TESTS)
	@for t in $(TESTS); do echo "=== $$t ==="; ./$$t || exit 1; done

test/channel_reconnect_test: test/channel_reconnect_test.c src/channel/can_channel.c thirdparty/log/log.c
	$(CC) $(CFLAGS) $(INC) $^ -o $@

test/frame_queue_test: test/frame_queue_test.c src/util/frame_queue.c
	$(CC) $(CFLAGS) $(INC) $^ -o $@

test/route_table_test: test/route_table_test.c src/route/route_table.c thirdparty/log/log.c
	$(CC) $(CFLAGS) $(INC) $^ -o $@

# 网关可执行文件
UPLINK_SRC := src/uplink/uplink.c src/uplink/aggregator.c

gateway: src/app/gateway_main.c src/route/route_engine.c src/route/route_table.c src/route/rate_limiter.c src/diag/diag_router.c \
         src/channel/can_channel.c src/util/frame_queue.c src/util/config.c $(UPLINK_SRC) thirdparty/log/log.c
	$(CC) $(CPPFLAGS) $(CFLAGS) $(INC) $^ -o $@ $(LDLIBS)

test/aggregator_test: test/aggregator_test.c src/uplink/aggregator.c
	$(CC) $(CPPFLAGS) $(CFLAGS) $(INC) $^ -o $@

test/diag_router_test: test/diag_router_test.c src/diag/diag_router.c thirdparty/log/log.c
	$(CC) $(CFLAGS) $(INC) $^ -o $@

test/diag_timeout_test: test/diag_timeout_test.c src/diag/diag_router.c thirdparty/log/log.c
	$(CC) $(CFLAGS) $(INC) $^ -o $@

test/config_test: test/config_test.c src/util/config.c thirdparty/log/log.c
	$(CC) $(CFLAGS) $(INC) $^ -o $@

test/rate_limiter_test: test/rate_limiter_test.c src/route/rate_limiter.c thirdparty/log/log.c
	$(CC) $(CFLAGS) $(INC) $^ -o $@

# 掉线自愈：需要 root 与 vcan0/vcan1
.PHONY: reconnect-check
reconnect-check: gateway
	@$(PYTHON) tools/reconnect_check.py

# 诊断超时与重传：需要 root 与 vcan0/vcan1
.PHONY: diag-check
diag-check: gateway
	@$(PYTHON) tools/diag_timeout_check.py

# 端到端联调：需要 vcan0/vcan1 与运行中的 broker。
# 本地建 vcan：
#   sudo modprobe vcan && sudo ip link add dev vcan0 type vcan && sudo ip link set up vcan0
#   （vcan1 同理）
.PHONY: uplink-check
uplink-check: gateway
	@if [ -z "$(HAVE_MQTT)" ]; then \
	  echo "SKIP: Paho C not found (install libpaho-mqtt-dev)"; exit 0; fi
	@echo "--- starting gateway ---"
	@./gateway --config examples/gateway.conf --stats 3 > .gateway.log 2>&1 & \
	 GW=$$!; sleep 2; \
	 $(PYTHON) tools/mqtt_uplink_check.py $(UP_ARGS); RC=$$?; \
	 kill -INT $$GW 2>/dev/null; wait $$GW 2>/dev/null; \
	 echo "--- gateway log ---"; tail -10 .gateway.log; \
	 exit $$RC

# 跨仓库系统联调：can-node -> 本网关 -> MQTT
# 前置：vcan0/vcan1 已建、broker 在跑、../can-node 已 make node
.PHONY: system-check
demo: gateway
	$(PYTHON) tools/demo.py $(DEMO_ARGS)

# 只跑 BMS 诊断阶段：需要 ../bms-node 已编译、can-studio 可用
demo-bms: gateway
	$(PYTHON) tools/demo.py --skip-system --skip-studio --with-bms $(DEMO_ARGS)

system-check: gateway
	@if [ -z "$(HAVE_MQTT)" ]; then \
	  echo "SKIP: Paho C not found (install libpaho-mqtt-dev)"; exit 0; fi
	$(PYTHON) tools/system_check.py $(SYS_ARGS)

# AddressSanitizer + UBSan 构建并运行单测
sanitize:
	$(MAKE) clean
	$(MAKE) CFLAGS="-std=c99 -Wall -Wextra -fsanitize=address,undefined -fno-omit-frame-pointer -g" test

# ---- 静态分析 ----
#
# 只保留能指向真实缺陷的类别。const 指针、变量作用域这类建议对嵌入式代码
# 噪音太大，统一抑制；越界、未初始化、恒假条件、结构体阴影这类保留。
#
# 必须把 CPPFLAGS / DEFS 一起传进去：功能开关是宏，遗漏宏会让 cppcheck
# 同时看到 #ifdef 的两个分支，报出一批「条件恒真 / 恒假」。
CPPCHECK ?= cppcheck
LINT_FLAGS := --enable=warning,performance,portability,style --std=c99 \
              --inline-suppr --error-exitcode=1 -q \
              --suppress=missingIncludeSystem --suppress=unusedFunction \
              --suppress=constParameterPointer --suppress=constVariablePointer \
              --suppress=constParameterCallback --suppress=constVariable \
              --suppress=variableScope

lint:
	$(CPPCHECK) $(LINT_FLAGS) $(CPPFLAGS) $(DEFS) $(INC) src/ test/

clean:
	$(RM) $(TESTS) gateway

# 覆盖率：重建带 --coverage，跑完用例按源码行求并集（见 tools/coverage.py）
coverage:
	@$(MAKE) clean >/dev/null
	@/usr/bin/python3 -c "import glob, os; [os.remove(p) for p in glob.glob('test/*.gcda') + glob.glob('test/*.gcno')]"
	@$(MAKE) test CFLAGS="$(CFLAGS) --coverage" >/dev/null
	@/usr/bin/python3 tools/coverage.py
