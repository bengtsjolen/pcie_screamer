#!/usr/bin/env python3
"""Create an ext4 image large enough to hold a list of files.

Each file is copied to the root of the image under its own name. The image
is only as large as the file data, a 4 MiB journal and the ext4 metadata,
with a little free space left over. File bytes are written once, straight
into the image. The journal is then written empty, with a valid superblock,
so a read-only mount can open it without replaying anything.

Usage:
    software/make_ext4_image.py -o image.ext4 file1 file2
    software/make_ext4_image.py -o image.ext4 --files-from list.txt

Requires mkfs.ext4, debugfs and dumpe2fs (e2fsprogs).
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile

BLOCK = 4096
JOURNAL_MIB = 4
MIN_IMAGE = 16 * 1024 * 1024
FREE_SLACK = 1 * 1024 * 1024
# Journal superblock, big-endian, as fs/jbd2 reads it on every mount.
JBD2_MAGIC = 0xC03B3998
JBD2_SUPERBLOCK_V2 = 4


def _need(tool):
    path = shutil.which(tool)
    if path is None:
        sys.exit(f"missing {tool} (e2fsprogs)")
    return path


def _run(cmd):
    result = subprocess.run(cmd, text=True, capture_output=True)
    if result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        sys.exit(f"command failed ({result.returncode}): {' '.join(cmd)}")
    return result.stdout


def _files_from(path):
    files = []
    with open(path) as handle:
        for line in handle:
            line = line.strip()
            if line and not line.startswith("#"):
                files.append(line)
    return files


def _collect(paths):
    """Return (basename, absolute source path, size) for each file."""
    chosen = []
    seen = {}
    for path in paths:
        if not os.path.isfile(path):
            sys.exit(f"not a regular file: {path}")
        name = os.path.basename(path)
        if name in ("", ".", "..", "lost+found"):
            sys.exit(f"refusing destination name {name!r} from {path}")
        if any(c in name for c in "\n\r\"\\"):
            sys.exit(f"unsupported character in file name {name!r}")
        if name in seen:
            sys.exit(f"{name!r} comes from both {seen[name]} and {path}")
        seen[name] = path
        chosen.append((name, os.path.abspath(path), os.path.getsize(path)))
    if not chosen:
        sys.exit("no files given")
    return chosen


def _align(size):
    return (size + BLOCK - 1) & ~(BLOCK - 1)


def _estimate(files):
    data = sum(size for _, _, size in files)
    # One inode table entry is 256 bytes. A few dozen spare inodes keep the
    # table small on a large image that only holds a handful of files.
    inodes = max(len(files) + 64, 128)
    groups = max(1, (data + MIN_IMAGE) // (128 * 1024 * 1024) + 1)
    meta = (JOURNAL_MIB * 1024 * 1024) + (inodes * 256) + (groups * 64 * 1024)
    meta += FREE_SLACK + MIN_IMAGE // 4
    return _align(max(MIN_IMAGE, data + meta)), data, inodes


def _header_value(image, label):
    text = _run(["dumpe2fs", "-h", image])
    prefix = label + ":"
    for line in text.splitlines():
        if line.startswith(prefix):
            return int(line.split(":", 1)[1].strip())
    sys.exit(f"dumpe2fs did not report {label}")


def _make_fs(image, size, inodes, label):
    with open(image, "wb") as handle:
        handle.truncate(size)
    cmd = [
        "mkfs.ext4", "-F", "-q",
        "-b", str(BLOCK),
        "-m", "0",
        "-N", str(inodes),
        "-J", f"size={JOURNAL_MIB}",
        "-E", "lazy_itable_init=0,lazy_journal_init=0",
        image,
    ]
    if label:
        cmd[1:1] = ["-L", label]
    _run(cmd)


def _free_bytes(image):
    blocks = _header_value(image, "Free blocks")
    block_size = _header_value(image, "Block size")
    return blocks * block_size


def _copy(image, files):
    # debugfs writes each host file straight into the image. Modes are the
    # source permission bits, owned by root, so the image does not carry the
    # uid of whoever built it.
    lines = []
    for name, src, _size in files:
        mode = 0o100000 | (os.stat(src).st_mode & 0o777)
        lines.append(f'write "{src}" "{name}"\n')
        lines.append(f'set_inode_field "{name}" mode {mode:06o}\n')
        lines.append(f'set_inode_field "{name}" uid 0\n')
        lines.append(f'set_inode_field "{name}" gid 0\n')
    with tempfile.NamedTemporaryFile("w", prefix="mkext4-", delete=False) as handle:
        handle.writelines(lines)
        commands = handle.name
    try:
        _run(["debugfs", "-w", "-f", commands, image])
    finally:
        os.unlink(commands)


def _journal_blocks(image):
    # dumpe2fs exits with an error when the journal superblock is still
    # blank, which is the case this step exists to repair. The inode number
    # is in the report either way.
    result = subprocess.run(["dumpe2fs", "-h", image], text=True, capture_output=True)
    inode = None
    for line in result.stdout.splitlines():
        if line.startswith("Journal inode:"):
            inode = int(line.split(":", 1)[1].strip())
    if inode is None:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        sys.exit("dumpe2fs did not report a journal inode")
    text = _run(["debugfs", "-R", f"blocks <{inode}>", image])
    blocks = [int(token) for token in text.split() if token.isdigit()]
    if len(blocks) < 2:
        sys.exit("journal inode has no blocks")
    return blocks


def _seal_journal(image):
    """Write an empty journal the kernel can open without replaying it.

    A read-only mount still reads the journal superblock before it trusts
    the root directory. mkfs leaves that block unwritten unless lazy journal
    init is disabled, and an unwritten block has no journal magic, so the
    mount stops with "no valid journal superblock". s_start 0 means the log
    is empty, so there is nothing to replay and the mount does not write.
    """
    blocks = _journal_blocks(image)
    superblock = bytearray(BLOCK)

    def store(offset, value):
        superblock[offset:offset + 4] = value.to_bytes(4, "big")

    store(0x00, JBD2_MAGIC)
    store(0x04, JBD2_SUPERBLOCK_V2)
    store(0x0C, BLOCK)
    store(0x10, len(blocks))
    store(0x14, 1)  # s_first, block where transactions would begin
    store(0x18, 1)  # s_sequence
    store(0x1C, 0)  # s_start, 0 means the journal is empty
    zeros = bytes(BLOCK)
    with open(image, "r+b") as handle:
        for block in blocks[1:]:
            handle.seek(block * BLOCK)
            handle.write(zeros)
        # Last, so a repeated block number cannot wipe the superblock.
        handle.seek(blocks[0] * BLOCK)
        handle.write(superblock)


def _check_sizes(image, files):
    for name, _src, size in files:
        text = _run(["debugfs", "-R", f'stat "{name}"', image])
        match = re.search(r"\bSize:\s+(\d+)", text)
        reported = int(match.group(1)) if match else None
        if reported != size:
            sys.exit(f"{name}: image has {reported} bytes, source has {size}")


def main():
    parser = argparse.ArgumentParser(
        description="Create an ext4 image and copy the given files into its root.")
    parser.add_argument("-o", "--output", required=True, help="image file to create")
    parser.add_argument("--files-from", metavar="LIST",
                        help="text file with one source path per line")
    parser.add_argument("-L", "--label", default="", help="filesystem volume label")
    parser.add_argument("-f", "--force", action="store_true",
                        help="replace an existing image file")
    parser.add_argument("files", nargs="*", help="files to copy into the image root")
    args = parser.parse_args()

    for tool in ("mkfs.ext4", "debugfs", "dumpe2fs"):
        _need(tool)

    paths = list(args.files)
    if args.files_from:
        paths.extend(_files_from(args.files_from))
    files = _collect(paths)

    output = os.path.abspath(args.output)
    if os.path.exists(output) and not args.force:
        sys.exit(f"{output} already exists (pass --force to replace it)")
    parent = os.path.dirname(output)
    if parent and not os.path.isdir(parent):
        sys.exit(f"output directory does not exist: {parent}")

    size, data, inodes = _estimate(files)
    try:
        for _attempt in range(4):
            _make_fs(output, size, inodes, args.label)
            free = _free_bytes(output)
            if free >= data + FREE_SLACK:
                break
            short = (data + FREE_SLACK) - free
            size = _align(size + short + 8 * 1024 * 1024)
        else:
            sys.exit("filesystem stayed too small for the file data")
        _copy(output, files)
        _check_sizes(output, files)
        _seal_journal(output)
    except BaseException:
        if os.path.exists(output):
            os.unlink(output)
        raise

    print(f"wrote {output}: {len(files)} files, {data} bytes of data, "
          f"image {_header_value(output, 'Block count') * BLOCK} bytes")


if __name__ == "__main__":
    main()
