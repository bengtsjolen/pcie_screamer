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
/* UART console helpers.                                                     */
/* ------------------------------------------------------------------------- */

void isr(void) {}
void litex_startup_init(void) {}

static void uart_putc(char c)
{
	unsigned spins = 10000;

	/* A stuck TX FIFO must not wedge the controller. Drop the byte. */
	while (uart_txfull_read() && spins--)
		;
	if (!uart_txfull_read())
		uart_rxtx_write((uint8_t)c);
}

static void uart_puts(const char *s)
{
	while (*s)
		uart_putc(*s++);
}

static void put_hex(uint32_t value, int digits)
{
	int shift = (digits - 1) * 4;
	while (shift >= 0) {
		int nibble = (value >> shift) & 0xf;
		uart_putc(nibble < 10 ? '0' + nibble : 'a' + nibble - 10);
		shift -= 4;
	}
}

/* ------------------------------------------------------------------------- */
/* Host-memory DMA (PCIeHostDMA engine).                                     */
/* ------------------------------------------------------------------------- */

#define DMA_BUSY    (1u << 0)
#define DMA_DONE    (1u << 1)
#define DMA_ERROR   (1u << 2)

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
	unsigned i;

	for (i = 0; i < 20000; i++)
		(void)NVME_REG(REG_CSTS);
	host_dma_cancel_write(1);
}

static int dma_wait(void)
{
	uint32_t s;
	unsigned spins = 0;

	for (;;) {
		s = host_dma_status_read();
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
		if (ctrl_stopping() || ++spins > 2000000u) {
			host_dma_cancel_write(1);
			spins = 0;
			do {
				s = host_dma_status_read();
				if (s & (DMA_DONE | DMA_ERROR))
					break;
			} while (++spins < 100000u);
			if (s & DMA_ERROR)
				dma_quiesce();
			return -1;
		}
	}
}

/* Read `ndw` DWORDs from host memory at `addr` into `dst`. */
static int host_read(uint64_t addr, uint32_t *dst, unsigned ndw)
{
	unsigned i;

	/* Master requests issued with Bus Master Enable clear are dropped by
	 * the hard IP and never completed. Wait until the host sets it. */
	if (!pcie_phy_bus_master_enable_read())
		return -1;
	host_dma_addr_lo_write((uint32_t)addr);
	host_dma_addr_hi_write((uint32_t)(addr >> 32));
	host_dma_length_write(ndw);
	host_dma_we_write(0);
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

static uint64_t host_read_u64(uint64_t addr)
{
	uint32_t w[2] = {0, 0};
	host_read(addr, w, 2);
	return (uint64_t)w[0] | ((uint64_t)w[1] << 32);
}

/* Write `ndw` DWORDs from `src` to host memory at `addr`. */
static int host_write(uint64_t addr, const uint32_t *src, unsigned ndw)
{
	unsigned i;

	if (!pcie_phy_bus_master_enable_read())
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
 *   opcode 4 ERROR  a = LBA,         b = code
 * One request is outstanding at a time. With no HELLO yet, callers fail
 * immediately so boot (server not running) does not wait out the admin timeout.
 */
#define FT_MAGIC    0x314D564Eu
#define FT_OP_HELLO 1u
#define FT_OP_READ  2u
#define FT_OP_DATA  3u
#define FT_OP_ERROR 4u
#define FT_RX_VALID (1u << 1)
#define FT_TX_READY (1u << 0)

static uint32_t disk_blocks;

static int ft_recv_word(uint32_t *w, unsigned spins)
{
	while (spins--) {
		if (ft601_status_read() & FT_RX_VALID) {
			*w = ft601_rx_read();
			return 0;
		}
	}
	return -1;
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

	if (!(ft601_status_read() & FT_RX_VALID))
		return;
	if (ft_recv_word(&w, 1))
		return;
	if (w != FT_MAGIC) {
		ft_drain();
		return;
	}
	if (ft_recv_word(&op, 1000) || ft_recv_word(&blocks, 1000) ||
	    ft_recv_word(&bsize, 1000)) {
		ft_drain();
		return;
	}
	if (op == FT_OP_HELLO && bsize == BLOCK_SIZE && blocks != 0) {
		disk_blocks = blocks;
		uart_puts("ft601: blocks=0x");
		put_hex(blocks, 8);
		uart_puts("\r\n");
	} else {
		ft_drain();
	}
}

/* Page chunks gathered by serve_read, then handed to the disk DMA. The PRP
 * walk uses the slow host DMA, so it has to finish before any chunk is pushed:
 * the two engines must not both own a transfer. */
#define FT_MAX_CHUNKS 32
/* 4 KiB in one USB read came back with the last dwords slipped. 2 KiB reads
 * compare equal to the image, so a page is two of those. */
#define FT_CHUNK_BYTES 2048
static struct {
	uint64_t addr;
	uint32_t lba;
	uint32_t nblk;
} ft_q[FT_MAX_CHUNKS];
static int ft_qn;

#define DISK_DMA_BUSY  (1u << 0)
#define DISK_DMA_ERROR (1u << 2)

static int disk_slots(void)
{
	return (disk_dma_status_read() >> 3) & 7;
}

static int disk_dma_push(uint64_t addr, uint32_t lba, uint32_t nblocks)
{
	unsigned spins = 0;

	while (disk_slots() == 0) {
		if (disk_dma_status_read() & DISK_DMA_ERROR)
			return -1;
		if (ctrl_stopping() || ++spins > 2000000u) {
			disk_dma_cancel_write(1);
			return -1;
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
	unsigned spins = 0;

	while (disk_dma_status_read() & DISK_DMA_BUSY) {
		if (disk_dma_status_read() & DISK_DMA_ERROR) {
			disk_dma_cancel_write(1);
			return -1;
		}
		if (ctrl_stopping() || ++spins > 5000000u) {
			disk_dma_cancel_write(1);
			return -1;
		}
	}
	if (disk_dma_status_read() & DISK_DMA_ERROR)
		return -1;
	return 0;
}

static int host_write_disk(uint64_t addr, uint32_t disk_off, unsigned nbytes)
{
	if ((disk_off | nbytes) & (BLOCK_SIZE - 1))
		return -1;
	if (nbytes == 0 || nbytes > 4096)
		return -1;
	while (nbytes) {
		unsigned n = nbytes > FT_CHUNK_BYTES ? FT_CHUNK_BYTES : nbytes;
		if (ft_qn >= FT_MAX_CHUNKS)
			return -1;
		ft_q[ft_qn].addr = addr;
		ft_q[ft_qn].lba  = disk_off / BLOCK_SIZE;
		ft_q[ft_qn].nblk = n / BLOCK_SIZE;
		ft_qn++;
		addr     += n;
		disk_off += n;
		nbytes   -= n;
	}
	return 0;
}
#else
static int host_write_disk(uint64_t addr, uint32_t disk_off, unsigned nbytes)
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

static uint32_t sqe[16];               /* current submission entry */

/* ------------------------------------------------------------------------- */
/* Completion posting.                                                       */
/* ------------------------------------------------------------------------- */

static int post_cqe(struct nvme_queue *cq, uint16_t head_dbl_off,
		    uint16_t sqid, uint16_t sqhd, uint16_t cid,
		    uint32_t result, uint32_t status)
{
	uint32_t cqe[4];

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

	/* One retry: the first write may have spent itself resetting a leaked tag. */
	if (host_write(cq->base + (uint32_t)cq->pos * 16, cqe, 4) &&
	    host_write(cq->base + (uint32_t)cq->pos * 16, cqe, 4))
		return -1;

	cq->pos++;
	if (cq->pos >= cq->size) {
		cq->pos = 0;
		cq->phase ^= 1;
	}

	/* cfg_interrupt is not ordered with the posted MWr of this CQE. The
	 * driver polls the CQ on MSI; if the phase bit is not visible yet it
	 * drops the interrupt and waits for the block-layer timeout. */
	{
		unsigned i;
		for (i = 0; i < 2000; i++)
			(void)NVME_REG(REG_CSTS);
	}
	nvme_irq_send_write(1);
	return 0;
}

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

/* Write 4 KiB (1024 DW) of idbuf to a host buffer described by PRP1. */
static int write_page_prp1(uint64_t prp1)
{
	return host_write(prp1, idbuf, 1024);
}

/* ------------------------------------------------------------------------- */
/* Admin command processing.                                                 */
/* ------------------------------------------------------------------------- */

static void process_admin(void)
{
	uint8_t  opcode = sqe[0] & 0xff;
	uint16_t cid    = sqe[0] >> 16;
	uint64_t prp1   = (uint64_t)sqe[6] | ((uint64_t)sqe[7] << 32);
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
		if (have_page && write_page_prp1(prp1))
			status = SC_DATA_XFER_ERROR;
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
		(void)cdw11;
		break;
	case 0x0A: /* Get Features */
		if ((cdw10 & 0xff) == 0x07)
			result = 0;
		break;
	case 0x02: /* Get Log Page -> zeros */
		buf_clear();
		if (write_page_prp1(prp1))
			status = SC_DATA_XFER_ERROR;
		break;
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

	if (post && !ctrl_stopping())
		post_cqe(&acq, REG_CQ0HDBL, 0, asq.pos, cid, result, status);
}

/* ------------------------------------------------------------------------- */
/* IO command processing (read-only).                                        */
/* ------------------------------------------------------------------------- */

static uint32_t serve_read(uint64_t slba, uint32_t nblocks, uint64_t prp1, uint64_t prp2)
{
	uint32_t disk_off = (uint32_t)(slba * BLOCK_SIZE);
	uint32_t remaining = nblocks * BLOCK_SIZE;
	uint32_t offset = (uint32_t)(prp1 & (PAGE_SIZE - 1));
	uint32_t chunk;

	if (slba + nblocks > namespace_blocks())
		return SC_LBA_OUT_OF_RANGE;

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
		if (host_write_disk(prp2, disk_off, remaining))
			return SC_DATA_XFER_ERROR;
		return SC_SUCCESS;
	}

	/* More than two pages: PRP2 points to a PRP list (page pointers). */
	{
		uint64_t list = prp2;
		while (remaining) {
			uint64_t page = host_read_u64(list);
			list += 8;
			chunk = (remaining < PAGE_SIZE) ? remaining : PAGE_SIZE;
			if (host_write_disk(page, disk_off, chunk))
				return SC_DATA_XFER_ERROR;
			remaining -= chunk;
			disk_off  += chunk;
		}
	}
	return SC_SUCCESS;
}

static void process_io(void)
{
	uint8_t  opcode = sqe[0] & 0xff;
	uint16_t cid    = sqe[0] >> 16;
	uint64_t prp1   = (uint64_t)sqe[6] | ((uint64_t)sqe[7] << 32);
	uint64_t prp2   = (uint64_t)sqe[8] | ((uint64_t)sqe[9] << 32);
	uint64_t slba   = (uint64_t)sqe[10] | ((uint64_t)sqe[11] << 32);
	uint32_t nblk   = (sqe[12] & 0xffff) + 1;
	uint32_t status = SC_SUCCESS;

	switch (opcode) {
	case 0x02: /* Read */
#ifdef DISK_BACKEND_FT601
		ft_qn = 0;
#endif
		status = serve_read(slba, nblk, prp1, prp2);
#ifdef DISK_BACKEND_FT601
		if (status == SC_SUCCESS) {
			int i;
			for (i = 0; i < ft_qn; i++) {
				if (disk_dma_push(ft_q[i].addr, ft_q[i].lba, ft_q[i].nblk)) {
					disk_dma_cancel_write(1);
					status = SC_DATA_XFER_ERROR;
					break;
				}
			}
			if (status == SC_SUCCESS && disk_dma_wait())
				status = SC_DATA_XFER_ERROR;
		}
#endif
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

	post_cqe(&iocq, REG_CQ1HDBL, 1, iosq.pos, cid, 0, status);
}

/* ------------------------------------------------------------------------- */
/* Queue polling.                                                            */
/* ------------------------------------------------------------------------- */

static void service_admin_sq(void)
{
	uint16_t tail = (uint16_t)(NVME_REG(REG_SQ0TDBL) & 0xffff);
	while (asq.pos != tail) {
		if (host_read(asq.base + (uint32_t)asq.pos * 64, sqe, 16))
			return;
		asq.pos++;
		if (asq.pos >= asq.size)
			asq.pos = 0;
		process_admin();
		tail = (uint16_t)(NVME_REG(REG_SQ0TDBL) & 0xffff);
	}
}

static void service_io_sq(void)
{
	uint16_t tail = (uint16_t)(NVME_REG(REG_SQ1TDBL) & 0xffff);
	while (iosq.pos != tail) {
		if (host_read(iosq.base + (uint32_t)iosq.pos * 64, sqe, 16))
			return;
		iosq.pos++;
		if (iosq.pos >= iosq.size)
			iosq.pos = 0;
		process_io();
		tail = (uint16_t)(NVME_REG(REG_SQ1TDBL) & 0xffff);
	}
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

	NVME_REG(REG_CSTS) = CSTS_RDY;
	enabled = 1;
	uart_puts("nvme: enabled, asqs=");
	put_hex(asq.size, 4);
	uart_puts(" acqs=");
	put_hex(acq.size, 4);
	uart_puts("\r\n");
}

static void controller_disable(void)
{
	unsigned i;

	/* Reset the tag pool before clearing RDY. BIOS enumerates this class
	 * code and can leak a read tag; Linux waits for RDY to fall, then
	 * programs its own queues. Clearing RDY first would let that Identify
	 * race the reset. */
	host_dma_cancel_write(1);
#ifdef DISK_BACKEND_FT601
	disk_dma_cancel_write(1);
#endif
	for (i = 0; i < 1000; i++)
		(void)NVME_REG(REG_CSTS);
	NVME_REG(REG_CSTS) = 0;
	enabled = 0;
	io_sq_ready = io_cq_ready = 0;
	uart_puts("nvme: disabled\r\n");
}

/* ------------------------------------------------------------------------- */
/* Main.                                                                     */
/* ------------------------------------------------------------------------- */

int main(void)
{
	uint32_t hb = 0;

	/* Ensure controller starts not-ready; CAP/VS come from the ROM init. */
	NVME_REG(REG_CSTS) = 0;

	/* Enable our MSI side (vector 0); the PCIe core still gates on the host
	 * having enabled MSI in config space. */
	pcie_msi_enable_write(1);

	uart_puts("\r\nNVMe Squirrel controller\r\n");
	uart_puts("blocks=0x");
	put_hex(namespace_blocks(), 8);
	uart_puts(" (512B)\r\n");

	for (;;) {
		uint32_t cc  = NVME_REG(REG_CC);
		uint32_t en  = cc & CC_EN;

#ifdef DISK_BACKEND_FT601
		/* HELLO may arrive while the controller is disabled. Consume it
		 * before the RDY decision, and never from inside a read, so the
		 * response stream stays aligned with the one outstanding request. */
		if (!enabled || !(cc & CC_SHN_MASK))
			ft_poll();
#endif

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

		if (cc & CC_SHN_MASK) {
			uint32_t csts = NVME_REG(REG_CSTS);
			NVME_REG(REG_CSTS) = (csts & ~0xcu) | CSTS_SHST_COMPLETE;
		} else if (enabled) {
			/* Skip the queues once shutdown is requested. A DMA
			 * started here would delay SHST past the driver's wait. */
			service_admin_sq();
			if (io_sq_ready && io_cq_ready)
				service_io_sq();
		}

		/* Low-rate heartbeat so the console shows liveness. */
		if ((++hb & 0x3fffff) == 0) {
			uart_puts("cc=0x");   put_hex(cc, 8);
			uart_puts(" csts=0x"); put_hex(NVME_REG(REG_CSTS), 8);
			uart_puts(" link=0x"); put_hex(pcie_phy_link_status_read(), 8);
			uart_puts("\r\n");
		}
	}
	return 0;
}
