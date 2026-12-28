"""Write the Phase 3 golden ABI files (plan v3 §4) as plain hex text (`xxd -p` layout)."""
import struct, sys, zlib, pathlib

out = pathlib.Path(sys.argv[1])

def xxd(data: bytes) -> bytes:
    """Plain hex, 30 bytes per line (the `xxd -p` layout), so `xxd -r -p` restores the bytes."""
    hexed = data.hex()
    return ("\n".join(hexed[i:i + 60] for i in range(0, len(hexed), 60)) + "\n").encode()


def unxxd(text: bytes) -> bytes:
    return bytes.fromhex("".join(text.decode().split()))


def put(buf, off, fmt, *v):
    struct.pack_into("<" + fmt, buf, off, *v)


# 4.2 header (0x100)
H_COUNTERS_OFF, H_PUB_OFF = 0x100, 0x900
LOG_SIZE = 16384
LOG_OFF = H_PUB_OFF + 0x920
LOG_BYTES = 16 + LOG_SIZE
FRAME_OFF = LOG_OFF + LOG_BYTES
FRAME_BYTES = 32 + 288000
TOTAL = FRAME_OFF + FRAME_BYTES
def header():
    h = bytearray(0x100)
    h[0:4] = b"MCPB"; put(h, 4, "HH", 1, 0); put(h, 8, "II", 0x100, TOTAL)
    put(h, 0x10, "I", 0x5EED1234)
    put(h, 0x14, "I", 0b00001101)          # ready, frame_capable, files_ok
    put(h, 0x18, "IIIIII", 250, 123456, 480, 0, 9600, 2100)
    put(h, 0x30, "I", 1440)
    put(h, 0x34, "III", 0xA1B2C3D4, 7, 0)
    put(h, 0x40, "IIII", 1, 0, 2, 0)
    put(h, 0x50, "I", 120000)
    put(h, 0x54, "IIII", 400, 400, 1200, 1200)
    put(h, 0x64, "III", 1, 0, 3100)
    put(h, 0x70, "III", 1800, 900, 110000)
    put(h, 0x7C, "I", 0)
    bid = b"0123456789ab+probe"; h[0x80:0x80 + len(bid)] = bid
    h[0xC0:0xC8] = b"0MCPTEST"
    put(h, 0xC8, "IIIIIIII", H_COUNTERS_OFF, 0x800, H_PUB_OFF, 0x920, LOG_OFF, LOG_BYTES, FRAME_OFF, FRAME_BYTES)
    put(h, 0xE8, "I", 1000)
    return bytes(h)
def counters():
    c = bytearray(0x800)
    put(c, 0, "II", 2, 1); put(c, 8, "Q", 7380); put(c, 0x10, "III", 16650, 49900, 0)
    put(c, 0x1C, "7I", 0, 7300, 60, 12, 6, 1, 1)
    for i, (n, v) in enumerate([(b"frames", 7380), (b"edges", 1234)]):
        o = 0x40 + 24 * i; c[o:o + len(n)] = n; put(c, o + 16, "Q", v)
    n = b"render"; c[0x340:0x340 + len(n)] = n; put(c, 0x340 + 16, "QII", 0x00000001_23456789, 7380, 16000)
    return bytes(c)
def pub(hd, ct):
    p = bytearray(0x920); put(p, 0, "II", 42, 123400); p[0x10:0x110] = hd; p[0x110:0x910] = ct; put(p, 0x910, "I", 42)
    return bytes(p)
def mic_file(rate, data):
    return struct.pack("<4sIIIII8x", b"MCPF", 1, 1, rate, len(data), zlib.crc32(data)) + data


def cam_header():
    """The header of a 400x240 RGB565 picture that is 0xF800 everywhere."""
    data = struct.pack("<H", 0xF800) * (400 * 240)
    return struct.pack("<4sIIIII8x", b"MCPF", 1, 2, 400 | 240 << 16, len(data), zlib.crc32(data))


def request(cmd, nonce, sess, seq, arg, screen=0, eye=0):
    r = bytearray(64); r[0:4] = b"MCPQ"; put(r, 4, "BBBB", 1, cmd, screen, eye); put(r, 8, "IIII", nonce, sess, seq, arg)
    put(r, 0x3C, "I", zlib.crc32(bytes(r[:0x3C])) & 0xFFFFFFFF); return bytes(r)
def response(cmd, result, nonce, sess, seq, payload, app_ms):
    r = bytearray(32); r[0:4] = b"MCPR"; put(r, 4, "BBH", 1, cmd, result)
    put(r, 8, "IIIIII", nonce, sess, seq, len(payload), zlib.crc32(payload) & 0xFFFFFFFF, app_ms); return bytes(r) + payload
def marker(req, sess, seq, exp):
    return f"go-{sess:08x}-{seq:08x}-{exp:08x}-{struct.unpack_from('<I', req, 0x3C)[0]:08x}\n".encode()

# 4.6 frame section: header (32) + pixels. The pixel patterns are plain functions of the byte index so every side can rebuild them.
def frame_header(copy_seq, sess, req_seq, screen, eye, fmt, w, h, layout, pixel_bytes, app_frame):
    return struct.pack("<IIIBBHHHHHII", copy_seq, sess, req_seq, screen, eye, fmt, w, h, layout, 0, pixel_bytes, app_frame)
def pattern_rig(n):
    """The pixels the C test rig's capture getter returns: byte i = (7 i + 3) mod 256 (tests/rig.c)."""
    return bytes((7 * i + 3) & 0xFF for i in range(n))
def pattern_row(n):
    """The row-major RGBA8 golden's pixels: byte i = (11 i + 1) mod 256."""
    return bytes((11 * i + 1) & 0xFF for i in range(n))

NONCE, SESS = 0x5EED1234, 0xA1B2C3D4
hd, ct = header(), counters()
hello = request(0, 0, SESS, 1, 0)
hush = request(3, NONCE, SESS, 2, 30)
# a bottom frame, RGB565, GSP layout, as the core produces it: the first stable copy (copy_seq 2) of the render thread's second frame end
FRAME_GSP = frame_header(2, SESS, 2, 1, 0, 2, 320, 240, 0, 320 * 240 * 2, 2) + pattern_rig(320 * 240 * 2)
# a bottom frame, RGBA8, ROW-MAJOR layout: the probe's core never writes layout 1 (it always copies the getter's buffer as it is), so this
# one is read by the decoders only: it checks the row-major path and the memory order A,B,G,R of RGBA8 against the C header struct
FRAME_ROW = frame_header(4, SESS, 5, 1, 0, 0, 320, 240, 1, 320 * 240 * 4, 9000) + pattern_row(320 * 240 * 4)
# TOO_BIG for a top 400 x 240 RGB565 frame (192 000 bytes) in a 153 600-byte section: the answer file is the response header and the
# 32-byte frame header built outside the section (even seq, here 0 because no frame was ever copied); pixel_bytes is the size needed
TOO_BIG_HDR = frame_header(0, SESS, 2, 0, 0, 2, 400, 240, 0, 400 * 240 * 2, 2)
# ABI 1.4 sound tap (SOUND-WIFI-PLAN 3.3-3.5): one chunk (a 64-byte header, 8 mono frames) and the start answer's 28-byte payload
def snd_chunk():
    payload = struct.pack("<8h", 0, 1000, -1000, 32767, -32768, 1, -1, 4660)
    h = bytearray(64); h[0:4] = b"MCPA"; put(h, 4, "HH", 1, 64); put(h, 8, "II", 3, 0x45)
    put(h, 0x10, "IHH", 16364, 1, 16); put(h, 0x18, "II", 8, 320); put(h, 0x20, "QQ", 0x0000000100000010, 0x0123456789ABCDEF)
    put(h, 0x30, "II", 0xFFFFFFFF, 7); put(h, 0x38, "I", zlib.crc32(payload) & 0xFFFFFFFF)
    put(h, 0x3C, "I", zlib.crc32(bytes(h[:0x3C])) & 0xFFFFFFFF)
    return bytes(h) + payload
def snd_answer():
    return struct.pack("<IIHHIIQ", 0, 16364, 1, 0, 32728, 16, 0x0000001122334455)
files = {
    "snd-chunk-v1.hex": snd_chunk(), "snd-answer-v1.hex": snd_answer(),
    "header.hex": hd, "counters.hex": ct, "pub.hex": pub(hd, ct),
    "request-hello.hex": hello, "request-hush.hex": hush,
    "request-sense.hex": request(14, NONCE, SESS, 4, 2 | 2 << 2 | 10 << 8),  # 1.5: lid closed with sleep for 10 s, headset in
    "request-feed.hex": request(15, NONCE, SESS, 5, 1 << 30 | 40),  # 1.6: the microphone, a 40-byte file
    "feed-mic.hex": mic_file(16364, struct.pack("<4h", 0, 1000, -1000, 32767)),  # 1.6: that file
    "request-feed-cam.hex": request(15, NONCE, SESS, 6, 2 << 30 | 192032),  # 1.7: the camera, a picture file
    "feed-cam-header.hex": cam_header(),  # 1.7: that file's header
    "marker-names.hex": marker(hello, SESS, 1, 0) + marker(hush, SESS, 2, 0x0001E3A0),
    "response-hush.hex": response(3, 5, NONCE, SESS, 2, struct.pack("<II", 123456 + 30000, 0), 123460),
    "response-reset.hex": response(4, 0, NONCE, SESS, 3, struct.pack("<I", 1), 123900),
    "frame-gsp-rgb565.hex": FRAME_GSP, "frame-row-rgba8.hex": FRAME_ROW,
    "response-too-big.hex": response(2, 3, NONCE, SESS, 2, TOO_BIG_HDR, 5004),
}
for name, data in files.items():
    (out / name).write_bytes(xxd(data))
    back = unxxd((out / name).read_bytes())
    assert back == data, name
    print(name, len(data))
