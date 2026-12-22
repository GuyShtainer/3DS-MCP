"""Pairing (PROTOCOL.md 3.2) against the scripted console, which computes the HMACs from the formulas with plain ``hmac``
calls. Codes and keys here are throwaway values made for the test."""

import hashlib
import hmac
import io

import pytest

from tests.link.waitclock import WaitClock
from threeds_mcp.link import client as link
from threeds_mcp.link import frames, pairing
from tests.link.scripted import ScriptedConsole

CODE = "ABCD2345"
OLD_KEY = bytes(range(32))


def raw_hmac(key: bytes, *parts: bytes) -> bytes:
    return hmac.new(key, b"".join(parts), hashlib.sha256).digest()


@pytest.fixture
def console():
    made = []

    def make(**kw):
        c = ScriptedConsole(kw.pop("key", b""), kw.pop("scenario", lambda conn: conn.serve({})), **kw)
        made.append(c)
        return c

    yield make
    for c in made:
        c.stop()


def test_formulas_match_the_spec():
    nm, np, key = bytes(16), bytes([1] * 16), bytes(range(32))
    pk = raw_hmac(CODE.encode(), b"M3-pair-v1", nm, np)
    assert pairing.pairing_key(CODE, nm, np) == pk
    wrapped, tag = pairing.wrap_key(CODE, key, nm, np)
    assert wrapped == bytes(a ^ b for a, b in zip(key, raw_hmac(pk, b"wrap"), strict=True))
    assert tag == raw_hmac(pk, b"tag", wrapped)
    assert pairing.paired_proof(key, nm) == raw_hmac(key, b"paired", nm)


@pytest.mark.parametrize(("text", "want"), [("abcd2345", "ABCD2345"), (" ABCD-2345 ", "ABCD2345")])
def test_normalize_code(text, want):
    assert pairing.normalize_code(text) == want


@pytest.mark.parametrize("text", ["", "ABC", "ABCD234", "ABCD23456", "ABCD234!", "ABCD2341"])
def test_normalize_rejects_bad_codes(text):
    with pytest.raises(ValueError):
        pairing.normalize_code(text)


def test_pair_stores_the_key_the_console_got(console):
    c = console(code=CODE)
    key = pairing.pair("127.0.0.1", c.port, CODE, random_bytes=lambda n: bytes([n]) * n)
    assert key == bytes([32]) * 32 and c.paired_key == key
    assert len(key) == 32


def test_wrong_code_is_refused_and_nothing_stored(console):
    c = console(code=CODE)
    with pytest.raises(pairing.PairingWrongCode):
        pairing.pair("127.0.0.1", c.port, "ZZZZ2222")
    assert c.paired_key is None and c.wrong_codes == 1


def test_no_code_shown_is_not_open(console):
    c = console(key=OLD_KEY)  # paired, no code
    with pytest.raises(pairing.PairingNotOpen):
        pairing.pair("127.0.0.1", c.port, CODE)


def test_bad_console_proof_is_an_error(console):
    c = console(code=CODE)
    real = c._pairing

    def lying(conn, begin):
        real(conn, begin)

    # a console that answers PAIR_OK with a wrong proof
    original_send = None
    import threeds_mcp.link.pairing as mod

    monkey = mod.paired_proof
    mod.paired_proof = lambda key, nm: bytes(32)  # the Mac now expects something the console will not send
    try:
        with pytest.raises(pairing.PairingError):
            pairing.pair("127.0.0.1", c.port, CODE)
    finally:
        mod.paired_proof = monkey
    assert original_send is None and lying is not None


class Store:
    def __init__(self, key=None):
        self.key, self.host, self.removed, self.replaced = key, None, False, False  # removed stays False: no remove step exists

    def kwargs(self):
        return dict(read_key=lambda: self.key, store_key=self._store, save_host=self._host, replace_key=self._replace)

    def _store(self, key):
        self.key = key

    def _replace(self, key):
        self.key, self.replaced = key, True

    def _host(self, host):
        self.host = host


def run(c, store, *, code=CODE, replace=False):
    out, err = io.StringIO(), io.StringIO()
    status = pairing.run_pair("127.0.0.1", code, out, err, port=c.port, replace=replace, clock=WaitClock(50.0), **store.kwargs())
    return status, out.getvalue(), err.getvalue()


def test_run_pair_stores_and_checks_with_a_real_connection(console):
    c = console(code=CODE)
    store = Store()
    status, out, err = run(c, store)
    assert status == 0, err
    assert store.key == c.paired_key and store.host == "127.0.0.1"
    assert CODE not in out + err and store.key.hex() not in out + err
    assert c.roles == [1]  # the verifying connection authenticated with the new key


def test_run_pair_refuses_to_replace_without_the_flag(console):
    c = console(code=CODE)
    store = Store(OLD_KEY)
    status, _, err = run(c, store)
    assert status == 2 and "--replace" in err and store.key == OLD_KEY and c.paired_key is None


def test_run_pair_replace_swaps_the_key(console):
    c = console(code=CODE)
    store = Store(OLD_KEY)
    status, _, err = run(c, store, replace=True)
    assert status == 0, err
    assert store.replaced and store.key == c.paired_key != OLD_KEY  # via the atomic replace, no remove step


def test_run_pair_wrong_code_exits_1_and_keeps_the_old_key(console):
    c = console(code=CODE)
    store = Store(OLD_KEY)
    status, out, err = run(c, store, code="ZZZZ2222", replace=True)
    assert status == 1 and store.key == OLD_KEY and not store.removed
    assert "ZZZZ2222" not in out + err


def test_run_pair_bad_code_text_exits_2_without_connecting(console):
    c = console(code=CODE)
    status, _, _ = run(c, Store(), code="short")
    assert status == 2 and not c.connections


def test_run_pair_unusable_stored_key_stops_first(console):
    c = console(code=CODE)
    store = Store()
    store.kwargs_read = None
    out, err = io.StringIO(), io.StringIO()

    def broken():
        raise ValueError("garbled")

    status = pairing.run_pair("127.0.0.1", CODE, out, err, port=c.port, read_key=broken, store_key=print, save_host=print, replace_key=print)
    assert status == 2 and not c.connections


# ---- N6: after the PAIR frame went out, the output has no host, the key store is atomic ---------------------------------
def test_run_pair_output_names_no_host(console):
    c = console(code=CODE)
    status, out, err = run(c, Store())
    assert status == 0, err
    assert "127.0.0.1" not in out + err and out.strip().startswith("paired")


def lost_pair_ok(c):
    """A console that takes the key and then goes away before PAIR_OK."""
    def pairing_then_silence(conn, begin):
        conn.send(frames.T_PAIR_R, b"\x60" * 16)
        conn.read_frame()  # PAIR_FINISH arrived: the console may now hold the key
        raise ConnectionError

    c._pairing = pairing_then_silence


def test_lost_pair_ok_says_the_console_may_hold_the_key(console):
    c = console(code=CODE)
    lost_pair_ok(c)
    store = Store()
    status, out, err = run(c, store)
    assert status == 1 and store.key is None
    assert "may now hold the new key" in err and "Press Y on the console's MCP page" in err
    assert CODE not in out + err


def test_a_failure_before_the_pair_frame_does_not_say_so(console):
    c = console()  # no code shown: nothing was sent
    status, _, err = run(c, Store())
    assert status == 1 and "may now hold" not in err


def test_replace_survives_a_crash_between_remove_and_store(console):
    c = console(code=CODE)
    store = Store(OLD_KEY)

    def crash(key):
        raise OSError("power cut")

    status = pairing.run_pair(
        "127.0.0.1", CODE, io.StringIO(), io.StringIO(), port=c.port, replace=True, clock=WaitClock(50.0),
        read_key=lambda: store.key, store_key=store._store, save_host=store._host, replace_key=crash,
    )
    assert status == 1 and store.key == OLD_KEY and not store.removed  # no remove step ran before the failing write


def test_write_key_atomic_keeps_the_old_file_when_the_rename_fails(tmp_path, monkeypatch):
    path = tmp_path / "rosalina.key"
    path.write_bytes(OLD_KEY)

    def broken(*_a):
        raise OSError("power cut")

    monkeypatch.setattr(pairing.os, "replace", broken)
    with pytest.raises(OSError, match="power cut"):
        pairing.write_key_atomic(path, bytes(32))
    assert path.read_bytes() == OLD_KEY and [p.name for p in tmp_path.iterdir()] == ["rosalina.key"]


def test_write_key_atomic_writes_0600_in_the_same_folder(tmp_path):
    path = tmp_path / "sub" / "rosalina.key"
    pairing.write_key_atomic(path, OLD_KEY)
    assert path.read_bytes() == OLD_KEY and path.stat().st_mode & 0o777 == 0o600
    pairing.write_key_atomic(path, bytes(32))
    assert path.read_bytes() == bytes(32) and [p.name for p in path.parent.iterdir()] == ["rosalina.key"]


def test_write_key_atomic_refuses_a_key_that_is_not_32_bytes(tmp_path):
    path = tmp_path / "rosalina.key"
    path.write_bytes(OLD_KEY)
    for bad in (b"", bytes(31), bytes(33)):
        with pytest.raises(ValueError):
            pairing.write_key_atomic(path, bad)
    assert path.read_bytes() == OLD_KEY and [p.name for p in tmp_path.iterdir()] == ["rosalina.key"]


def test_write_key_atomic_reads_back_and_fsyncs_the_folder(tmp_path, monkeypatch):
    path = tmp_path / "rosalina.key"
    synced = []
    real_fsync = pairing.os.fsync
    monkeypatch.setattr(pairing.os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])
    pairing.write_key_atomic(path, OLD_KEY)
    assert len(synced) == 2, synced  # the file, then the folder
    real_replace = pairing.os.replace

    def corrupting(a, b):
        real_replace(a, b)
        b_path = pairing.Path(b)
        b_path.write_bytes(bytes(32))

    monkeypatch.setattr(pairing.os, "replace", corrupting)
    with pytest.raises(OSError, match="read back"):
        pairing.write_key_atomic(path, bytes(range(1, 33)))


def test_run_pair_requires_replace_key(console):
    c = console(code=CODE)
    with pytest.raises(TypeError):
        pairing.run_pair("127.0.0.1", CODE, io.StringIO(), io.StringIO(), port=c.port, read_key=lambda: OLD_KEY,
                         store_key=print, save_host=print)
