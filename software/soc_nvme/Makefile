include ../include/generated/variables.mak

LIBBASE_DIRECTORY ?= $(SOC_DIRECTORY)/software/libbase

include $(SOC_DIRECTORY)/software/common.mak

# Build version baked into the firmware and served by the FT601 VERSION opcode.
# All three are overridable (?=) so a build can be reproduced or pinned. The
# dirty marker `*` is set only when tracked files differ, never for untracked
# files: this tree carries many unrelated untracked files.
GIT_ROOT     ?= $(shell git -C "$(BIOS_DIRECTORY)" rev-parse --show-toplevel 2>/dev/null)
BUILD_DATE   ?= $(shell date -u +%Y-%m-%d)
BUILD_HASH   ?= $(shell git -C "$(GIT_ROOT)" rev-parse --short=7 HEAD 2>/dev/null || echo unknown)
BUILD_DIRTY  ?= $(shell if git -C "$(GIT_ROOT)" status --porcelain --untracked-files=no 2>/dev/null | grep -q .; then echo '*'; fi)
BUILD_VERSION ?= $(BUILD_DATE)-$(BUILD_HASH)$(BUILD_DIRTY)

# common.mak compiles with -ffunction-sections -fdata-sections but never
# garbage-collects at link time. The BIOS is auto-sized into the gateware ROM
# (depth = image words), and crossing a 2048-word (8192-byte) BRAM boundary
# costs two extra RAMB36 on the XC7A35T, which has zero tiles to spare.
# gc-sections reclaims anything the linker cannot reach.
LDFLAGS += -Wl,--gc-sections

# -fno-jump-tables: the sparse NVMe-opcode switches make GCC emit a ~90-byte
# .rodata jump table; an if/else chain is smaller and semantically identical.
# -fno-asynchronous-unwind-tables: bare-metal BIOS never unwinds.
# -DBUILD_VERSION: the build string answered by the FT601 VERSION opcode.
CFLAGS += -fno-jump-tables -fno-asynchronous-unwind-tables \
	-DBUILD_VERSION='"$(BUILD_VERSION)"'

OBJECTS = main.o crt0.o
LSCRIPT = linker.ld

all: bios.bin bios.version

%.bin: %.elf
	$(OBJCOPY) -O binary $< $@

bios.version: bios.bin
	printf '%s\n' '$(BUILD_VERSION)' > $@

bios.elf: $(BIOS_DIRECTORY)/$(LSCRIPT) $(OBJECTS)
	$(CC) $(LDFLAGS) -T $(BIOS_DIRECTORY)/$(LSCRIPT) -N -o $@ $(OBJECTS)

VPATH = $(BIOS_DIRECTORY):$(CPU_DIRECTORY)

%.o: %.c
	$(compile)

%.o: %.S
	$(assemble)

$(BUILDINC_DIRECTORY)/../libc/picolibc.h: $(SOC_DIRECTORY)/software/libc/picolibc-minimal.h
	@mkdir -p $(dir $@)
	cp $< $@
	printf "#define FORMAT_DEFAULT_%s\n" "$(shell echo $(PICOLIBC_FORMAT) | tr a-z A-Z)" >> $@
	printf "#define __IO_DEFAULT '%s'\n" "$(shell printf '%s' "$(PICOLIBC_FORMAT)" | cut -c1)" >> $@

# main.o carries the build version, so it must rebuild when this Makefile
# (and therefore BUILD_VERSION) changes.
main.o: $(BUILDINC_DIRECTORY)/../libc/picolibc.h $(BIOS_DIRECTORY)/Makefile

clean:
	$(RM) $(OBJECTS) bios.elf bios.bin bios.version

.PHONY: all clean

-include $(OBJECTS:.o=.d)
