CFLAGS = -O2 -Wall -Wextra
C_SRC = src/smc.c src/pc.c src/sampler.c
C_HDR = src/smc.h src/pc.h src/sampler.h src/bridge.h

build/pastecheck: src/main.swift $(C_SRC) $(C_HDR)
	mkdir -p build
	clang $(CFLAGS) -c src/smc.c -o build/smc.o
	clang $(CFLAGS) -c src/pc.c -o build/pc.o
	clang $(CFLAGS) -c src/sampler.c -o build/sampler.o
	swiftc -O -swift-version 5 -import-objc-header src/bridge.h src/main.swift build/smc.o build/pc.o build/sampler.o \
		-framework IOKit -framework CoreFoundation -framework Metal -lIOReport -o $@

# Known-answer test of the analysis on a synthetic run (no hardware access).
test:
	python3 tests/synth_test.py

clean:
	rm -rf build

.PHONY: clean test
