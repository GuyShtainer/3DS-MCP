"""seeded random TOML against the recipe parser. Whatever the text, only ``RecipeError`` comes out, and a key the
format does not know is never accepted."""

from __future__ import annotations

import random

import pytest

from tests.recipe_rf_support import MINI, SMOKE, flags_of, make_manifest, make_specs, sdk_validator
from threeds_mcp.recipes.plan import plan
from threeds_mcp.recipes.schema import RecipeError, parse_recipe

SEED = 20261102
VALUES = [
    "0", "1", "-1", "2147483648", "18446744073709551616", "1.5", "nan", "inf", "-inf", "true", "false", '""', '"x"', '"a b"',
    '"' + "x" * 300 + '"', '"caf\\u00e9"', '"sdmc:/3ds-mcp/testapp/edges.csv"', '"all"', '"fbi"', '"nsa"', '"mark"', '"file"',
    "[]", "[1, 2]", '["A"]', '["A", "B", "C", "D", "E", "F", "G", "H", "I"]', "[0, 0, 400, 240]", "{}", '{ input = "cia" }',
    '{ op = "==", value = 1 }', '{ contains = "x" }', '{ csv_count = { where = { a = "b" }, op = "==", value = 1 } }',
    "[{ ms = 100 }]", "1979-05-27", "1979-05-27T07:32:00Z", "0x10", "1e400", '"\\u0000"',
]
EXTRA_VALUES = ["1", '"x"', "true", "[1]"]
UNKNOWN = ["surprise", "Do", "tool", "args", "script", "eval", "include", "timeout_s", "retries", "format2", "__proto__", ""]


def lines_of(text: str) -> list[str]:
    return text.strip("\n").split("\n")


def attempt(name: str, text: str) -> bool:
    """True when the text parsed. Anything but a RecipeError fails the test."""
    try:
        parse_recipe(name, text.encode("utf-8", "surrogatepass"))
    except RecipeError as exc:
        assert exc.code == "invalid" and isinstance(exc.text, str) and exc.text
        return False
    return True


def mutate_value(rng: random.Random, text: str) -> str:
    out = lines_of(text)
    candidates = [i for i, line in enumerate(out) if " = " in line and not line.startswith("[")]
    for index in rng.sample(candidates, k=min(len(candidates), rng.randint(1, 3))):
        key = out[index].split(" = ", 1)[0]
        out[index] = f"{key} = {rng.choice(VALUES)}"
    return "\n".join(out) + "\n"


def mutate_text(rng: random.Random, text: str) -> str:
    chars = list(text)
    for _ in range(rng.randint(1, 6)):
        if not chars:
            break
        at = rng.randrange(len(chars))
        action = rng.choice("dirs")
        if action == "d":
            del chars[at]
        elif action == "i":
            chars.insert(at, rng.choice('=[]{}",.\n #\\0aZé'))
        elif action == "r":
            chars[at] = rng.choice('=[]{}",.\n #\\0aZé')
        else:
            other = rng.randrange(len(chars))
            chars[at], chars[other] = chars[other], chars[at]
    return "".join(chars)


def mutate_lines(rng: random.Random, text: str) -> str:
    out = lines_of(text)
    for _ in range(rng.randint(1, 4)):
        action = rng.choice("dupsw")
        if action == "d" and len(out) > 1:
            del out[rng.randrange(len(out))]
        elif action == "u":
            out.insert(rng.randrange(len(out) + 1), rng.choice(out))
        else:
            a, b = rng.randrange(len(out)), rng.randrange(len(out))
            out[a], out[b] = out[b], out[a]
    return "\n".join(out) + "\n"


@pytest.mark.parametrize("base,name", [(MINI, "mini"), (SMOKE, "smoke")])
def test_random_mutations_only_ever_raise_recipe_error(base, name):
    rng = random.Random(SEED)
    parsed = refused = 0
    for _ in range(1500):
        text = rng.choice([mutate_value, mutate_text, mutate_lines])(rng, base)
        if attempt(name, text):
            parsed += 1
        else:
            refused += 1
    assert refused > 100  # the mutations bite
    assert parsed >= 0


def test_a_parsed_mutation_still_plans_or_raises_recipe_error():
    rng = random.Random(SEED + 1)
    specs = make_specs()
    names = {n for n, s in specs.items() if all(flags_of("gdb_attach", "probe_files", "vrun_titles")(f) for f in s.required_flags)}
    validate = sdk_validator()
    flags = flags_of("gdb_attach", "probe_files", "vrun_titles")
    planned = 0
    for _ in range(600):
        text = mutate_value(rng, MINI)
        try:
            recipe = parse_recipe("mini", text.encode())
            plan(recipe, make_manifest(), specs, names, validate, flags, {})
            planned += 1
        except RecipeError:
            pass
    assert planned > 0


@pytest.mark.parametrize("base,name", [(MINI, "mini"), (SMOKE, "smoke")])
def test_an_unknown_key_is_never_accepted_anywhere(base, name):
    rng = random.Random(SEED + 2)
    assert attempt(name, base)
    out = lines_of(base)
    # a table header line is a place a key can be added right after
    headers = [i for i, line in enumerate(out) if line.startswith("[")]
    assert headers
    for _ in range(400):
        text = list(out)
        spot = rng.choice(headers) + 1
        text.insert(spot, f"{rng.choice(UNKNOWN) or 'x'}{rng.randint(0, 9)} = {rng.choice(EXTRA_VALUES)}")
        assert not attempt(name, "\n".join(text) + "\n"), text[spot]
    # and at the top of the file, before any table
    for key in UNKNOWN:
        key = key or "x"
        assert not attempt(name, f"{key}0 = 1\n" + base)


def test_a_random_step_table_with_an_extra_key_is_refused_for_every_type():
    from threeds_mcp.recipes.steps import STEP_TYPES

    for do, kind in STEP_TYPES.items():
        if kind.open_keys:  # an unbuilt kind takes its keys unchecked: the plan answers HIDDEN first (D21)
            continue
        text = MINI + f'[[step]]\ndo = "{do}"\nsurprise = 1\n'
        with pytest.raises(RecipeError):
            parse_recipe("mini", text.encode())


def test_random_bytes_never_escape_as_another_exception():
    rng = random.Random(SEED + 3)
    for _ in range(300):
        blob = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 200)))
        with pytest.raises(RecipeError):
            parse_recipe("mini", blob)
