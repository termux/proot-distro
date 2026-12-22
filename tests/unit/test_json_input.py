# json_input.parse_json(): json.loads() with ValueError as its only answer
# to a document that cannot be used.

import io
import json

import pytest

from proot_distro.json_input import MAX_NESTING, parse_json


@pytest.mark.parametrize("text, value", [
    ("5", 5), ("null", None), ("[]", []), (b'{"a": [1, {"b": "c"}]}',
                                           {"a": [1, {"b": "c"}]}),
])
def test_ordinary_json_is_parsed(text, value):
    assert parse_json(text) == value


@pytest.mark.parametrize("text", ["", "{", b"\xff\xfe", "[1,]", "nope"])
def test_what_is_not_json_is_a_value_error(text):
    with pytest.raises(ValueError):
        parse_json(text)


@pytest.mark.parametrize("opening, closing", [
    ("[", "]"), ('{"a":', "}"), ('[{"a":', "}]"),
])
def test_the_nesting_limit_is_the_same_for_arrays_and_objects(
        opening, closing):
    pairs = MAX_NESTING // (opening.count("[") + opening.count("{"))
    at_limit = opening * pairs + "1" + closing * pairs
    assert parse_json(at_limit) == json.loads(at_limit)
    with pytest.raises(ValueError, match="nested too deeply"):
        parse_json(f"[{at_limit}]")


@pytest.mark.parametrize("depth", [990, 3000, 50000, 1000000])
def test_no_depth_raises_anything_else(depth):
    with pytest.raises(ValueError, match="nested too deeply"):
        parse_json("[" * depth + "]" * depth)
    with pytest.raises(ValueError):
        parse_json("[" * depth)


def test_what_is_parsed_can_be_written_back():
    text = "[" * MAX_NESTING + "]" * MAX_NESTING
    out = io.StringIO()
    json.dump(parse_json(text), out, indent=2)
    assert json.loads(out.getvalue()) == json.loads(text)


def test_a_wide_document_is_not_a_deep_one():
    assert len(parse_json(json.dumps([[n] for n in range(200000)]))) == 200000
