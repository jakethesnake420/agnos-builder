#!/usr/bin/env python3
import argparse
import glob
import os
import struct
import time

# XOR checksum seed for normal frames
CHK_SEED = 0xAB

def autodetect_dev() -> str:
    cands = sorted(glob.glob("/dev/panda_spi*"))
    if not cands:
        raise SystemExit("No /dev/panda_spi* devices found. Specify --dev.")
    return cands[0]

def xor_chk(data: bytes) -> int:
    chk = CHK_SEED
    for b in data:
        chk ^= b
    return chk & 0xFF

def build_header(endpoint: int, mosi_len: int, miso_len: int) -> bytes:
    h = bytearray(7)
    h[0] = 0x5A
    h[1] = endpoint & 0xFF
    h[2] = mosi_len & 0xFF
    h[3] = (mosi_len >> 8) & 0xFF
    h[4] = miso_len & 0xFF
    h[5] = (miso_len >> 8) & 0xFF
    h[6] = xor_chk(h[:6])
    return bytes(h)

def read_full(fd: int, nbytes: int) -> bytes:
    buf = bytearray()
    while len(buf) < nbytes:
        chunk = os.read(fd, nbytes - len(buf))
        if not chunk:
            raise OSError("short read")
        buf.extend(chunk)
    return bytes(buf)

def spi_command(fd: int, endpoint: int, payload: bytes, miso_len: int) -> bytes:
    """Send a generic command over the SPI protocol and return the DACK payload bytes.
    endpoint: endpoint ID (e.g., 0x00 for control)
    payload: MOSI payload to send (checksum added automatically)
    miso_len: maximum response bytes expected
    """
    # Header
    hdr = build_header(endpoint, len(payload), miso_len)
    if os.write(fd, hdr) != len(hdr):
        raise OSError("header write failed")
    # Data + checksum
    chk = xor_chk(payload)
    if os.write(fd, payload + bytes([chk])) != len(payload) + 1:
        raise OSError("payload write failed")
    # Read DACK
    to_read = 4 + miso_len
    try:
        dack = os.read(fd, to_read)
    except OSError as e:
        # Kernel returns EIO when device NACKs the transaction
        if getattr(e, 'errno', None) == 5:
            raise SystemExit("NACK")
        raise
    if not dack or len(dack) < 1:
        raise SystemExit("short read")
    if dack[0] == 0x1F:
        raise SystemExit("NACK")
    if dack[0] != 0x85:
        raise SystemExit(f"unexpected start byte: 0x{dack[0]:02X}")
    if len(dack) < 3:
        dack += read_full(fd, 3 - len(dack))
    resp_len = dack[1] | (dack[2] << 8)
    need = 1 + 2 + resp_len + 1
    if len(dack) < need:
        dack += read_full(fd, need - len(dack))
    return dack[3:3+resp_len]

def build_control_payload(request: int, param1: int = 0, param2: int = 0, length: int = 0, extra: bytes = b"", min_size: int = 8) -> bytes:
    """Construct ControlPacket_t for endpoint 0x00 per README.
    Fields: request(u8), param1(u8), param2(u16 LE), length(u16 LE), followed by optional extra bytes.
    Pads to at least min_size bytes (default 8) to satisfy MOSI_LEN >= sizeof(ControlPacket_t) on some firmwares.
    If extra is provided and length is 0, length is set to len(extra).
    """
    if extra and (length is None or length == 0 or length < len(extra)):
        length = len(extra)
    base = bytes([request & 0xFF, param1 & 0xFF]) + struct.pack('<HH', param2 & 0xFFFF, length & 0xFFFF)
    pl = base + (extra or b"")
    if len(pl) < min_size:
        pl += b"\x00" * (min_size - len(pl))
    return pl

def control_command(fd: int, request: int, param1: int = 0, param2: int = 0, length: int = 0, extra: bytes = b"", miso_len: int = 128, retries: int = 3, inter_delay_s: float = 0.001) -> bytes:
    """Send a control endpoint (0x00) command with simple NACK retry on header phase.
    Returns the DACK payload bytes.
    """
    payload = build_control_payload(request, param1, param2, length, extra)
    last_exc = None
    for i in range(retries + 1):
        try:
            return spi_command(fd, 0x00, payload, miso_len)
        except SystemExit as e:
            # NACK on header or data; brief backoff and retry
            last_exc = e
            time.sleep(inter_delay_s)
            continue
        except OSError as e:
            # Treat EIO as NACK-equivalent for retry purposes
            if getattr(e, 'errno', None) == 5:
                last_exc = SystemExit("NACK")
                time.sleep(inter_delay_s)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise SystemExit("NACK")

def run_read(fd: int, endpoint: int, miso_len: int) -> None:
    # Send header (MOSI_LEN=0) and expect kernel to handle HACK/NACK
    hdr = build_header(endpoint, 0, miso_len)
    if os.write(fd, hdr) != len(hdr):
        raise OSError("header write failed")

    # Data phase: MOSI_LEN=0 -> send only checksum byte (seed)
    chk = bytes([CHK_SEED])
    if os.write(fd, chk) != 1:
        raise OSError("data checksum write failed")

    # Read DACK frame. Kernel validates and may return trimmed size 4+resp_len
    to_read = 4 + miso_len
    dack = os.read(fd, to_read)
    if not dack or len(dack) < 1:
        raise SystemExit("short read")
    # Treat NACK as a valid outcome for this smoke test
    if dack[0] == 0x1F:
        return
    # DACK happy path
    if dack[0] != 0x85:
        raise SystemExit(f"unexpected start byte: 0x{dack[0]:02X}")
    if len(dack) < 3:
        dack += read_full(fd, 3 - len(dack))
    resp_len = dack[1] | (dack[2] << 8)
    need = 1 + 2 + resp_len + 1
    if len(dack) < need:
        dack += read_full(fd, need - len(dack))
    # payload = dack[3:3+resp_len]

def run_version(fd: int) -> None:
    """Special VERSION request (no header):
    - Write ASCII "VERSION" (7 bytes)
    - Read 9 bytes: magic (7) + data_len (LE, 2)
    - Read data_len + 1 more: data + CRC8 (init 0xD5)
    - Parse fields and print a compact summary
    """
    # Send the special magic
    if os.write(fd, b"VERSION") != 7:
        raise OSError("VERSION write failed")
    # Read magic + len
    head = read_full(fd, 9)
    if head[:7] != b"VERSION":
        raise ValueError("Bad magic in VERSION response")
    data_len = head[7] | (head[8] << 8)
    # Read data + CRC8
    tail = read_full(fd, data_len + 1)
    data = tail[:data_len]
    crc = tail[data_len]
    # Parse: 12-byte serial, 1-byte hw_type, 1-byte bootstub, 1-byte protocol
    if data_len >= 15:
        serial = data[0:12].hex()
        hw_type = data[12]
        bootstub = data[13]
        proto = data[14]
        print(f"serial={serial} hw={hw_type} boot={bootstub} proto=0x{proto:02X} crc=0x{crc:02X}")
    else:
        # Fallback: print raw
        print(f"len={data_len} data={data.hex()} crc=0x{crc:02X}")



def main():
    ap = argparse.ArgumentParser(description="Panda SPI tests")
    ap.add_argument("--dev", default=None, help="Device path (default: first /dev/panda_spi*)")
    sub = ap.add_subparsers(dest="cmd")

    sp_v = sub.add_parser("version", help="Special VERSION request (no header)")

    sp_r = sub.add_parser("read", help="Header+DACK read flow (MOSI_LEN=0)")
    sp_r.add_argument("--endpoint", type=lambda x: int(x, 0), default=0x01, help="Endpoint (default 0x01)")
    sp_r.add_argument("--miso", type=int, default=64, help="Requested MISO length (default 64)")
    sp_r.add_argument("--iters", type=int, default=5, help="Iterations to run (default 5)")

    sp_c = sub.add_parser("control", help="Send a control command (endpoint 0x00)")
    sp_c.add_argument("--req", type=lambda x: int(x, 0), required=True, help="Request code (e.g., 0xA8, 0xD6)")
    sp_c.add_argument("--p1", type=lambda x: int(x, 0), default=0, help="param1 (u8)")
    sp_c.add_argument("--p2", type=lambda x: int(x, 0), default=0, help="param2 (u16)")
    sp_c.add_argument("--len", dest="length", type=lambda x: int(x, 0), default=0, help="length (u16)")
    sp_c.add_argument("--extra", default="", help="extra payload hex string (no 0x, even length)")
    sp_c.add_argument("--miso", type=int, default=256, help="Max expected response bytes")

    sub.add_parser("test-all", help="Run a small suite of control endpoint checks")
    sub.add_parser("spam", help="Run a spammy test of all control commands")

    args = ap.parse_args()
    cmd = args.cmd or "version"
    dev = args.dev or autodetect_dev()

    with os.fdopen(os.open(dev, os.O_RDWR)) as f:
        def try_cmd(name, req, p1=0, p2=0, length=0, miso=128, extra=b""):
            try:
                resp = control_command(f.fileno(), req, p1, p2, length, extra, miso)
                #print(f"{name}: {resp.hex()}")
            except SystemExit as e:
                print(f"{name}: {e}")
            except Exception as e:
                print(f"{name}: error: {e}")
            time.sleep(0.001)

        if cmd == "version":
            run_version(f.fileno())
        elif cmd == "read":
            for _ in range(args.iters):
                run_read(f.fileno(), args.endpoint, args.miso)
        elif cmd == "control":
            extra = bytes.fromhex(args.extra) if args.extra else b""
            try:
                data = control_command(f.fileno(), args.req, args.p1, args.p2, args.length, extra, args.miso)
                # Pretty-print for a few known responses
                if args.req == 0xA8 and len(data) >= 4:
                    val = struct.unpack('<I', data[:4])[0]
                    print(f"timer_us={val}")
                elif args.req == 0xB2 and len(data) >= 2:
                    rpm = struct.unpack('<H', data[:2])[0]
                    print(f"fan_rpm={rpm}")
                elif args.req == 0xC1 and len(data) >= 1:
                    print(f"hw_type={data[0]}")
                elif args.req == 0xC3 and len(data) >= 12:
                    print(f"mcu_uid={data[:12].hex()}")
                elif args.req == 0xD6:
                    s = data.rstrip(b"\x00").decode('ascii', errors='ignore')
                    print(s)
                elif args.req == 0xDD and len(data) >= 3:
                    print(f"versions health={data[0]} can={data[1]} can_health={data[2]}")
                else:
                    print(data.hex())
            except SystemExit as e:
                print(str(e))
                raise
        elif cmd == "test-all":
            # Safe queries (miso sizes chosen per README expectations)
            try_cmd("timer", 0xA8, miso=4)
            try_cmd("fan_rpm", 0xB2, miso=2)
            try_cmd("hw_type", 0xC1, miso=8)
            try_cmd("mcu_uid", 0xC3, miso=16)
            try_cmd("health", 0xD2, miso=58)
            try_cmd("sig_0_63", 0xD3, miso=64)
            try_cmd("sig_64_127", 0xD4, miso=64)
            try_cmd("git_version", 0xD6, miso=128)
            try_cmd("packet_versions", 0xDD, miso=3)
        elif cmd == "spam":
            for _ in range(1000):
                try_cmd("timer", 0xA8, miso=4)
                try_cmd("fan_rpm", 0xB2, miso=2)
                try_cmd("hw_type", 0xC1, miso=8)
                try_cmd("mcu_uid", 0xC3, miso=16)
                try_cmd("health", 0xD2, miso=58)
                try_cmd("sig_0_63", 0xD3, miso=64)
                try_cmd("sig_64_127", 0xD4, miso=64)
                try_cmd("git_version", 0xD6, miso=128)
                try_cmd("packet_versions", 0xDD, miso=3)
                

if __name__ == "__main__":
    main()
