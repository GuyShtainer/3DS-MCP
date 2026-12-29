"""The shared picture file of an emulated console (EMU-PLAN section 10), the numbers of rosalina-mcp/host/screenfile.h.

Every name here is the header's define without its ``SF_`` prefix; a test compares the two. Little-endian, zero at the
start; 32-bit fields unless the name is TITLE or FRAME (64-bit). The shown buffer is the lowest bit of the sequence
number, and 0 means no picture yet.
"""

FILE_BYTES = 2621440
MAGIC = b"EMU1"
VERSION = 1

OFF_MAGIC = 0
OFF_VERSION = 4
OFF_SEQ = 8
OFF_HEARTBEAT = 12
OFF_STATE = 16
OFF_MODEL = 20
OFF_TITLE = 24
OFF_FRAME = 32
OFF_PACKETS = 40
OFF_RIGHT_EYE = 44

STATE_STARTING = 0
STATE_RUNNING = 1
STATE_ENDED = 2
STATE_CRASHED = 3
STATE_LID_CLOSED = 4
STATE_FROZEN = 5

MODEL_NEW = 0
MODEL_OLD = 1

OFF_BUF0 = 16384
OFF_BUF1 = 1097728

BUF_TOP = 0
BUF_BOTTOM = 384000
BUF_RIGHT = 691200
BUF_BYTES = 1075200

TOP_W = 400
BOTTOM_W = 320
H = 240
BPP = 4

HEARTBEAT_MS = 1000
