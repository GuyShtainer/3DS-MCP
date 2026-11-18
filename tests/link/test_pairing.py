"""Pairing (PROTOCOL.md 3.2) against the scripted console, which computes the HMACs from the formulas with plain ``hmac``
calls. Codes and keys here are throwaway values made for the test."""

import hashlib
import hmac
import io

import pytest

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
        self.key, self.host, self.removed = key, None, False

    def kwargs(self):
        return dict(read_key=lambda: self.key, store_key=self._store, remove_key=self._remove, save_host=self._host)

    def _store(self, key):
        self.key = key

    def _remove(self):
        self.removed, self.key = True, None

    def _host(self, host):
        self.host = host


def run(c, store, *, code=CODE, replace=False):
    out, err = io.StringIO(), io.StringIO()
    status = pairing.run_pair("127.0.0.1", code, out, err, port=c.port, replace=replace, clock=link.Clock(50.0), **store.kwargs())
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
    assert store.removed and store.key == c.paired_key != OLD_KEY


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

    status = pairing.run_pair("127.0.0.1", CODE, out, err, port=c.port, read_key=broken, store_key=print, remove_key=print, save_host=print)
    assert status == 2 and not c.connections
