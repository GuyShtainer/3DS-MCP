"""The `pair` sub-command's shape (the pairing itself is in test_pairing.py)."""

from threeds_mcp import cli


def test_pair_parses_host_code_and_replace():
    parser = cli._build_parser()
    args = parser.parse_args(["pair", "192.0.2.5", "ABCD2345", "--replace"])
    assert (args.command, args.pair_host, args.pair_code, args.replace) == ("pair", "192.0.2.5", "ABCD2345", True)
    assert parser.parse_args(["pair", "192.0.2.5"]).pair_code is None


def test_pair_rejects_a_bad_host(capsys):
    assert cli.main(["pair", "not a host", "ABCD2345"]) != 0
