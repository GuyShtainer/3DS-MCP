"""Fix round, group P (as-built review M1b-M1s3): N7, N8, N9, N10 and the Mac half of S8, with the scripted console."""

import pytest

from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.convert import to_pixels
from tests.link.scripted import ScriptedConsole
from tests.link.test_frames import vector

KEY = bytes(range(70, 102))


@pytest.fixture
def console():
    made = []

    def make(scenario, **kw):
        c = ScriptedConsole(KEY, scenario, **kw)
        made.append(c)
        return c

    yield make
    for c in made:
        c.stop()


def header_bytes(screen=0, lines=400):
    return frames.encode_image_header(frames.ImageHeader(screen, 2, 240, lines, 480, 0, lines * 480, 1))


def client_for(c, **kw):
    return link.LinkClient("127.0.0.1", c.port, KEY, io_timeout=3.0, **kw)


def test_n7_malformed_err_mid_body_is_a_protocol_error(console):
    def scenario(conn):
        conn.read_frame()
        conn.ok(header_bytes())
        conn.send(frames.T_ERR, b"12345")  # a 5-byte ERR where a DATA frame belongs

    with client_for(console(scenario)) as client, pytest.raises(link.LinkProtocolError):
        client.shot(frames.SCREEN_TOP)


def test_n7_malformed_err_in_place_of_end(console):
    def scenario(conn):
        conn.read_frame()
        conn.ok(header_bytes())
        for _ in range(400 * 480 // 16384 + 1):
            conn.send(frames.T_DATA, bytes(min(16384, 400 * 480)))
            break
        conn.send(frames.T_ERR, b"12345")

    with client_for(console(scenario)) as client, pytest.raises((link.LinkProtocolError, link.ConsoleError)):
        client.shot(frames.SCREEN_TOP)


def test_n8_wrong_frame_after_auth_is_a_protocol_error_not_a_bad_key(console):
    c = console(lambda conn: None)
    original = c._run

    def run(conn):  # answer AUTH with a PONG-like OK instead of AUTH_R
        try:
            conn.read_frame()
            c._hello(conn)
            conn.read_frame()
            conn.send(frames.T_OK, b"")
        except (OSError, ConnectionError, frames.FrameError):
            pass

    c._run = run
    assert original is not None
    with pytest.raises(link.LinkProtocolError):
        client_for(c).connect()


def test_n8_wrong_proof_is_a_bad_key(console):
    c = console(lambda conn: None)
    other = ScriptedConsole(bytes(32), None)
    try:
        # a console with another key answers a proof that the client's key cannot verify
        with pytest.raises(link.LinkBadKey):
            link.LinkClient("127.0.0.1", other.port, KEY, io_timeout=3.0).connect()
    finally:
        other.stop()
    assert c is not None


def test_n8_busy_at_auth_says_connection_refused_not_shot(console):
    c = console(lambda conn: conn.serve({}), busy_auths=1)
    with pytest.raises(link.ConsoleError) as info:
        client_for(c).connect()
    assert info.value.phase == "connect" and info.value.name == "BUSY"
    assert "connection refused" in str(info.value)


def test_s8_detail_is_not_in_the_text():
    exc = link.ConsoleError(int(frames.ErrorCode.RUNNING_TITLE), 0x12345678)
    assert "12345678" not in str(exc) and exc.detail == 0x12345678 and exc.phase == "command"


def test_n9_missing_raw_shot_capability_is_unsupported(console):
    c = console(lambda conn: conn.serve({}))
    original = c._hello

    def hello(conn):
        flags = 1
        conn.send(frames.T_HELLO_R, frames.encode_hello_r(frames.HelloR(3, 1, 13, 4, b"\0" * 4, flags, 1, bytes(range(0x40, 0x50)))))

    c._hello = hello
    assert original is not None
    with client_for(c) as client, pytest.raises(link.LinkUnsupported):
        client.connect()
        client.shot(frames.SCREEN_TOP)


def test_n9_wrong_version_is_unsupported(console):
    c = console(lambda conn: conn.serve({}))

    def hello(conn):
        conn.send(frames.T_HELLO_R, frames.encode_hello_r(frames.HelloR(2, 1, 13, 4, b"\0" * 4, 1, 3, bytes(range(0x40, 0x50)))))

    c._hello = hello
    with client_for(c) as client, pytest.raises(link.LinkUnsupported):
        client.connect()
        client.shot(frames.SCREEN_TOP)


def test_n9_missing_asked_screen_is_a_protocol_error(console):
    def scenario(conn):
        conn.read_frame()
        conn.ok(header_bytes(screen=0))  # both were asked for, only the top comes back

    with client_for(console(scenario)) as client, pytest.raises(link.LinkProtocolError):
        client.shot(frames.SCREEN_TOP | frames.SCREEN_BOTTOM)


def test_n10_rotation_against_a_hand_written_vector():
    raw = vector("rotation_2x3")
    stored, expected = raw[:18], raw[18:]
    header = frames.ImageHeader(0, 1, 3, 2, 9, 0, 18, 0)  # 3 rows high, 2 columns, BGR8, stride 3 pixels
    pic = to_pixels(header, stored)
    assert (pic.width, pic.height) == (2, 3) and pic.rgb == expected
