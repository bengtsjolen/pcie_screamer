/*
 * Minimal read-only NVMe controller firmware for the Squirrel NVMe SoC.
 *
 * The VexRiscv CPU implements the NVMe controller protocol: it drives the
 * CAP/CC/CSTS handshake, services the admin queue (Identify, Create IO SQ/CQ,
 * Set/Get Features, Get Log Page, ...), and serves IO Read commands from a
 * FAT12 disk image baked into the bitstream.  Submission/completion queues and
 * data buffers live in host memory and are reached through the PCIeHostDMA
 * engine; completions raise an MSI.
 *
 * Scope (Phase 1): single namespace, 512-byte blocks, PRP (no SGL), read-only.
 * Writes are rejected.  Everything is polled; no CPU interrupts are used.
 */

#include <stdint.h>

#include <generated/csr.h>
#include <generated/soc.h>
#include <generated/mem.h>

/* LiteX before the 2026 CSR rename keeps the leading underscore on
 * S7PCIEPHY._link_status, so the accessor is pcie_phy_phy_link_status_read.
 * Newer LiteX strips it to pcie_phy_link_status_read. */
#ifdef CSR_PCIE_PHY_PHY_LINK_STATUS_ADDR
#define pcie_phy_link_status_read pcie_phy_phy_link_status_read
#endif
#ifdef CSR_PCIE_PHY_PHY_BUS_MASTER_ENABLE_ADDR
#define pcie_phy_bus_master_enable_read pcie_phy_phy_bus_master_enable_read
#endif

/* Build-time feature toggles. Independent of each other; both off by default
 * (the image sits at the 8 KiB block-RAM edge). Uncomment one line to turn it
 * on. The ICAP reload itself (fpga_reload) stays in regardless of
 * NVME_CONSOLE -- only its print is gated -- so a reload opcode can reach it
 * with the console off. */
/* #define NVME_CONSOLE   1 */  /* UART console/debug prints (off: space-critical) */
/* #define NVME_PROFILING 1 */  /* profiling -> idbuf for nvme_fpga_stat.py (off) */

/* Build version string, answered by the FT601 VERSION opcode. Supplied by the
 * Makefile as -DBUILD_VERSION='"YYYY-MM-DD-<7hex>[*]"'; the fallback keeps a
 * Makefile-less build compiling. */
#ifndef BUILD_VERSION
#define BUILD_VERSION "unknown"
#endif

/* ------------------------------------------------------------------------- */
/* NVMe controller register block (BAR0 target SRAM).                        */
/* ------------------------------------------------------------------------- */

#define NVME_REG(off)   (*(volatile uint32_t *)((NVME_REGS_BASE) + (off)))

#define REG_CAP_LO  0x00
#define REG_CAP_HI  0x04
#define REG_VS      0x08
#define REG_INTMS   0x0C
#define REG_INTMC   0x10
#define REG_CC      0x14
#define REG_CSTS    0x1C
#define REG_AQA     0x24
#define REG_ASQ_LO  0x28
#define REG_ASQ_HI  0x2C
#define REG_ACQ_LO  0x30
#define REG_ACQ_HI  0x34

/* Doorbells (CAP.DSTRD = 0 -> 4-byte stride). */
#define REG_SQ0TDBL 0x1000
#define REG_CQ0HDBL 0x1004
#define REG_SQ1TDBL 0x1008
#define REG_CQ1HDBL 0x100C

#define CC_EN       (1u << 0)
#define CC_SHN_MASK (3u << 14)
#define CSTS_RDY    (1u << 0)
#define CSTS_SHST_COMPLETE (2u << 2)

/* Read-only controller identity registers. Keep these in sync with
 * _nvme_regs_init() in soc_nvme_squirrel.py. Firmware re-asserts them so a
 * spurious write or lost BRAM init cannot turn CAP.MQES into zero (which
 * makes Linux compute q_depth=1 and queue_depth=0, failing tagset setup
 * with -EINVAL). */
#ifdef DISK_BACKEND_FT601
#define NVME_ID_CAP_LO 0x0101003fu
#else
#define NVME_ID_CAP_LO 0x2001003fu
#endif
#define NVME_ID_CAP_HI 0x00000020u
#define NVME_ID_VS      0x00010400u

#define PAGE_SIZE   4096u
#define BLOCK_SIZE  512u

/* NVMe status codes (SCT:SCL packed as (SCT<<8)|SC; placed at CQE DW3[27:17]). */
#define SC_SUCCESS            0x0000
#define SC_INVALID_OPCODE     0x0001
#define SC_INVALID_FIELD      0x0002
#define SC_DATA_XFER_ERROR    0x0004
#define SCT_CMD_SPECIFIC      0x0100
#define SC_INTERNAL           0x0006
#define SC_LBA_OUT_OF_RANGE  (SCT_CMD_SPECIFIC | 0x80)
#define SC_RONLY_WRITE       (SCT_CMD_SPECIFIC | 0x82)

/* ------------------------------------------------------------------------- */
/* Disk image. ROM builds map it at DISK_IMAGE_BASE. The FT601 build has no
 * ROM; block count arrives in a HELLO from the server (0 until then).       */
/* ------------------------------------------------------------------------- */

#ifndef DISK_BACKEND_FT601
#define DISK32(off) (*(volatile uint32_t *)((DISK_IMAGE_BASE) + (off)))
#define TOTAL_BLOCKS ((DISK_IMAGE_SIZE) / (BLOCK_SIZE))
#endif

static uint32_t idbuf[1024];           /* 4 KiB identify/log/FT601 scratch */

/* ------------------------------------------------------------------------- */
/* Bounded waits.                                                            */
/* ------------------------------------------------------------------------- */

/* Every wait and delay in this file is given twice: as a number of loop
 * passes and as time. The build picks one.
 *
 *   spin counts (default)  No clock reads inside the loops, and the smaller
 *                          code. The counts were tuned on the "minimal"
 *                          VexRiscv. A faster core gets through them sooner,
 *                          so the SoC sets WAIT_SPIN_SCALE to stretch them.
 *   WAIT_TIMER             Time on timer0, which free-runs at the sys clock.
 *                          Does not depend on how fast the core is.
 *
 * The times are roughly what the counts took on the minimal core, where
 * 2000 passes of the delay loop measured 0.45 ms.
 */
#ifndef WAIT_SPIN_SCALE
#define WAIT_SPIN_SCALE 1u
#endif
#if defined(WAIT_TIMER) && !defined(CSR_TIMER0_BASE)
#error "WAIT_TIMER needs timer0 in the SoC"
#endif

#ifdef CSR_TIMER0_BASE
/* Sys clock cycles since clock_init. Wraps every 2^32 cycles, 43 s at
 * 100 MHz, so only differences are meaningful. */
static inline uint32_t cycles_now(void)
{
	timer0_update_value_write(1);
	return 0u - timer0_value_read();
}

static void clock_init(void)
{
	timer0_en_write(0);
	timer0_load_write(0xffffffff);
	timer0_reload_write(0xffffffff);
	timer0_en_write(1);
}
#else
static void clock_init(void) {}
#endif

struct wait {
#ifdef WAIT_TIMER
	uint32_t start;
	uint32_t cycles;
	uint32_t polls;
#else
	uint32_t left;
#endif
};

static inline void wait_begin(struct wait *w, uint32_t spins, uint32_t us)
{
#ifdef WAIT_TIMER
	(void)spins;
	w->start  = cycles_now();
	w->cycles = us * (CONFIG_CLOCK_FREQUENCY / 1000000u);
	w->polls  = 0;
#else
	(void)us;
	w->left = spins * WAIT_SPIN_SCALE;
#endif
}

/* Call once per pass of the polling loop. True once the bound is used up. */
static inline int wait_over(struct wait *w)
{
#ifdef WAIT_TIMER
	/* A look at the clock is two CSR accesses, so not on every pass. */
	if (++w->polls & 7)
		return 0;
	return cycles_now() - w->start >= w->cycles;
#else
	if (w->left == 0)
		return 1;
	w->left--;
	return 0;
#endif
}

/* Sit out a fixed delay. */
static void delay(uint32_t spins, uint32_t us)
{
#ifdef WAIT_TIMER
	uint32_t start  = cycles_now();
	uint32_t cycles = us * (CONFIG_CLOCK_FREQUENCY / 1000000u);

	(void)spins;
	while (cycles_now() - start < cycles)
		;
#else
	uint32_t i;

	(void)us;
	for (i = 0; i < spins * WAIT_SPIN_SCALE; i++)
		(void)NVME_REG(REG_CSTS);
#endif
}

/* ------------------------------------------------------------------------- */
/* UART console helpers.                                                     */
/* ------------------------------------------------------------------------- */

void isr(void) {}
void litex_startup_init(void) {}

#ifdef NVME_CONSOLE
static void uart_putc(char c)
{
	struct wait w;

	/* A stuck TX FIFO must not wedge the controller. Drop the byte. */
	wait_begin(&w, 10000, 2000);
	while (uart_txfull_read() && !wait_over(&w))
		;
	if (!uart_txfull_read())
		uart_rxtx_write((uint8_t)c);
}

static void uart_puts(const char *s)
{
	while (*s)
		uart_putc(*s++);
}
#endif

/* IPROG reloads the SPI bitstream. The CPU does not come back; the new
 * configuration starts from reset. CMD is register 4, IPROG is command 0xf.
 * `write` has to stay set until `done`, or the ICAP sequence is reset. */
#ifdef CSR_ICAP_BASE
static void fpga_reload(void)
{
#ifdef NVME_CONSOLE
	uart_puts("\r\nreload\r\n");
#endif
	icap_addr_write(4);
	icap_data_write(0xf);
	icap_write_write(1);
	while (!icap_done_read())
		;
}
#endif

#ifdef NVME_CONSOLE
static void uart_poll_reload(void)
{
#ifdef CSR_ICAP_BASE
	char c;

	if (uart_rxempty_read())
		return;
	c = (char)uart_rxtx_read();
	if (c == 'r' || c == 'R')
		fpga_reload();
#endif
}
#endif

#ifdef NVME_CONSOLE
static void put_hex(uint32_t value, int digits)
{
	int shift = (digits - 1) * 4;
	while (shift >= 0) {
		int nibble = (value >> shift) & 0xf;
		uart_putc(nibble < 10 ? '0' + nibble : 'a' + nibble - 10);
		shift -= 4;
	}
}
#endif

/* ------------------------------------------------------------------------- */
/* Host-memory DMA (PCIeHostDMA engine).                                     */
/* ------------------------------------------------------------------------- */

#define DMA_BUSY    (1u << 0)
#define DMA_DONE    (1u << 1)
#define DMA_ERROR   (1u << 2)

#ifdef DISK_BACKEND_FT601
/* Bit positions come from the generated header. The free-slot field grows
 * with the queue, and `accept` sits above it. */
#define DISK_DMA_BUSY   (1u << CSR_DISK_DMA_STATUS_BUSY_OFFSET)
#define DISK_DMA_ERROR  (1u << CSR_DISK_DMA_STATUS_ERROR_OFFSET)
/* Push and flush are ignored until the header burst ends. */
#define DISK_DMA_ACCEPT (1u << CSR_DISK_DMA_STATUS_ACCEPT_OFFSET)
#endif

/* The disk writer and the host DMA engine are separate crossbar masters. The
 * one image that fetched a PRP list while the writer still had payload
 * queued corrupted host memory, and the cause is not known. A transfer asked
 * for in that state is refused, so a mistake in the sequencing becomes a
 * failed command and not a stray write. */
static int host_dma_blocked(void)
{
#ifdef DISK_BACKEND_FT601
	return (disk_dma_status_read() & DISK_DMA_BUSY) != 0;
#else
	return 0;
#endif
}

/* Host asked us to stop: CC.EN cleared, or shutdown notification set. */
static int ctrl_stopping(void)
{
	uint32_t cc = NVME_REG(REG_CC);
	return !(cc & CC_EN) || (cc & CC_SHN_MASK);
}

/* After a failed DMA, wait for a late completion to land and then reset the
 * tag pool again so the next request cannot consume it as its own data. */
static void dma_quiesce(void)
{
	delay(20000, 4500);
	host_dma_cancel_write(1);
}

static int dma_wait(void)
{
	uint32_t s;
	struct wait w;

	wait_begin(&w, 2000000u, 500000u);
	for (;;) {
		s = host_dma_status_read();
#ifdef NVME_CONSOLE
		uart_poll_reload();
#endif
		if (s & DMA_DONE)
			return 0;
		if (s & DMA_ERROR) {
			dma_quiesce();
			return -1;
		}
		/* Hardware gives up at ~10 ms. This bound is the backstop so a
		 * status bit that never moves cannot sit out the admin timeout.
		 * Linux's shutdown wait during probe is ~1 ms (shutdown_timeout
		 * stays 0 until Identify succeeds), so we also leave as soon
		 * as CC says stop. */
		if (ctrl_stopping() || wait_over(&w)) {
			host_dma_cancel_write(1);
			wait_begin(&w, 100000u, 20000u);
			do {
				s = host_dma_status_read();
				if (s & (DMA_DONE | DMA_ERROR))
					break;
			} while (!wait_over(&w));
			if (s & DMA_ERROR)
				dma_quiesce();
			return -1;
		}
	}
}

/* One engine read. `burst` asks for a single request for the whole read
 * and not one per dword. */
static int host_read_raw(uint64_t addr, uint32_t *dst, unsigned ndw, int burst)
{
	unsigned i;

	/* Master requests issued with Bus Master Enable clear are dropped by
	 * the hard IP and never completed. Wait until the host sets it. */
	if (!pcie_phy_bus_master_enable_read() || host_dma_blocked())
		return -1;
	host_dma_addr_lo_write((uint32_t)addr);
	host_dma_addr_hi_write((uint32_t)(addr >> 32));
	host_dma_length_write(ndw);
	host_dma_we_write(0);
	host_dma_burst_write(burst ? 1 : 0);
	host_dma_start_write(1);
	if (dma_wait())
		return -1;
	for (i = 0; i < ndw; i++) {
		host_dma_buf_index_write(i);
		__asm__ volatile("nop; nop; nop; nop" ::: "memory");
		dst[i] = host_dma_buf_rdata_read();
	}
	return 0;
}

/* Burst reads are only trusted after this image has seen them return what
 * the one-dword reads return. Every admin submission entry is fetched both
 * ways and compared. Reads on the IO path use a burst after BURST_TRUST
 * checks in a row agreed, and never again after one that did not. */
#define HOST_BURST_MAX 32u
#define BURST_TRUST    4u
static uint32_t burst_passes;   /* admin entries that read the same both ways */
static uint32_t burst_faults;   /* a mismatch, or a burst the engine failed */
static uint32_t burst_reads;    /* reads done as a burst on the fast path */

static int burst_trusted(void)
{
	return burst_faults == 0 && burst_passes >= BURST_TRUST;
}

/* The engine takes a burst of whole 64-bit beats. A request must also stay
 * inside one 4 KiB page. */
static int burst_fits(uint64_t addr, unsigned ndw)
{
	uint32_t off = (uint32_t)addr & (PAGE_SIZE - 1);

	return !(addr & 7) && !(ndw & 1) && ndw >= 2 && ndw <= HOST_BURST_MAX &&
	       off + ndw * 4 <= PAGE_SIZE;
}

/* Read `ndw` DWORDs from host memory at `addr` into `dst`. */
static int host_read(uint64_t addr, uint32_t *dst, unsigned ndw)
{
	if (burst_trusted() && burst_fits(addr, ndw)) {
		if (!pcie_phy_bus_master_enable_read() || host_dma_blocked())
			return -1;
		if (!host_read_raw(addr, dst, ndw, 1)) {
			burst_reads++;
			return 0;
		}
		/* The controller being stopped also ends a read early. That
		 * is not the burst's fault. */
		if (ctrl_stopping())
			return -1;
		burst_faults++;
	}
	return host_read_raw(addr, dst, ndw, 0);
}

/* `ref` holds the 16 dwords at `addr` as the one-dword reads returned them. */
static void burst_selfcheck(uint64_t addr, const uint32_t *ref)
{
	uint32_t got[16];
	unsigned i;

	if (burst_faults || !burst_fits(addr, 16))
		return;
	if (host_read_raw(addr, got, 16, 1)) {
		if (!ctrl_stopping() && pcie_phy_bus_master_enable_read())
			burst_faults++;
		return;
	}
	for (i = 0; i < 16; i++) {
		if (got[i] != ref[i]) {
			burst_faults++;
			return;
		}
	}
	if (burst_passes < 0xffffffffu)
		burst_passes++;
}

/* Write `ndw` DWORDs from `src` to host memory at `addr`. */
static int host_write(uint64_t addr, const uint32_t *src, unsigned ndw)
{
	unsigned i;

	if (!pcie_phy_bus_master_enable_read() || host_dma_blocked())
		return -1;
	host_dma_buf_index_write(0);
	for (i = 0; i < ndw; i++)
		host_dma_buf_wdata_write(src[i]);   /* index auto-increments */
	host_dma_addr_lo_write((uint32_t)addr);
	host_dma_addr_hi_write((uint32_t)(addr >> 32));
	host_dma_length_write(ndw);
	host_dma_we_write(1);
	host_dma_start_write(1);
	return dma_wait();
}

/* Write `nbytes` of disk data (from `disk_off`) to host memory at `addr`.
 * `nbytes` and `addr` are DWORD aligned (NVMe PRP + 512-byte blocks). */
#ifdef DISK_BACKEND_FT601
/*
 * Disk words come from the host process on the FT601, not from a ROM.
 * Wire format (uint32, little endian, both directions), 4-word header:
 *   magic 0x314D564E ('NVM1'), opcode, a, b
 *   opcode 1 HELLO  a = block count, b = block size (host → FPGA)
 *   opcode 2 READ   a = LBA,         b = block count (FPGA → host)
 *   opcode 3 DATA   a = LBA,         b = block count, then b*128 words
 *                    copied from the disk file. The disk engine swaps them.
 *   opcode 4 ERROR  a = LBA,         b = code
 *   opcode 6 TUNNEL a = cookie,      b = payload words (host → FPGA)
 *   opcode 7 REPLY  a = cookie,      b = (status << 24) | dword count
 *   opcode 8 STREAM a = cookie,      b = dword count, then address low/high
 *                    (FPGA → host). Gateware takes both before this loop.
 *                    A copy that arrives here is discarded, payload included.
 *   opcode 9 REG    a = cookie,      b = payload words, then that many words.
 *                    Pairs are PCILeech command or config frames, logical
 *                    order, flags word second with 0x77 in bits 7:0. A read
 *                    pushes one reply word. The answer is opcode 7.
 *   opcode 10 RELOAD  IPROG-reloads the FPGA from SPI. The frame carries no
 *                    payload; the CPU does not come back.
 *   opcode 11 VERSION a = cookie, no payload (host → FPGA). Answered with
 *                    opcode 7 REPLY (status 0): the build version string
 *                    (BUILD_VERSION, e.g. "2026-12-15-a1497ff*") packed
 *                    big-endian, 4 ASCII bytes per dword, at most 8 dwords.
 * One request is outstanding at a time. With no HELLO yet, callers fail
 * immediately so boot (server not running) does not wait out the admin timeout.
 */
#define FT_MAGIC    0x314D564Eu
#define FT_OP_HELLO  1u
#define FT_OP_READ   2u
#define FT_OP_DATA   3u
#define FT_OP_ERROR  4u
#define FT_OP_TUNNEL 6u
#define FT_OP_REPLY  7u
#define FT_OP_STREAM 8u
#define FT_OP_REG    9u
#define FT_OP_RELOAD 10u
#define FT_OP_VERSION 11u
#define FT_RX_VALID (1u << 1)
#define FT_TX_READY (1u << 0)

static uint32_t disk_blocks;

/* Debug counters, exposed on the spare PCILeech core registers (see reg_get)
 * so a wedged unit can be inspected without the (usually off) UART console.
 * Plain uint32 wraps; reg_get reads the low 16 bits. */
static uint32_t hello_count;      /* HELLO frames the CPU consumed       */
static uint32_t shutdown_count;   /* times the CPU saw CC.SHN set        */
static uint32_t admin_cmd_count;  /* admin commands fetched/decoded      */
static uint32_t admin_cqe_count;  /* admin completions posted+visible    */
static uint32_t enable_count;     /* controller_enable() calls           */
static uint32_t disable_count;    /* controller_disable() calls          */
static uint32_t cqe_write_fail_count;   /* CQE host_write failures       */
static uint32_t cqe_visible_fail_count; /* CQE readback never matched    */
static uint32_t msi_send_count;         /* MSI asserted (admin path)     */
static uint32_t cap_repair_count;       /* CAP/VS unexpectedly changed   */
static uint32_t cap_bad_lo;             /* last unexpected CAP_LO value  */

/* CAP/VS are read-only to the NVMe host, but they live in the same BAR0 SRAM
 * as CC/CSTS/AQA/doorbells. If a stray write or partial BRAM init clears them,
 * Linux reads MQES=0 and fails with "IO queues tagset allocation failed -22"
 * even though the controller still services admin commands. Put the expected
 * identity back on every main-loop pass (normally just three reads). */
static void restore_nvme_id_regs(void)
{
	uint32_t cap_lo = NVME_REG(REG_CAP_LO);
	uint32_t cap_hi = NVME_REG(REG_CAP_HI);
	uint32_t vs     = NVME_REG(REG_VS);

	if (cap_lo == NVME_ID_CAP_LO && cap_hi == NVME_ID_CAP_HI && vs == NVME_ID_VS)
		return;
	cap_bad_lo = cap_lo;
	/* Diagnostic flags in the top bits of the last bad value:
	 * bit31: a second read before repairing was already correct (transient
	 *        read / read path rather than stored data);
	 * bit30: CAP_LO readback after the repair did not match. */
	if (NVME_REG(REG_CAP_LO) == NVME_ID_CAP_LO)
		cap_bad_lo |= 0x80000000u;
	cap_repair_count++;
	NVME_REG(REG_CAP_LO) = NVME_ID_CAP_LO;
	NVME_REG(REG_CAP_HI) = NVME_ID_CAP_HI;
	NVME_REG(REG_VS)     = NVME_ID_VS;
	if (NVME_REG(REG_CAP_LO) != NVME_ID_CAP_LO)
		cap_bad_lo |= 0x40000000u;
}

/* The next word, if one is waiting. */
static int ft_take_word(uint32_t *word)
{
	if (!(ft601_status_read() & FT_RX_VALID))
		return -1;
	*word = ft601_rx_read();
	return 0;
}

/* The next word of a message whose first word has already been seen. */
static int ft_recv_word(uint32_t *word)
{
	struct wait w;

	wait_begin(&w, 1000, 500);
	do {
		if (!ft_take_word(word))
			return 0;
	} while (!wait_over(&w));
	return -1;
}

static void ft_send_word(uint32_t word)
{
	unsigned spins = 10000u;

	while (!(ft601_status_read() & FT_TX_READY) && spins--)
		;
	ft601_tx_write(word);
}

static void ft_send_reply(uint32_t cookie, uint32_t status, uint32_t n, const uint32_t *words)
{
	ft_send_word(FT_MAGIC);
	ft_send_word(FT_OP_REPLY);
	ft_send_word(cookie);
	ft_send_word((status << 24) | (n & 0x00ffffffu));
	while (n--)
		ft_send_word(*words++);
}

/* VERSION: reply with the compile-time build string, 4 ASCII bytes per dword
 * (first char in bits 31:24). A short final group is left-shifted, low bytes
 * zero. At most 32 chars / 8 dwords. */
static void ft_version(uint32_t cookie)
{
	uint32_t words[8];
	const char *s = BUILD_VERSION;
	unsigned n = 0;
	unsigned i;

	while (s[n] && n < 32)
		n++;
	for (i = 0; i < 8; i++) {
		uint32_t w = 0;
		unsigned base = i * 4;

		if (base + 0 < n) w |= (uint32_t)(uint8_t)s[base + 0] << 24;
		if (base + 1 < n) w |= (uint32_t)(uint8_t)s[base + 1] << 16;
		if (base + 2 < n) w |= (uint32_t)(uint8_t)s[base + 2] << 8;
		if (base + 3 < n) w |= (uint32_t)(uint8_t)s[base + 3];
		words[i] = w;
	}
	ft_send_reply(cookie, 0, (n + 3) / 4, words);
}

/* PCILeech core and config registers. The layout matches the FT601 command
 * the server peeled out of a raw datagram. Writes stick in reg_rw. A read
 * produces one logical word: address in the high half, value in the low. */
static uint16_t reg_rw[15];

/* Live controller state for the debug readout below. Defined after the
 * controller/queue state it reads (further down the file). */
static uint16_t nvme_dbg_flags(void);
static uint16_t nvme_dbg_pos(int want_acq);   /* 0 -> asq.pos, 1 -> acq.pos */

static uint16_t reg_get(uint32_t hi, int cfg, uint16_t req)
{
	unsigned word = (hi >> 17) & 0xffu;
	int rw = (hi >> 31) & 1;

	if (cfg) {
		if (rw) {
			if (word == 0) return 0x6745;
			if (word == 2) return 0x0058;
			return 0;
		}
		if (word == 0) return 0x2301;
		if (word == 2) return 0x0030;
		if (word == 4) return (uint16_t)(((req & 0xffu) << 8) | (req >> 8));
		return 0;
	}
	if (rw) {
		if (word < 15) return reg_rw[word];
		return 0;
	}
	/* Core read-only registers. Words 0/4/5 are the PCILeech 4.14 identity
	 * (magic, version, device id) and must not change. The spare words 1-3
	 * and 6-25 carry live debug state so a wedged unit can be read back with
	 * a REG frame: read core word N by sending (lo=0, hi=0x1377|(N<<17));
	 * the reply dword's low 16 bits are the value below.
	 *
	 * Word map:
	 *   0  magic 0xab89 (compat)
	 *   1  flags (see nvme_dbg_flags)
	 *   2  CC low16, 3 CSTS low16
	 *   4  0x040e, 5 0x0500 (compat)
	 *   6  HELLO count, 7 shutdown count
	 *   8/9   AQA low16/high16 (asq/acq size-1, 12 bits each)
	 *   10-13 ASQ_LO lo/hi, ASQ_HI lo/hi   (64-bit admin SQ base, raw)
	 *   14-17 ACQ_LO lo/hi, ACQ_HI lo/hi   (64-bit admin CQ base, raw)
	 *   18 asq.pos, 19 acq.pos
	 *   20 SQ0TDBL (admin SQ doorbell), 21 CQ0HDBL (admin CQ doorbell)
	 *   22 admin commands processed, 23 admin completions posted+visible
	 *   24 controller enable count, 25 controller disable count
	 *   26 CQE write failures, 27 CQE readback failures, 28 MSI sends
	 *   29 CAP/VS repair count, 30/31 last bad CAP_LO low/high16 */
	if (word == 0) return 0xab89;
	if (word == 1) return nvme_dbg_flags();
	if (word == 2) return (uint16_t)(NVME_REG(REG_CC) & 0xffffu);
	if (word == 3) return (uint16_t)(NVME_REG(REG_CSTS) & 0xffffu);
	if (word == 4) return 0x040e;
	if (word == 5) return 0x0500;
	if (word == 6) return (uint16_t)(hello_count & 0xffffu);
	if (word == 7) return (uint16_t)(shutdown_count & 0xffffu);
	if (word == 8) return (uint16_t)(NVME_REG(REG_AQA) & 0xffffu);
	if (word == 9) return (uint16_t)(NVME_REG(REG_AQA) >> 16);
	if (word == 10) return (uint16_t)(NVME_REG(REG_ASQ_LO) & 0xffffu);
	if (word == 11) return (uint16_t)(NVME_REG(REG_ASQ_LO) >> 16);
	if (word == 12) return (uint16_t)(NVME_REG(REG_ASQ_HI) & 0xffffu);
	if (word == 13) return (uint16_t)(NVME_REG(REG_ASQ_HI) >> 16);
	if (word == 14) return (uint16_t)(NVME_REG(REG_ACQ_LO) & 0xffffu);
	if (word == 15) return (uint16_t)(NVME_REG(REG_ACQ_LO) >> 16);
	if (word == 16) return (uint16_t)(NVME_REG(REG_ACQ_HI) & 0xffffu);
	if (word == 17) return (uint16_t)(NVME_REG(REG_ACQ_HI) >> 16);
	if (word == 18) return nvme_dbg_pos(0);
	if (word == 19) return nvme_dbg_pos(1);
	if (word == 20) return (uint16_t)(NVME_REG(REG_SQ0TDBL) & 0xffffu);
	if (word == 21) return (uint16_t)(NVME_REG(REG_CQ0HDBL) & 0xffffu);
	if (word == 22) return (uint16_t)(admin_cmd_count & 0xffffu);
	if (word == 23) return (uint16_t)(admin_cqe_count & 0xffffu);
	if (word == 24) return (uint16_t)(enable_count & 0xffffu);
	if (word == 25) return (uint16_t)(disable_count & 0xffffu);
	if (word == 26) return (uint16_t)(cqe_write_fail_count & 0xffffu);
	if (word == 27) return (uint16_t)(cqe_visible_fail_count & 0xffffu);
	if (word == 28) return (uint16_t)(msi_send_count & 0xffffu);
	if (word == 29) return (uint16_t)(cap_repair_count & 0xffffu);
	if (word == 30) return (uint16_t)(cap_bad_lo & 0xffffu);
	if (word == 31) return (uint16_t)(cap_bad_lo >> 16);
	return 0;
}

static void reg_put(uint32_t lo, uint32_t hi)
{
	unsigned word = (hi >> 17) & 0xffu;
	uint16_t value, mask, cur;

	if (((hi >> 8) & 3u) != 3u || !((hi >> 13) & 1u) || ((hi >> 30) & 1u) ||
	    !((hi >> 31) & 1u) || word >= 15)
		return;
	value = (uint16_t)(((lo >> 24) & 0xffu) | (((lo >> 16) & 0xffu) << 8));
	mask = (uint16_t)(((lo & 0xffu) << 8) | ((lo >> 8) & 0xffu));
	cur = reg_rw[word];
	reg_rw[word] = (cur & (uint16_t)~mask) | (value & mask);
}

static uint32_t reg_word(uint32_t lo, uint32_t hi, uint16_t req)
{
	unsigned type = (hi >> 8) & 3u;
	int cfg = type == 1u;
	uint16_t value, addr;

	(void)lo;
	if ((hi >> 30) & 1u)
		value = 0;
	else
		value = reg_get(hi, cfg, req);
	addr = hi >> 16;
	if (cfg)
		value = (uint16_t)((value >> 8) | (value << 8));
	return ((uint32_t)addr << 16) | value;
}

#define REG_MAX_PAIRS 32u

static void ft_reg(uint32_t cookie, uint32_t nwords)
{
	uint32_t resp[REG_MAX_PAIRS];
	uint32_t nresp = 0;
	uint32_t i, sink, lo, hi;
	uint16_t req = (uint16_t)ft601_req_id_read();
	int bad = 0;

	if (nwords > REG_MAX_PAIRS * 2u || (nwords & 1u)) {
		for (i = 0; i < nwords; i++) {
			if (ft_recv_word(&sink))
				break;
		}
		ft_send_reply(cookie, 1, 0, resp);
		return;
	}
	for (i = 0; i < nwords; i += 2) {
		if (ft_recv_word(&lo) || ft_recv_word(&hi)) {
			bad = 1;
			break;
		}
		if ((hi & 0xffu) != 0x77u)
			continue;
		if (((hi >> 8) & 3u) == 3u)
			reg_put(lo, hi);
		if ((hi >> 12) & 1u) {
			if (nresp < REG_MAX_PAIRS)
				resp[nresp++] = reg_word(lo, hi, req);
		}
	}
	ft_send_reply(cookie, bad ? 1u : 0u, bad ? 0u : nresp, resp);
}

static void ft_drain(void)
{
	unsigned n = 0;
	while ((ft601_status_read() & FT_RX_VALID) && n < 2048) {
		(void)ft601_rx_read();
		n++;
	}
}

/* Non-blocking. A HELLO is one 16-byte USB packet, so once the first word
 * is visible the other three are already in the FIFO. */
static void ft_poll(void)
{
	uint32_t w, op, blocks, bsize;

	if (ft_take_word(&w))
		return;
	if (w != FT_MAGIC) {
		ft_drain();
		return;
	}
	if (ft_recv_word(&op) || ft_recv_word(&blocks) || ft_recv_word(&bsize)) {
		ft_drain();
		return;
	}
	if (op == FT_OP_HELLO && bsize == BLOCK_SIZE && blocks != 0) {
		disk_blocks = blocks;
		if (hello_count != 0xffffffffu)
			hello_count++;
#ifdef NVME_CONSOLE
		uart_puts("ft601: blk=0x");
		put_hex(blocks, 8);
		uart_puts("\r\n");
#endif
	} else if (op == FT_OP_TUNNEL || op == FT_OP_REPLY) {
		/* b is the payload length (REPLY stores status above it). The
		 * gateware normally consumes these. Drop a leaked copy so the
		 * following HELLO stays aligned. */
		uint32_t n = bsize & 0x00ffffffu;
		uint32_t sink;
		while (n--) {
			if (ft_recv_word(&sink))
				break;
		}
	} else if (op == FT_OP_STREAM) {
		/* b is how many data dwords the gateware will send, not words
		 * still sitting in this header. The address is the next two. */
		uint32_t sink;
		ft_recv_word(&sink);
		ft_recv_word(&sink);
	} else if (op == FT_OP_REG) {
		ft_reg(blocks, bsize);
	} else if (op == FT_OP_VERSION) {
		ft_version(blocks);
	} else if (op == FT_OP_RELOAD) {
		/* IPROG resets the CPU; there is no reply to send. */
		fpga_reload();
	} else {
		ft_drain();
	}
}

/* Page chunks gathered by serve_read, then handed to the disk DMA.
 * serve_read and the CQE write both use the host DMA engine, and neither may
 * run while a disk write is queued (see host_dma_blocked). Stage every
 * command that will be committed, then push. Push itself is CSRs only, so
 * the later commands' headers can go out while the first payload is still
 * on the PCIe link. */
#define FT_BATCH_MAX 8
/* A 32 KiB command that starts inside a page touches nine pages, and with
 * 2 KiB chunks its first and last page can each be two pieces. The list has
 * room for a full batch of those. It used to hold 32, so the second of two
 * such commands was failed for lack of room. The engine itself holds 64:
 * a push beyond that waits until earlier chunks have retired. */
#define FT_CMD_CHUNKS 18
#define FT_MAX_CHUNKS (FT_BATCH_MAX * FT_CMD_CHUNKS)
/* Bytes per USB read (CHUNK_FID). A whole page per read lost its last dwords
 * when the CPU moved the words, which is why 2 KiB can still be selected.
 * Through the DMA engine a whole device read at 4 KiB matches the image. */
static unsigned ft_chunk_bytes = 4096;
/* How many commands are staged before the first is pushed (BATCH_FID). Eight
 * commands of whole pages are 64 chunks, exactly what the engine holds, so
 * every header burst leaves before the first payload comes back. */
static int ft_batch = FT_BATCH_MAX;
static struct {
	uint64_t addr;
	uint32_t lba;
	uint32_t nblk;
} ft_q[FT_MAX_CHUNKS];
static int ft_qn;

/* Why the last disk transfer failed, and the engine status at that moment.
 * Kept for the fault record in the profile log page. */
enum {
	FAIL_ENGINE = 1,   /* the engine raised its error bit: a reply timed out */
	FAIL_WAIT,         /* the firmware's own bound on the wait ran out */
	FAIL_STOP,         /* the host disabled or shut down the controller */
};
static uint32_t disk_fail_cause, disk_fail_status;

static int disk_fail(uint32_t cause, uint32_t status)
{
	disk_fail_cause  = cause;
	disk_fail_status = status;
	return -1;
}

static int disk_slots(void)
{
	/* The field is wide enough to hold the queue size itself, so an
	 * empty queue does not read as a full one. */
	return (disk_dma_status_read() >> CSR_DISK_DMA_STATUS_SLOTS_OFFSET) &
	       ((1u << CSR_DISK_DMA_STATUS_SLOTS_SIZE) - 1);
}

static int disk_dma_push(uint64_t addr, uint32_t lba, uint32_t nblocks)
{
	struct wait w;

	wait_begin(&w, 2000000u, 1000000u);
	while (disk_slots() == 0) {
		uint32_t st = disk_dma_status_read();

		if (st & DISK_DMA_ERROR)
			return disk_fail(FAIL_ENGINE, st);
		if (ctrl_stopping()) {
			disk_dma_cancel_write(1);
			return disk_fail(FAIL_STOP, st);
		}
		if (wait_over(&w)) {
			disk_dma_cancel_write(1);
			return disk_fail(FAIL_WAIT, st);
		}
	}
	disk_dma_addr_lo_write((uint32_t)addr);
	disk_dma_addr_hi_write((uint32_t)(addr >> 32));
	disk_dma_lba_write(lba);
	disk_dma_nblocks_write(nblocks);
	disk_dma_push_write(1);
	return 0;
}

static int disk_dma_wait(void)
{
	struct wait w;

	wait_begin(&w, 5000000u, 2000000u);
	for (;;) {
		uint32_t st = disk_dma_status_read();

		if (st & DISK_DMA_ERROR) {
			disk_dma_cancel_write(1);
			return disk_fail(FAIL_ENGINE, st);
		}
		if (!(st & DISK_DMA_BUSY))
			return 0;
		if (ctrl_stopping()) {
			disk_dma_cancel_write(1);
			return disk_fail(FAIL_STOP, st);
		}
		if (wait_over(&w)) {
			disk_dma_cancel_write(1);
			return disk_fail(FAIL_WAIT, st);
		}
	}
}

/* After a cancel the writer still finishes a packet it had begun, and it is
 * busy until then. Host DMA is refused while it is, so the completions wait
 * here. A packet is at most 16 beats: this is microseconds unless the link
 * is down, and then nothing else works either. */
static void disk_dma_settle(void)
{
	struct wait w;

	wait_begin(&w, 20000u, 5000u);
	while ((disk_dma_status_read() & DISK_DMA_BUSY) && !wait_over(&w))
		;
}

/* Header burst finished. Polling this does not touch the host DMA engine. */
static int disk_dma_wait_accept(void)
{
	struct wait w;

	wait_begin(&w, 5000000u, 2000000u);
	for (;;) {
		uint32_t st = disk_dma_status_read();
		if (st & DISK_DMA_ERROR) {
			disk_dma_cancel_write(1);
			return disk_fail(FAIL_ENGINE, st);
		}
		if (st & DISK_DMA_ACCEPT)
			return 0;
		if (ctrl_stopping()) {
			disk_dma_cancel_write(1);
			return disk_fail(FAIL_STOP, st);
		}
		if (wait_over(&w)) {
			disk_dma_cancel_write(1);
			return disk_fail(FAIL_WAIT, st);
		}
	}
}

/* CSR writes only. Safe while an earlier payload is still in the PCIe writer. */
static int commit_chunks(int q0, int qn)
{
	int i;

	for (i = 0; i < qn; i++) {
		if (disk_dma_push(ft_q[q0 + i].addr, ft_q[q0 + i].lba,
				  ft_q[q0 + i].nblk))
			return -1;
	}
	if (qn > 0)
		disk_dma_flush_write(1);
	return 0;
}

static int host_write_disk(uint64_t addr, uint64_t disk_off, unsigned nbytes)
{
	if ((disk_off | nbytes) & (BLOCK_SIZE - 1))
		return -1;
	if (nbytes == 0 || nbytes > 4096)
		return -1;
	while (nbytes) {
		unsigned n = nbytes > ft_chunk_bytes ? ft_chunk_bytes : nbytes;
		if (ft_qn >= FT_MAX_CHUNKS)
			return -1;
		ft_q[ft_qn].addr = addr;
		ft_q[ft_qn].lba  = (uint32_t)(disk_off / BLOCK_SIZE);
		ft_q[ft_qn].nblk = n / BLOCK_SIZE;
		ft_qn++;
		addr     += n;
		disk_off += n;
		nbytes   -= n;
	}
	return 0;
}
#else
static int host_write_disk(uint64_t addr, uint64_t disk_off, unsigned nbytes)
{
	unsigned ndw = nbytes / 4;
	unsigned i;

	if (!pcie_phy_bus_master_enable_read())
		return -1;
	host_dma_buf_index_write(0);
	for (i = 0; i < ndw; i++)
		host_dma_buf_wdata_write(DISK32(disk_off + i * 4));
	host_dma_addr_lo_write((uint32_t)addr);
	host_dma_addr_hi_write((uint32_t)(addr >> 32));
	host_dma_length_write(ndw);
	host_dma_we_write(1);
	host_dma_start_write(1);
	return dma_wait();
}
#endif

static uint32_t namespace_blocks(void)
{
#ifdef DISK_BACKEND_FT601
	return disk_blocks;
#else
	return TOTAL_BLOCKS;
#endif
}

/* ------------------------------------------------------------------------- */
/* Controller / queue state.                                                 */
/* ------------------------------------------------------------------------- */

struct nvme_queue {
	uint64_t base;   /* host physical base address */
	uint16_t size;   /* number of entries          */
	uint16_t pos;    /* SQ: next entry to fetch; CQ: next entry to write */
	uint8_t  phase;  /* CQ only */
};

static struct nvme_queue asq, acq;     /* admin submission / completion */
static struct nvme_queue iosq, iocq;   /* IO submission / completion    */
static int io_sq_ready, io_cq_ready;
static int enabled;
static int shn_seen;                   /* a shutdown was seen, not yet re-enabled */

/* Live controller state for the spare PCILeech core register 1 (reg_get).
 * Bit 1 is the wedge discriminator: it stays set while a shutdown is in
 * progress or was never recovered from after a host reboot. Only built for
 * the FT601 backend (reg_get is too). */
#ifdef DISK_BACKEND_FT601
static uint16_t nvme_dbg_flags(void)
{
	uint16_t f = 0;

	if (enabled)                       f |= 1u << 0;
	if (shn_seen)                      f |= 1u << 1;
	if (io_sq_ready)                   f |= 1u << 2;
	if (io_cq_ready)                   f |= 1u << 3;
	if (disk_blocks != 0)              f |= 1u << 4;
	if (pcie_phy_link_status_read())   f |= 1u << 5;
	if (burst_trusted())               f |= 1u << 6;
	return f;
}

static uint16_t nvme_dbg_pos(int want_acq)
{
	return want_acq ? (uint16_t)acq.pos : (uint16_t)asq.pos;
}
#endif

static uint32_t sqe[16];               /* current submission entry */

/* ------------------------------------------------------------------------- */
/* Completion posting.                                                       */
/* ------------------------------------------------------------------------- */

/* Bound on the readback barrier in post_cqe (see below). */
#define CQE_RB_TRIES 4u

static int post_cqe_nowait(struct nvme_queue *cq, uint16_t head_dbl_off,
			 uint16_t sqid, uint16_t sqhd, uint16_t cid,
			 uint32_t result, uint32_t status,
			 uint32_t cqe_out[4], uint64_t *addr_out)
{
	uint32_t cqe[4];
	uint64_t addr;

	/* Avoid overrunning completions the host has not yet consumed.
	 * Leave if the host is shutting us down: this wait is otherwise
	 * unbounded and would keep CSTS.RDY stuck at 1. */
	for (;;) {
		uint16_t host_head = (uint16_t)(NVME_REG(head_dbl_off) & 0xffff);
		uint16_t next = cq->pos + 1;
		if (ctrl_stopping())
			return -1;
		if (next >= cq->size)
			next = 0;
		if (next != host_head)
			break;
	}

	cqe[0] = result;
	cqe[1] = 0;
	cqe[2] = (uint32_t)sqhd | ((uint32_t)sqid << 16);
	cqe[3] = (uint32_t)cid | ((uint32_t)cq->phase << 16) | ((status & 0x7ff) << 17);
	addr = cq->base + (uint32_t)cq->pos * 16;

	/* One retry: the first write may have spent itself resetting a leaked tag. */
	if (host_write(addr, cqe, 4) && host_write(addr, cqe, 4)) {
#ifdef DISK_BACKEND_FT601
		cqe_write_fail_count++;
#endif
		return -1;
	}

	cq->pos++;
	if (cq->pos >= cq->size) {
		cq->pos = 0;
		cq->phase ^= 1;
	}
	if (cqe_out) {
		cqe_out[0] = cqe[0];
		cqe_out[1] = cqe[1];
		cqe_out[2] = cqe[2];
		cqe_out[3] = cqe[3];
	}
	if (addr_out)
		*addr_out = addr;
	return 0;
}

/* cfg_interrupt is not ordered with the posted MWr of the CQE. The driver
 * polls the CQ on MSI; if the phase bit is not visible yet it drops the
 * interrupt and waits for the block-layer timeout. post_cqe() closes that
 * race with a readback barrier before it calls this, so the MSI can fire
 * immediately. */
static void cqe_irq(void)
{
	nvme_irq_send_write(1);
}

/* Post one completion and confirm it is visible in host memory before the
 * MSI. The readback (a non-posted read of the exact CQE address) completes
 * only after the posted write has reached host memory, so once the four
 * words match, the host is guaranteed to see them on the interrupt. */
static int post_cqe(struct nvme_queue *cq, uint16_t head_dbl_off,
		    uint16_t sqid, uint16_t sqhd, uint16_t cid,
		    uint32_t result, uint32_t status)
{
	uint32_t cqe[4];
	uint64_t addr;
	unsigned tries;

	if (post_cqe_nowait(cq, head_dbl_off, sqid, sqhd, cid, result, status,
			    cqe, &addr))
		return -1;

	for (tries = 0; tries < CQE_RB_TRIES; tries++) {
		uint32_t got[4];

		if (!host_read_raw(addr, got, 4, 0) &&
		    got[0] == cqe[0] && got[1] == cqe[1] &&
		    got[2] == cqe[2] && got[3] == cqe[3]) {
			cqe_irq();
#ifdef DISK_BACKEND_FT601
			msi_send_count++;
#endif
			return 0;
		}
		if (ctrl_stopping())
			return -1;
		delay(200, 50);
	}

	/* Not visible within the bound. The write itself reported done, so the
	 * entry is almost certainly in flight; a readback miss here is usually
	 * the read failing, not the write. Assert the MSI anyway (best effort)
	 * and report the verification failure so the caller does not count it
	 * as a confirmed completion. */
#ifdef DISK_BACKEND_FT601
	cqe_visible_fail_count++;
#endif
	cqe_irq();
#ifdef DISK_BACKEND_FT601
	msi_send_count++;
#endif
	return -1;
}

#ifdef DISK_BACKEND_FT601
/* Same ordering rule as cqe_irq, without the CPU sitting in the wait. That
 * loop is about 0.45 ms on this core, and it ran once per read. The MSI now
 * fires from a counter in the gateware while the next command is fetched. */
static int post_cqe_deferred(struct nvme_queue *cq, uint16_t head_dbl_off,
			     uint16_t sqid, uint16_t sqhd, uint16_t cid,
			     uint32_t result, uint32_t status)
{
	if (post_cqe_nowait(cq, head_dbl_off, sqid, sqhd, cid, result, status,
			    NULL, NULL))
		return -1;
	nvme_irq_defer_write(1);
	return 0;
}
#endif

/* ------------------------------------------------------------------------- */
/* Identify / log data builders.                                             */
/* ------------------------------------------------------------------------- */

static void buf_clear(void)
{
	unsigned i;
	for (i = 0; i < 1024; i++)
		idbuf[i] = 0;
}

static void buf_set_ascii(unsigned byte_off, const char *s, unsigned len)
{
	volatile uint8_t *p = (volatile uint8_t *)idbuf;
	unsigned n = 0;
	unsigned i;

	while (s[n] && n < len)
		n++;
	for (i = 0; i < len; i++)
		p[byte_off + i] = (i < n) ? (uint8_t)s[i] : ' ';
}

static void buf_set_u8(unsigned off, uint8_t v)
{
	((volatile uint8_t *)idbuf)[off] = v;
}

static void build_identify_controller(void)
{
	buf_clear();
	/* VID / SSVID left 0 (generic). */
	buf_set_ascii(4,  "SQRL0001", 20);            /* SN  */
	buf_set_ascii(24, 
#ifdef DISK_BACKEND_FT601
		"FPGA NVMe USB"
#else
		"FPGA NVMe ROM"
#endif
		, 40);       /* MN  */
	buf_set_ascii(64, "0.1", 8);                  /* FR  */
	{
		const char *nqn = "nqn.2016-06.io.pcie-screamer:nvme-rom";
		unsigned n = 0;
		buf_set_ascii(768, nqn, 256);
		while (nqn[n])
			n++;
		/* Space-padding leaves no NUL; Linux then logs
		 * "missing or invalid SUBNQN". */
		buf_set_u8(768 + n, 0);
	}
	buf_set_u8(77, 3);                            /* MDTS = 2^3 * 4KiB = 32 KiB */
	/* SQES / CQES: max=min = 64 B SQ, 16 B CQ. */
	buf_set_u8(512, 0x66);
	buf_set_u8(513, 0x44);
	((volatile uint32_t *)idbuf)[516 / 4] = 1;    /* NN = 1 namespace */
	/* ONCS/VWC/etc. remain 0; SGLS = 0 (PRP only). */
}

static void build_identify_namespace(void)
{
	volatile uint32_t *d = idbuf;
	uint64_t nblocks = namespace_blocks();
	buf_clear();
	d[0] = (uint32_t)nblocks;              /* NSZE lo */
	d[1] = (uint32_t)(nblocks >> 32);      /* NSZE hi */
	d[2] = (uint32_t)nblocks;              /* NCAP lo */
	d[3] = (uint32_t)(nblocks >> 32);      /* NCAP hi */
	d[4] = (uint32_t)nblocks;              /* NUSE lo */
	d[5] = (uint32_t)(nblocks >> 32);      /* NUSE hi */
	buf_set_u8(25, 0);                     /* NLBAF = 0 -> 1 format  */
	buf_set_u8(26, 0);                     /* FLBAS = format 0       */
	d[128 / 4] = (9u << 16);               /* LBAF0: LBADS = 9 (512) */
}

static void build_namespace_list(void)
{
	buf_clear();
	idbuf[0] = 1;                          /* active NSID 1 */
}

/* Every PRP after the first names a whole page. A zero or unaligned entry
 * would send data to an address the host never offered, and nothing on this
 * machine stops that write. Fail the command instead. */
static int prp_page_ok(uint64_t page)
{
	return page != 0 && !(page & (PAGE_SIZE - 1));
}

/* Write `ndw` DWORDs of idbuf (at most one page) to the buffer the command
 * describes. PRP1 may start inside a page, and what does not fit goes to
 * PRP2. This used to write a full page at PRP1 whatever the host asked for,
 * which runs past the end of a 512-byte log buffer. */
static uint32_t write_buf_prp(uint64_t prp1, uint64_t prp2, unsigned ndw)
{
	unsigned off   = (unsigned)(prp1 & (PAGE_SIZE - 1));
	unsigned first = (PAGE_SIZE - off) / 4;

	if (prp1 == 0 || (off & 3) || ndw > 1024)
		return SC_INVALID_FIELD;
	if (first > ndw)
		first = ndw;
	if (host_write(prp1, idbuf, first))
		return SC_DATA_XFER_ERROR;
	if (first == ndw)
		return SC_SUCCESS;
	if (!prp_page_ok(prp2))
		return SC_INVALID_FIELD;
	if (host_write(prp2, idbuf + first, ndw - first))
		return SC_DATA_XFER_ERROR;
	return SC_SUCCESS;
}

#ifdef DISK_BACKEND_FT601
/* ------------------------------------------------------------------------- */
/* Read path profile. Vendor log page PROF_LOG_ID returns it, and vendor     */
/* feature IRQ_DELAY_FID sets the completion-to-MSI delay, so both are       */
/* reachable with plain admin commands while the driver owns the device.     */
/* ------------------------------------------------------------------------- */

#define PROF_LOG_ID    0xC0
#define IRQ_DELAY_FID  0xC0   /* sys clock cycles from a completion to its MSI */
#define CHUNK_FID      0xC1   /* bytes per USB read: 2048 or 4096 */
#define BATCH_FID      0xC2   /* commands staged per round: 1..FT_BATCH_MAX */
#ifdef NVME_PROFILING
#define PROF_MAGIC     0x464f5250u   /* "PROF" */
#endif

/* Where a round of the read path spends its time, in sys clock cycles. */
enum {
	PROF_SQE,       /* fetch the submission entries */
	PROF_DECODE,    /* decode, PRP list fetch, chunk list */
	PROF_COMMIT,    /* push the first command */
	PROF_COMMIT2,   /* wait for each header burst, push the rest */
	PROF_PAYLOAD,   /* wait for the writer to drain */
	PROF_CQE,       /* write the completions */
	PROF_PHASES
};

#ifdef NVME_PROFILING
static uint32_t prof_cycles[PROF_PHASES];
static uint32_t prof_rounds, prof_cmds;
static uint32_t prof_mark, prof_round_start, prof_round_words;

static void prof_start(void)
{
	prof_mark = prof_round_start = cycles_now();
	prof_round_words = disk_dma_words_read();
}
#endif

/* Rounds that ended in a transfer error, and what the first one looked
 * like. A failed round is retried by the driver, so without this record a
 * fault that the retry covered leaves no trace. */
enum {
	FAULT_PUSH_FIRST = 1,   /* queueing the first command */
	FAULT_ACCEPT,           /* waiting for a header burst to leave */
	FAULT_PUSH_REST,        /* queueing a later command */
	FAULT_PAYLOAD,          /* waiting for the payload */
};
/* The fault record itself (rounds, the first round as the firmware saw it)
 * is read only by build_prof_log, below, so it goes with profiling. The
 * FAULT_ step codes above do not: they drive the retry/cancel path. */
#ifdef NVME_PROFILING
#define FAULT_WORDS 7
static uint32_t fault_rounds;
static uint32_t fault_first[FAULT_WORDS];

static void fault_note(int step, int cmd, int ncmd)
{
	uint32_t now = cycles_now();
	uint32_t blocks = 0;
	int i;

	if (fault_rounds < 0xffffffffu)
		fault_rounds++;
	if (fault_rounds != 1)
		return;
	for (i = 0; i < ft_qn; i++)
		blocks += ft_q[i].nblk;
	fault_first[0] = (uint32_t)step | (disk_fail_cause << 4) |
			 ((uint32_t)cmd << 8) | ((uint32_t)ncmd << 12) |
			 ((uint32_t)ft_qn << 16);
	fault_first[1] = disk_fail_status;
	fault_first[2] = now - prof_round_start;   /* cycles into the round */
	fault_first[3] = prof_rounds;              /* rounds finished before it */
	fault_first[4] = now;                      /* same clock as idbuf[2] */
	fault_first[5] = blocks;                   /* 512-byte blocks asked for */
	fault_first[6] = prof_round_words;         /* engine word count at its start */
}

static void prof_add(int phase)
{
	uint32_t now = cycles_now();

	prof_cycles[phase] += now - prof_mark;
	prof_mark = now;
}

static void prof_round(int ncmd)
{
	prof_rounds++;
	prof_cmds += (uint32_t)ncmd;
}

/* Layout is read by software/nvme_fpga_stat.py. */
static void build_prof_log(void)
{
	int i;

	buf_clear();
	idbuf[0] = PROF_MAGIC;
	idbuf[1] = CONFIG_CLOCK_FREQUENCY;
	idbuf[2] = cycles_now();               /* cycles since boot, wraps */
	idbuf[3] = nvme_irq_delay_read();
	idbuf[4] = prof_rounds;
	idbuf[5] = prof_cmds;
	for (i = 0; i < PROF_PHASES; i++)
		idbuf[6 + i] = prof_cycles[i];
	idbuf[12] = ft_chunk_bytes;
	idbuf[13] = (uint32_t)ft_batch;
	/* Burst reads: 0 not yet trusted, 1 in use, 2 switched off by a fault. */
	idbuf[14] = burst_faults ? 2u : (burst_trusted() ? 1u : 0u);
	idbuf[15] = burst_reads;
	idbuf[16] = burst_passes;
	idbuf[17] = burst_faults;
	/* How this image bounds its waits: 0 spin counts, 1 timer0. */
#ifdef WAIT_TIMER
	idbuf[18] = 1;
#endif
	idbuf[19] = WAIT_SPIN_SCALE;
	/* Transfer faults: how many rounds failed, the first one as the
	 * firmware saw it, and as the engine recorded it. */
	idbuf[20] = fault_rounds;
	for (i = 0; i < FAULT_WORDS; i++)
		idbuf[21 + i] = fault_first[i];
	idbuf[21 + FAULT_WORDS] = disk_dma_fault0_read();
	idbuf[22 + FAULT_WORDS] = disk_dma_fault1_read();
	idbuf[23 + FAULT_WORDS] = disk_dma_fault2_read();
	idbuf[24 + FAULT_WORDS] = disk_dma_fault3_read();
	idbuf[25 + FAULT_WORDS] = disk_dma_fault4_read();
	idbuf[26 + FAULT_WORDS] = disk_dma_faults_read();
}
#endif

/* Vendor features. Only called between commands, with the writer idle. */
static uint32_t vendor_set_feature(uint8_t fid, uint32_t value)
{
	switch (fid) {
	case IRQ_DELAY_FID:
		nvme_irq_delay_write(value & 0xfffff);
		return SC_SUCCESS;
	case CHUNK_FID:
		if (value != 2048 && value != 4096)
			return SC_INVALID_FIELD;
		ft_chunk_bytes = value;
		return SC_SUCCESS;
	case BATCH_FID:
		if (value < 1 || value > FT_BATCH_MAX)
			return SC_INVALID_FIELD;
		ft_batch = (int)value;
		return SC_SUCCESS;
	default:
		return SC_SUCCESS;
	}
}

static uint32_t vendor_get_feature(uint8_t fid)
{
	switch (fid) {
	case IRQ_DELAY_FID: return nvme_irq_delay_read();
	case CHUNK_FID:     return ft_chunk_bytes;
	case BATCH_FID:     return (uint32_t)ft_batch;
	default:            return 0;
	}
}
#endif

/* ------------------------------------------------------------------------- */
/* Admin command processing.                                                 */
/* ------------------------------------------------------------------------- */

static void process_admin(void)
{
	uint8_t  opcode = sqe[0] & 0xff;
	uint16_t cid    = sqe[0] >> 16;
	uint64_t prp1   = (uint64_t)sqe[6] | ((uint64_t)sqe[7] << 32);
	uint64_t prp2   = (uint64_t)sqe[8] | ((uint64_t)sqe[9] << 32);
	uint32_t cdw10  = sqe[10];
	uint32_t cdw11  = sqe[11];
	uint32_t result = 0;
	uint32_t status = SC_SUCCESS;
	int      post   = 1;

	switch (opcode) {
	case 0x06: { /* Identify */
		uint8_t cns = cdw10 & 0xff;
		int have_page = 1;
		/* No image yet (FT601 server not running): fail the namespace
		 * commands in this call. Do not wait on the USB link, or boot
		 * sits in the admin timeout. */
		if (cns != 0x01 && namespace_blocks() == 0) {
			status = SC_INTERNAL;
			have_page = 0;
		} else if (cns == 0x01) {
			build_identify_controller();
		} else if (cns == 0x00) {
			build_identify_namespace();
		} else if (cns == 0x02) {
			build_namespace_list();
		} else {
			buf_clear();
		}
		if (have_page)
			status = write_buf_prp(prp1, prp2, 1024);
		break;
	}
	case 0x05: /* Create IO Completion Queue */
		iocq.base  = prp1;
		iocq.size  = ((cdw10 >> 16) & 0xffff) + 1;
		iocq.pos   = 0;
		iocq.phase = 1;
		io_cq_ready = 1;
		break;
	case 0x01: /* Create IO Submission Queue */
		iosq.base = prp1;
		iosq.size = ((cdw10 >> 16) & 0xffff) + 1;
		iosq.pos  = 0;
		io_sq_ready = 1;
		break;
	case 0x09: /* Set Features */
		if ((cdw10 & 0xff) == 0x07)   /* Number of Queues: grant 1 SQ + 1 CQ */
			result = 0;           /* 0-based -> NSQA=NCQA=0 */
#ifdef DISK_BACKEND_FT601
		status = vendor_set_feature(cdw10 & 0xff, cdw11);
#endif
		break;
	case 0x0A: /* Get Features */
		if ((cdw10 & 0xff) == 0x07)
			result = 0;
#ifdef DISK_BACKEND_FT601
		else
			result = vendor_get_feature(cdw10 & 0xff);
#endif
		break;
	case 0x02: { /* Get Log Page -> zeros, except the vendor profile page */
		/* NUMD is a 0-based dword count split across CDW10 and CDW11.
		 * Only the first page of a longer request is filled. */
		uint32_t numd = (cdw10 >> 16) | ((cdw11 & 0xffff) << 16);
		unsigned ndw = numd >= 1024 ? 1024 : (unsigned)numd + 1;

		buf_clear();
#ifdef DISK_BACKEND_FT601
#ifdef NVME_PROFILING
		if ((cdw10 & 0xff) == PROF_LOG_ID)
			build_prof_log();
#endif
#endif
		status = write_buf_prp(prp1, prp2, ndw);
		break;
	}
	case 0x18: /* Keep Alive */
		break;
	case 0x0C: /* Async Event Request: keep outstanding, do not complete */
		post = 0;
		break;
	case 0x08: /* Abort: report "could not abort" in DW0 bit0, success */
		result = 1;
		break;
	default:
		status = SC_INVALID_OPCODE;
		break;
	}

	if (post && !ctrl_stopping()) {
#ifdef DISK_BACKEND_FT601
		if (!post_cqe(&acq, REG_CQ0HDBL, 0, asq.pos, cid, result, status))
			admin_cqe_count++;
#else
		post_cqe(&acq, REG_CQ0HDBL, 0, asq.pos, cid, result, status);
#endif
	}
}

/* ------------------------------------------------------------------------- */
/* IO command processing (read-only).                                        */
/* ------------------------------------------------------------------------- */

#define PRP_FETCH 8   /* list entries per host read */

static uint32_t serve_read(uint64_t slba, uint32_t nblocks, uint64_t prp1, uint64_t prp2)
{
	uint64_t disk_off = slba * BLOCK_SIZE;
	uint32_t remaining = nblocks * BLOCK_SIZE;
	uint32_t offset = (uint32_t)(prp1 & (PAGE_SIZE - 1));
	uint32_t chunk;

	if (slba + nblocks > namespace_blocks())
		return SC_LBA_OUT_OF_RANGE;
	if (prp1 == 0)
		return SC_INVALID_FIELD;

	/* First chunk via PRP1 (may start at a page offset). */
	chunk = PAGE_SIZE - offset;
	if (chunk > remaining)
		chunk = remaining;
	if (host_write_disk(prp1, disk_off, chunk))
		return SC_DATA_XFER_ERROR;
	remaining -= chunk;
	disk_off  += chunk;

	if (remaining == 0)
		return SC_SUCCESS;

	if (remaining <= PAGE_SIZE) {
		/* Exactly one more page: PRP2 is a direct pointer. */
		if (!prp_page_ok(prp2))
			return SC_INVALID_FIELD;
		if (host_write_disk(prp2, disk_off, remaining))
			return SC_DATA_XFER_ERROR;
		return SC_SUCCESS;
	}

	/* More than two pages: PRP2 points to a PRP list (page pointers). The
	 * entries are fetched several at a time. One host read per entry paid
	 * the whole CSR setup for each page, and a read that failed used to
	 * leave a zero behind that was then used as the page address. */
	{
		uint64_t list = prp2;
		uint32_t ent[2 * PRP_FETCH];
		unsigned have = 0;
		unsigned idx = 0;

		while (remaining) {
			uint64_t page;

			if (idx == have) {
				have = (remaining + PAGE_SIZE - 1) / PAGE_SIZE;
				if (have > PRP_FETCH)
					have = PRP_FETCH;
				if (host_read(list, ent, 2 * have))
					return SC_DATA_XFER_ERROR;
				list += 8 * have;
				idx = 0;
			}
			page = (uint64_t)ent[2 * idx] | ((uint64_t)ent[2 * idx + 1] << 32);
			idx++;
			if (!prp_page_ok(page))
				return SC_INVALID_FIELD;
			chunk = (remaining < PAGE_SIZE) ? remaining : PAGE_SIZE;
			if (host_write_disk(page, disk_off, chunk))
				return SC_DATA_XFER_ERROR;
			remaining -= chunk;
			disk_off  += chunk;
		}
	}
	return SC_SUCCESS;
}

/* Decode the SQE in sqe[]. A read appends its chunks at ft_q[ft_qn] and does
 * not push them. On the FT601 path the caller commits the chunks later, after
 * every host DMA for this batch has finished. */
static uint32_t process_io(void)
{
	uint8_t  opcode = sqe[0] & 0xff;
	uint64_t prp1   = (uint64_t)sqe[6] | ((uint64_t)sqe[7] << 32);
	uint64_t prp2   = (uint64_t)sqe[8] | ((uint64_t)sqe[9] << 32);
	uint64_t slba   = (uint64_t)sqe[10] | ((uint64_t)sqe[11] << 32);
	uint32_t nblk   = (sqe[12] & 0xffff) + 1;
	uint32_t status = SC_SUCCESS;

	switch (opcode) {
	case 0x02: /* Read */
		status = serve_read(slba, nblk, prp1, prp2);
		break;
	case 0x00: /* Flush: nothing to do on a read-only volume */
		break;
	case 0x01: /* Write: reject (read-only) */
		status = SC_RONLY_WRITE;
		break;
	default:
		status = SC_INVALID_OPCODE;
		break;
	}

	return status;
}

/* ------------------------------------------------------------------------- */
/* Queue polling.                                                            */
/* ------------------------------------------------------------------------- */

static void service_admin_sq(void)
{
	uint16_t tail = (uint16_t)(NVME_REG(REG_SQ0TDBL) & 0xffff);
	while (asq.pos != tail) {
		uint64_t addr = asq.base + (uint32_t)asq.pos * 64;

		/* Always one dword per request here: this is the reference the
		 * burst read of the same entry is compared with. */
		if (host_read_raw(addr, sqe, 16, 0))
			return;
		burst_selfcheck(addr, sqe);
		asq.pos++;
		if (asq.pos >= asq.size)
			asq.pos = 0;
		process_admin();
#ifdef DISK_BACKEND_FT601
		admin_cmd_count++;
#endif
		tail = (uint16_t)(NVME_REG(REG_SQ0TDBL) & 0xffff);
	}
}

static int io_take_sqe(void)
{
	uint16_t tail = (uint16_t)(NVME_REG(REG_SQ1TDBL) & 0xffff);

	if (iosq.pos == tail)
		return 0;
	/* An IO command is decoded from CDW0 and CDW6..12. One dword at a
	 * time, the last three are not fetched: each is its own request on
	 * the link. As a burst the whole entry is one request. */
	if (host_read(iosq.base + (uint32_t)iosq.pos * 64, sqe,
		      burst_trusted() ? 16 : 13))
		return -1;
	iosq.pos++;
	if (iosq.pos >= iosq.size)
		iosq.pos = 0;
	return 1;
}

static void service_io_sq(void)
{
#ifdef DISK_BACKEND_FT601
	/* A batch of reads, each staged completely (SQE + PRP list) before
	 * any is pushed. Staging is host DMA and runs only while the disk
	 * writer is idle. Every push after the first is CSRs, after ACCEPT, so
	 * those USB headers leave during the first payload without touching
	 * host memory. Completions are host writes and wait until every
	 * payload has retired. */
	for (;;) {
		struct {
			uint16_t cid;
			uint16_t sqhd;
			uint32_t status;
			int q0;
			int qn;
		} cmd[FT_BATCH_MAX];
		int n = 0;
		int xfer_err = 0;   /* 0, or the FAULT_ step that failed */
#ifdef NVME_PROFILING
		int xfer_cmd = 0;
#endif
		int i;

		/* Reads can keep this queue non-empty for as long as the host
		 * likes. An admin command must not wait behind all of them: the
		 * driver resets the controller when one takes 60 s. Between
		 * rounds the writer is idle, so the main loop can serve it. */
		if (asq.pos != (uint16_t)(NVME_REG(REG_SQ0TDBL) & 0xffff))
			return;

		ft_qn = 0;
#ifdef NVME_PROFILING
		prof_start();
#endif
		while (n < ft_batch) {
			int took = io_take_sqe();
			int q0;
			uint32_t status;

			if (took < 0) {
				if (n == 0)
					return;
				break;
			}
			if (took == 0)
				break;
#ifdef NVME_PROFILING
			prof_add(PROF_SQE);
#endif
			q0 = ft_qn;
			status = process_io();
#ifdef NVME_PROFILING
			prof_add(PROF_DECODE);
#endif
			if (status != SC_SUCCESS || ft_qn == q0) {
				ft_qn = q0;
				if (post_cqe_deferred(&iocq, REG_CQ1HDBL, 1, iosq.pos,
						      sqe[0] >> 16, 0, status))
					return;
				continue;
			}
			cmd[n].cid = (uint16_t)(sqe[0] >> 16);
			cmd[n].sqhd = iosq.pos;
			cmd[n].status = status;
			cmd[n].q0 = q0;
			cmd[n].qn = ft_qn - q0;
			n++;
		}
		if (n == 0)
			return;

		if (commit_chunks(cmd[0].q0, cmd[0].qn))
			xfer_err = FAULT_PUSH_FIRST;
#ifdef NVME_PROFILING
		prof_add(PROF_COMMIT);
#endif
		for (i = 1; i < n && !xfer_err; i++) {
#ifdef NVME_PROFILING
			xfer_cmd = i;
#endif
			if (disk_dma_wait_accept())
				xfer_err = FAULT_ACCEPT;
			else if (commit_chunks(cmd[i].q0, cmd[i].qn))
				xfer_err = FAULT_PUSH_REST;
		}
#ifdef NVME_PROFILING
		prof_add(PROF_COMMIT2);
#endif
		if (!xfer_err && disk_dma_wait()) {
#ifdef NVME_PROFILING
			xfer_cmd = n - 1;
#endif
			xfer_err = FAULT_PAYLOAD;
		}
#ifdef NVME_PROFILING
		prof_add(PROF_PAYLOAD);
#endif
		/* Whatever failed, the writer must be idle before the completions
		 * go out through the other engine. */
		if (xfer_err) {
#ifdef NVME_PROFILING
			fault_note(xfer_err, xfer_cmd, n);
#endif
			disk_dma_cancel_write(1);
			disk_dma_settle();
		}

		for (i = 0; i < n; i++) {
			if (xfer_err)
				cmd[i].status = SC_DATA_XFER_ERROR;
			if (post_cqe_deferred(&iocq, REG_CQ1HDBL, 1, cmd[i].sqhd,
					      cmd[i].cid, 0, cmd[i].status))
				return;
		}
#ifdef NVME_PROFILING
		prof_add(PROF_CQE);
		prof_round(n);
#endif
	}
#else
	for (;;) {
		uint32_t status;
		uint16_t cid;
		int took = io_take_sqe();

		if (took <= 0)
			return;
		cid = sqe[0] >> 16;
		status = process_io();
		if (post_cqe(&iocq, REG_CQ1HDBL, 1, iosq.pos, cid, 0, status))
			return;
	}
#endif
}

/* ------------------------------------------------------------------------- */
/* Controller enable / disable handshake.                                    */
/* ------------------------------------------------------------------------- */

static void controller_enable(void)
{
	uint32_t aqa = NVME_REG(REG_AQA);
	asq.size = (aqa & 0xfff) + 1;
	acq.size = ((aqa >> 16) & 0xfff) + 1;
	asq.base = (uint64_t)NVME_REG(REG_ASQ_LO) | ((uint64_t)NVME_REG(REG_ASQ_HI) << 32);
	acq.base = (uint64_t)NVME_REG(REG_ACQ_LO) | ((uint64_t)NVME_REG(REG_ACQ_HI) << 32);
	asq.pos  = 0;
	acq.pos  = 0;
	acq.phase = 1;
	io_sq_ready = io_cq_ready = 0;

	/* Doorbells live in SRAM and survive host reboot/controller
	 * re-enable.  Clear them before raising RDY so service_admin_sq()
	 * cannot consume stale SQEs (e.g. a previous boot's tail) before
	 * Linux programs and rings its new admin queue. */
	NVME_REG(REG_SQ0TDBL) = 0;
	NVME_REG(REG_CQ0HDBL) = 0;
	NVME_REG(REG_SQ1TDBL) = 0;
	NVME_REG(REG_CQ1HDBL) = 0;

	NVME_REG(REG_CSTS) = CSTS_RDY;
	enabled = 1;
#ifdef DISK_BACKEND_FT601
	enable_count++;
#endif
#ifdef NVME_CONSOLE
	uart_puts("nvme: on, aq=");
	put_hex(asq.size, 4);
	uart_puts(" acq=");
	put_hex(acq.size, 4);
	uart_puts("\r\n");
#endif
}

static void controller_disable(void)
{
	/* Reset the tag pool before clearing RDY. BIOS enumerates this class
	 * code and can leak a read tag; Linux waits for RDY to fall, then
	 * programs its own queues. Clearing RDY first would let that Identify
	 * race the reset. */
	host_dma_cancel_write(1);
#ifdef DISK_BACKEND_FT601
	disk_dma_cancel_write(1);
#endif
	delay(1000, 250);
	NVME_REG(REG_CSTS) = 0;
	NVME_REG(REG_SQ0TDBL) = 0;
	NVME_REG(REG_CQ0HDBL) = 0;
	NVME_REG(REG_SQ1TDBL) = 0;
	NVME_REG(REG_CQ1HDBL) = 0;
	enabled = 0;
	io_sq_ready = io_cq_ready = 0;
#ifdef DISK_BACKEND_FT601
	disable_count++;
#endif
#ifdef NVME_CONSOLE
	uart_puts("nvme: off\r\n");
#endif
}

/* ------------------------------------------------------------------------- */
/* Main.                                                                     */
/* ------------------------------------------------------------------------- */

int main(void)
{
#ifdef NVME_CONSOLE
	uint32_t hb = 0;
#endif

	/* First: the waits below may be timed, and the profile uses it. */
	clock_init();

	/* Ensure controller starts not-ready; CAP/VS come from the ROM init. */
	NVME_REG(REG_CSTS) = 0;

	/* Enable our MSI side (vector 0); the PCIe core still gates on the host
	 * having enabled MSI in config space. */
	pcie_msi_enable_write(1);

#ifdef NVME_CONSOLE
	uart_puts("\r\nNVMe\r\n");
#ifdef CSR_ICAP_BASE
	uart_puts("uart: r reloads\r\n");
#endif
	uart_puts("blk=0x");
	put_hex(namespace_blocks(), 8);
	uart_puts("\r\n");
#endif

	for (;;) {
		restore_nvme_id_regs();
		uint32_t cc  = NVME_REG(REG_CC);
		uint32_t en  = cc & CC_EN;
		uint32_t shn = cc & CC_SHN_MASK;

#ifdef DISK_BACKEND_FT601
		/* Consume the USB FIFO on every pass, shutdown included. HELLO,
		 * REG, VERSION and RELOAD are control frames the server must be
		 * able to send at any time; a clean shutdown that is never
		 * followed by a reset would otherwise leave them unread forever,
		 * starving the server ("ft601 reply timed out") and filling the
		 * RX FIFO. ft_poll() never starts a PCIe read -- TUNNEL/STREAM
		 * are taken by the gateware before they reach the CPU -- so
		 * polling here cannot violate a shutdown in progress. */
		ft_poll();
#endif

		if (shn) {
			/* Host asked us to stop: report shutdown complete, and do
			 * not service the queues or start DMA (a read started here
			 * would delay SHST past the driver's wait). */
#ifdef DISK_BACKEND_FT601
			if (!shn_seen && shutdown_count != 0xffffffffu)
				shutdown_count++;
#endif
			shn_seen = 1;
			/* EN may be dropped while SHN is still set; finish the disable
			 * before reporting SHST (matches the original ordering). */
			if (!en && enabled)
				controller_disable();
			{
				uint32_t csts = NVME_REG(REG_CSTS);
				NVME_REG(REG_CSTS) = (csts & ~0xcu) | CSTS_SHST_COMPLETE;
			}
		} else {
			/* Shutdown was cleared. A clean shutdown leaves CC.EN set
			 * with CC.SHN set; a host reboot that does not reset this
			 * FPGA (the SRAM CC/CSTS and this CPU's state persist) can
			 * then write CC with EN still set and SHN clear. EN never
			 * fell, so controller_enable() -- which re-reads AQA/ASQ/
			 * ACQ and resets the queues -- never ran again and the
			 * admin queue still pointed at the previous boot's host
			 * memory: the 60 s QID-0 timeout and "Identify Controller
			 * failed". Drop to not-ready so the normal enable path
			 * below re-reads the queues. */
			if (shn_seen) {
				shn_seen = 0;
				if (enabled)
					controller_disable();
			}

			if (en && !enabled) {
#ifdef DISK_BACKEND_FT601
				/* No HELLO yet. Leave CSTS.RDY clear and do not touch the
				 * admin queue. Linux waits (CAP.TO+1)*500 ms, then gives up
				 * without submitting Identify, so a boot with no server
				 * cannot sit in the 60 s admin timeout and cannot leak a
				 * requester tag. Polling the USB FIFO is what lets a HELLO
				 * that is already queued enable us inside that window. */
				if (namespace_blocks() != 0)
					controller_enable();
#else
				controller_enable();
#endif
			} else if (!en && enabled)
				controller_disable();

			if (enabled) {
				service_admin_sq();
				if (io_sq_ready && io_cq_ready)
					service_io_sq();
			}
		}

#ifdef NVME_CONSOLE
		uart_poll_reload();

		/* Low-rate heartbeat so the console shows liveness. */
		if ((++hb & 0x3fffff) == 0) {
			uart_puts("cc=0x");   put_hex(cc, 8);
			uart_puts(" cs=0x"); put_hex(NVME_REG(REG_CSTS), 8);
			uart_puts(" lk=0x"); put_hex(pcie_phy_link_status_read(), 8);
			uart_puts("\r\n");
		}
#endif
	}
	return 0;
}
