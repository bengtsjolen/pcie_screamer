#
# Build-time generator for the in-bitstream NVMe disk image.
#
# Produces a tiny, self-contained FAT12 filesystem (default 64 KiB) that is
# baked into BRAM and served read-only by the NVMe controller firmware.  The
# host sees it as /dev/nvme0n1 and can `mount -o ro` it as vfat.
#
# Kept dependency-free (no mkfs/mtools) so it runs anywhere the gateware builds.
# `read_fat12_file()` parses the image back out so the build can self-check the
# layout without loop-mounting.
#
# License: BSD-2-Clause

import struct

SECTOR_SIZE = 512


def _fat12_set(fat, cluster, value):
    """Write a 12-bit FAT entry (packed 1.5 bytes per entry)."""
    off = (cluster * 3) // 2
    if cluster & 1:
        fat[off]     = (fat[off] & 0x0F) | ((value << 4) & 0xF0)
        fat[off + 1] = (value >> 4) & 0xFF
    else:
        fat[off]     = value & 0xFF
        fat[off + 1] = (fat[off + 1] & 0xF0) | ((value >> 8) & 0x0F)


def _fat12_get(fat, cluster):
    off = (cluster * 3) // 2
    if cluster & 1:
        return ((fat[off] & 0xF0) >> 4) | (fat[off + 1] << 4)
    return fat[off] | ((fat[off + 1] & 0x0F) << 8)


def _short_name(name):
    """Encode `NAME.EXT` as an 8+3 padded, upper-cased directory field."""
    if "." in name:
        base, ext = name.rsplit(".", 1)
    else:
        base, ext = name, ""
    base = base.upper()[:8].ljust(8)
    ext  = ext.upper()[:3].ljust(3)
    return (base + ext).encode("ascii")


def build_fat12_image(size_bytes=64 * 1024, label="NVME ROM", files=None, volume_id=0x4E564D45):
    """Return a `bytearray` holding a FAT12 filesystem of `size_bytes`.

    `files` is a list of `(name, bytes)`; defaults to a single README.TXT.
    """
    if files is None:
        files = [(
            "README.TXT",
            b"This volume is served read-only by an FPGA NVMe controller.\r\n"
            b"The backing store lives in the bitstream (Phase 1) and later over\r\n"
            b"FT601 from a host application (Phase 2).\r\n",
        )]

    assert size_bytes % SECTOR_SIZE == 0, "image size must be a multiple of 512"
    total_sectors = size_bytes // SECTOR_SIZE
    assert 8 <= total_sectors < 0x10000, "unsupported disk geometry"

    reserved_sectors = 1
    num_fats         = 2
    root_entries     = 16                       # 16 * 32 B = exactly one sector.
    root_sectors     = (root_entries * 32 + SECTOR_SIZE - 1) // SECTOR_SIZE
    sectors_per_clus = 1
    fat_sectors      = 1                         # 512 B of FAT12 -> up to 341 entries.

    data_start_sector = reserved_sectors + num_fats * fat_sectors + root_sectors
    data_sectors      = total_sectors - data_start_sector
    total_clusters    = data_sectors // sectors_per_clus
    assert total_clusters + 2 <= (fat_sectors * SECTOR_SIZE * 2) // 3, "FAT too small"
    assert total_clusters < 4085, "too many clusters for FAT12"

    image = bytearray(size_bytes)

    # ---- Boot sector / BPB -----------------------------------------------------------------
    bs = image  # offset 0
    bs[0:3] = bytes([0xEB, 0x3C, 0x90])
    bs[3:11] = b"MSWIN4.1"
    struct.pack_into("<H", bs, 0x0B, SECTOR_SIZE)
    bs[0x0D] = sectors_per_clus
    struct.pack_into("<H", bs, 0x0E, reserved_sectors)
    bs[0x10] = num_fats
    struct.pack_into("<H", bs, 0x11, root_entries)
    struct.pack_into("<H", bs, 0x13, total_sectors)
    bs[0x15] = 0xF8                              # media descriptor (fixed disk).
    struct.pack_into("<H", bs, 0x16, fat_sectors)
    struct.pack_into("<H", bs, 0x18, 32)         # sectors per track (cosmetic).
    struct.pack_into("<H", bs, 0x1A, 2)          # heads (cosmetic).
    struct.pack_into("<I", bs, 0x1C, 0)          # hidden sectors.
    struct.pack_into("<I", bs, 0x20, 0)          # total sectors (32-bit, unused here).
    bs[0x24] = 0x80                              # drive number.
    bs[0x26] = 0x29                              # extended boot signature.
    struct.pack_into("<I", bs, 0x27, volume_id)
    bs[0x2B:0x36] = label.upper()[:11].ljust(11).encode("ascii")
    bs[0x36:0x3E] = b"FAT12   "
    bs[0x1FE] = 0x55
    bs[0x1FF] = 0xAA

    # ---- FAT -------------------------------------------------------------------------------
    fat = bytearray(fat_sectors * SECTOR_SIZE)
    _fat12_set(fat, 0, 0xF00 | 0xF8)            # reserved cluster 0 (media in low byte).
    _fat12_set(fat, 1, 0xFFF)                   # reserved cluster 1 (EOC).

    # ---- Root directory + file data --------------------------------------------------------
    root = bytearray(root_sectors * SECTOR_SIZE)
    next_cluster = 2
    entry_index  = 0

    # Volume label directory entry (nice-to-have for mounters).
    lbl = bytearray(32)
    lbl[0:11] = label.upper()[:11].ljust(11).encode("ascii")
    lbl[0x0B] = 0x08                            # ATTR_VOLUME_ID.
    root[0:32] = lbl
    entry_index = 1

    for name, content in files:
        content = bytes(content)
        first_cluster = next_cluster
        nclusters = max(1, (len(content) + SECTOR_SIZE - 1) // SECTOR_SIZE)
        # Lay out the cluster chain in the FAT and copy data into the data region.
        for i in range(nclusters):
            cluster = first_cluster + i
            is_last = (i == nclusters - 1)
            _fat12_set(fat, cluster, 0xFFF if is_last else (cluster + 1))
            sector = data_start_sector + (cluster - 2) * sectors_per_clus
            off    = sector * SECTOR_SIZE
            chunk  = content[i * SECTOR_SIZE:(i + 1) * SECTOR_SIZE]
            image[off:off + len(chunk)] = chunk
        next_cluster += nclusters

        # Directory entry.
        ent = bytearray(32)
        ent[0:11] = _short_name(name)
        ent[0x0B] = 0x21                        # ATTR_READ_ONLY | ATTR_ARCHIVE.
        struct.pack_into("<H", ent, 0x1A, first_cluster)
        struct.pack_into("<I", ent, 0x1C, len(content))
        root[entry_index * 32:(entry_index + 1) * 32] = ent
        entry_index += 1
        assert entry_index <= root_entries, "root directory full"

    # ---- Place FAT copies and root dir into the image --------------------------------------
    for i in range(num_fats):
        off = (reserved_sectors + i * fat_sectors) * SECTOR_SIZE
        image[off:off + len(fat)] = fat
    root_off = (reserved_sectors + num_fats * fat_sectors) * SECTOR_SIZE
    image[root_off:root_off + len(root)] = root

    return image


def read_fat12_file(image, name):
    """Parse `image` and return the bytes of `name` (for build self-checks)."""
    bps   = struct.unpack_from("<H", image, 0x0B)[0]
    spc   = image[0x0D]
    resv  = struct.unpack_from("<H", image, 0x0E)[0]
    nfats = image[0x10]
    rootn = struct.unpack_from("<H", image, 0x11)[0]
    fatsz = struct.unpack_from("<H", image, 0x16)[0]

    fat      = image[resv * bps: resv * bps + fatsz * bps]
    root_off = (resv + nfats * fatsz) * bps
    root_sec = (rootn * 32 + bps - 1) // bps
    data_sec = resv + nfats * fatsz + root_sec

    target = _short_name(name)
    for e in range(rootn):
        ent = image[root_off + e * 32: root_off + (e + 1) * 32]
        if ent[0] in (0x00, 0xE5) or (ent[0x0B] & 0x08):
            continue
        if ent[0:11] != target:
            continue
        cluster = struct.unpack_from("<H", ent, 0x1A)[0]
        size    = struct.unpack_from("<I", ent, 0x1C)[0]
        out = bytearray()
        while 2 <= cluster < 0xFF0 and len(out) < size:
            sector = data_sec + (cluster - 2) * spc
            off    = sector * bps
            out += image[off: off + spc * bps]
            cluster = _fat12_get(fat, cluster)
        return bytes(out[:size])
    raise KeyError(name)


def image_to_words(image):
    """Convert a byte image to a list of little-endian 32-bit words for ROM init."""
    if len(image) % 4:
        image = bytes(image) + b"\x00" * (4 - len(image) % 4)
    return list(struct.unpack("<%dI" % (len(image) // 4), bytes(image)))
