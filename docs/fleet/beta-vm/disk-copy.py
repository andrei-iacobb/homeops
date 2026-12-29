#!/usr/bin/env python3
"""Copies a VM disk into a sparse raw file, over one TCP connection.

  send DEVICE --listen PORT                 the whole disk
  send DEVICE --base OLDER --listen PORT    only the 1 MiB blocks that differ from OLDER
  recv FILE --from HOST:PORT --token T      write what send offers
  sum FILE                                  checksum of a disk or file, to compare both ends

send prints the recv command to run and, at the end, the checksum of DEVICE.
All-zero blocks are never sent, stored or summed, so a mostly empty disk is quick.
recv refuses to touch a file that has a `ready` marker beside it: a VM may be running on it.
The stream is not encrypted. It is checksummed, and only the holder of the token gets it.
Needs Python 3.8 and nothing else.
"""
import argparse
import fcntl
import hashlib
import hmac
import os
import secrets
import socket
import struct
import sys
import time

BLOCK = 1 << 20
ZERO = bytes(BLOCK)
RECORD = struct.Struct(">QI")  # offset, length; a length of 0 means "this block is now zero"
END = (1 << 64) - 1


def size_of(f):
    return f.seek(0, os.SEEK_END)


def blocks(f, size):
    f.seek(0)
    for offset in range(0, size, BLOCK):
        data = f.read(min(BLOCK, size - offset))
        if len(data) != min(BLOCK, size - offset):
            sys.exit(f"short read at {offset}")
        yield offset, data


def is_zero(data):
    return data == ZERO[: len(data)]


def add(digest, offset, data):
    digest.update(RECORD.pack(offset, len(data)))
    digest.update(data)


def progress(started, done, size, sent):
    mb = 1 << 20
    print(f"\r{done * 100 // size:3d}%  {done // mb} MiB read, {sent // mb} MiB sent, "
          f"{int(time.time() - started)}s", end="", file=sys.stderr, flush=True)


def read_exactly(conn, n):
    data = bytearray()
    while len(data) < n:
        part = conn.recv(min(n - len(data), 1 << 20))
        if not part:
            sys.exit("\nthe connection closed early: nothing is complete, run both ends again")
        data += part
    return bytes(data)


def send(args):
    new = open(args.device, "rb", buffering=0)
    size = size_of(new)
    base = open(args.base, "rb", buffering=0) if args.base else None
    if base and size_of(base) != size:
        sys.exit("--base is not the same size as the disk")
    token = secrets.token_hex(16)
    server = socket.create_server(("", args.listen))
    print(f"waiting. In the pod run:\n  python3 -I /tmp/disk-copy.py recv /disk/beta.raw "
          f"--from <this host>:{args.listen} --token {token}", file=sys.stderr, flush=True)
    while True:
        conn, peer = server.accept()
        conn.settimeout(600)
        if hmac.compare_digest(read_exactly(conn, 32), token.encode()):
            break
        print(f"wrong token from {peer[0]}, ignored", file=sys.stderr)
        conn.close()
    server.close()
    image, stream = hashlib.blake2b(), hashlib.blake2b()
    out = conn.makefile("wb", buffering=4 << 20)

    def emit(data):
        stream.update(data)
        out.write(data)

    emit(struct.pack(">QB", size, 1 if base else 0))
    out.flush()
    started, sent, last = time.time(), 0, 0
    olds = blocks(base, size) if base else None
    for offset, data in blocks(new, size):
        old = next(olds)[1] if olds else None
        zero = is_zero(data)
        if not zero:
            add(image, offset, data)
        if data != old and not (zero and old is None):
            emit(RECORD.pack(offset, 0 if zero else len(data)))
            if not zero:
                emit(data)
                sent += len(data)
        if time.time() - last > 2:
            last = time.time()
            out.flush()  # a quiet stretch must not run into the receiver's timeout
            progress(started, offset, size, sent)
    emit(RECORD.pack(END, 0))
    out.write(stream.digest())
    out.flush()
    conn.shutdown(socket.SHUT_WR)
    answer = conn.makefile("r").readline().strip()
    progress(started, size, size, sent)
    print(f"\nthe other end says: {answer or 'nothing (it failed)'}", file=sys.stderr)
    print(f"checksum of {args.device}: {image.hexdigest()[:32]}")
    return 0 if answer.startswith("ok") else 1


def recv(args):
    if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(args.file)), "ready")):
        sys.exit("there is a `ready` marker beside the file: a VM may be running on it. Refusing.")
    host, port = args.source.rsplit(":", 1)
    conn = socket.create_connection((host, int(port)), 30)
    conn.settimeout(600)
    conn.sendall(args.token.encode())
    stream = hashlib.blake2b()

    def take(n):
        data = read_exactly(conn, n)
        stream.update(data)
        return data

    size, delta = struct.unpack(">QB", take(9))
    exists = os.path.exists(args.file)
    if delta and not (exists and os.path.getsize(args.file) == size):
        sys.exit("this is a delta, but the full copy is not here (or has another size)")
    if not delta and exists:
        sys.exit(f"{args.file} exists. Delete it first if you mean to start again.")
    fd = os.open(args.file, os.O_WRONLY | os.O_CREAT, 0o660)
    try:  # QEMU locks the image it runs on
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("the file is in use, a VM is probably running on it. Refusing.")
    os.ftruncate(fd, size)
    written = unsynced = count = 0
    while True:
        offset, length = RECORD.unpack(take(RECORD.size))
        if offset == END:
            break
        data = take(length) if length else ZERO[: min(BLOCK, size - offset)]
        os.pwrite(fd, data, offset)
        count += 1
        written += len(data)
        unsynced += len(data)
        if unsynced >= 64 << 20:  # keep the page cache small: the disk under this is throttled
            os.fdatasync(fd)
            unsynced = 0
    os.fsync(fd)
    os.close(fd)
    good = hmac.compare_digest(read_exactly(conn, 64), stream.digest())
    answer = f"ok, {count} blocks ({written >> 20} MiB) written" if good else "FAILED: the stream was damaged, do not use this copy"
    conn.sendall((answer + "\n").encode())
    print(answer)
    return 0 if good else 1


def checksum(args):
    f = open(args.file, "rb", buffering=0)
    size = size_of(f)
    image = hashlib.blake2b()
    started = last = time.time()
    for offset, data in blocks(f, size):
        if not is_zero(data):
            add(image, offset, data)
        if time.time() - last > 2:
            last = time.time()
            progress(started, offset, size, 0)
    print(f"\nchecksum of {args.file}: {image.hexdigest()[:32]}")
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("send")
    s.add_argument("device")
    s.add_argument("--base")
    s.add_argument("--listen", type=int, required=True)
    r = sub.add_parser("recv")
    r.add_argument("file")
    r.add_argument("--from", dest="source", required=True)
    r.add_argument("--token", required=True)
    c = sub.add_parser("sum")
    c.add_argument("file")
    args = p.parse_args()
    return {"send": send, "recv": recv, "sum": checksum}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
