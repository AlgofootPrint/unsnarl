# Unsnarl build
#
#   make qnx              cross-compile for QNX 8.0 x86_64 (QEMU) with qcc
#   make qnx ARCH=aarch64le   ... for 64-bit Arm targets (e.g. Raspberry Pi 4)
#   make host             build the portable analyser for Linux/macOS (replay only)
#   make test             host build + C/Python cross-check on every fixture
#   make deploy TARGET=root@<ip>   copy QNX binaries to /tmp/unsnarl on a target
#
# QNX builds need the SDP 8.0 environment: `source ~/qnx800/qnxsdp-env.sh`.

ARCH    ?= x86_64
QCC     ?= qcc
CC      ?= cc
CFLAGS  ?= -O2 -std=gnu11 -Wall -Wextra -Wno-unused-parameter
SRC      = src/analyse.c src/io.c src/capture_qnx.c src/unsnarl.c
LAB_ROLES = knot-ui knot-planner knot-fusion knot-lidar knot-logger knot-hog knot-cam

QNXOUT   = build/qnx-$(ARCH)
HOSTOUT  = build/host

ifeq ($(ARCH),x86_64)
QVARIANT = gcc_ntox86_64
else
QVARIANT = gcc_nto$(ARCH)
endif

.PHONY: all qnx lab host test deploy clean

all: host

qnx: $(QNXOUT)/unsnarl lab

$(QNXOUT)/unsnarl: $(SRC) src/*.h | $(QNXOUT)
	$(QCC) -V$(QVARIANT) $(CFLAGS) -g -D_QNX_SOURCE -o $@ $(SRC)

lab: $(QNXOUT)/knotlab
	cd $(QNXOUT) && for r in $(LAB_ROLES); do cp -f knotlab $$r; done

$(QNXOUT)/knotlab: lab/knotlab.c | $(QNXOUT)
	$(QCC) -V$(QVARIANT) $(CFLAGS) -g -D_QNX_SOURCE -o $@ lab/knotlab.c

$(QNXOUT) $(HOSTOUT):
	mkdir -p $@

host: $(HOSTOUT)/unsnarl

$(HOSTOUT)/unsnarl: $(SRC) src/*.h | $(HOSTOUT)
	$(CC) $(CFLAGS) -o $@ $(SRC) -lpthread

test: host
	python3 host/unsnarl.py selftest --bin $(HOSTOUT)/unsnarl

deploy:
	@test -n "$(TARGET)" || (echo "usage: make deploy TARGET=root@<target-ip>"; exit 2)
	ssh $(TARGET) mkdir -p /tmp/unsnarl
	scp $(QNXOUT)/unsnarl $(QNXOUT)/knotlab $(addprefix $(QNXOUT)/,$(LAB_ROLES)) lab/ranks.conf scripts/run-scenario.sh scripts/trace-scenario.sh scripts/trace-live.sh $(TARGET):/tmp/unsnarl/

clean:
	rm -rf build
