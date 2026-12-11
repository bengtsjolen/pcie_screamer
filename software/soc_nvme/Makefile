include ../include/generated/variables.mak

LIBBASE_DIRECTORY ?= $(SOC_DIRECTORY)/software/libbase

include $(SOC_DIRECTORY)/software/common.mak

# common.mak compiles with -ffunction-sections -fdata-sections but never
# garbage-collects at link time. The BIOS is auto-sized into the gateware ROM
# (depth = image words), and crossing a 2048-word (8192-byte) BRAM boundary
# costs two extra RAMB36 on the XC7A35T, which has zero tiles to spare.
# gc-sections reclaims anything the linker cannot reach.
LDFLAGS += -Wl,--gc-sections

# -fno-jump-tables: the sparse NVMe-opcode switches make GCC emit a ~90-byte
# .rodata jump table; an if/else chain is smaller and semantically identical.
# -fno-asynchronous-unwind-tables: bare-metal BIOS never unwinds.
CFLAGS += -fno-jump-tables -fno-asynchronous-unwind-tables

OBJECTS = main.o crt0.o
LSCRIPT = linker.ld

all: bios.bin

%.bin: %.elf
	$(OBJCOPY) -O binary $< $@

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

main.o: $(BUILDINC_DIRECTORY)/../libc/picolibc.h

clean:
	$(RM) $(OBJECTS) bios.elf bios.bin

.PHONY: all clean

-include $(OBJECTS:.o=.d)
