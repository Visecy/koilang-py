import io
from typing import Any

import pytest

from koilang import (
    AstCommand,
    Command,
    KoiParseError,
    LineCol,
    Runtime,
    SourceLocation,
    Span,
    Writer,
)
from koilang.core import Parser
from koilang.runtime import KoiRuntimeCommandNotFoundError, call_stack, current_ast


def test_command_preserves_bool_values_distinct_from_int() -> None:
    cmd = Command(
        "flag",
        [
            True,
            False,
            1,
            0,
            ("enabled", True),
            ("flags", [True, False, 1]),
            ("meta", {"ok": True, "count": 1}),
        ],
    )

    assert cmd.args == [True, False, 1, 0]
    assert type(cmd.args[0]) is bool
    assert type(cmd.args[1]) is bool
    assert type(cmd.args[2]) is int
    assert type(cmd.args[3]) is int

    assert cmd.kwargs["enabled"] is True
    assert type(cmd.kwargs["enabled"]) is bool

    flags = cmd.kwargs["flags"]
    assert flags == [True, False, 1]
    assert [type(x) for x in flags] == [bool, bool, int]

    meta = cmd.kwargs["meta"]
    assert meta == {"ok": True, "count": 1}
    assert type(meta["ok"]) is bool
    assert type(meta["count"]) is int


def test_writer_and_runtime_bool_round_trip() -> None:
    buf = io.StringIO()
    with Writer(buf) as w:
        w.do_toggle(True, False, active=True)
        output = buf.getvalue()

    assert "true" in output and "false" in output

    received: list[tuple[Any, Any, Any]] = []

    class FlagEnv:
        def do_toggle(self, a: Any, b: Any, active: Any = None) -> None:
            received.append((a, b, active))

    rt = Runtime()
    rt.env_enter(FlagEnv())
    rt.execute_str(output)

    assert received == [(True, False, True)]
    assert all(type(v) is bool for v in received[0])


def test_execute_str_basic_name_and_entry() -> None:
    events: list[str] = []

    class Env:
        def do_label(self, name: str) -> None:
            events.append(f"label:{name}")

        def do_log(self, msg: str) -> None:
            top = call_stack()[-1]
            events.append(f"{top.display_name}@{top.position}:{msg}")

    rt = Runtime(
        cache_enabled=True,
        label_extractor=lambda c: c.args[0] if c.name == "label" and c.args else None,
    )
    rt.env_enter(Env())

    script = '#log "first"\n#label "target"\n#log "second"\n'
    rt.execute_str(script, name="inline.koi")
    assert events == [
        "inline.koi@0:first",
        "label:target",
        "inline.koi@2:second",
    ]

    events.clear()
    rt.execute_str(script, name="inline.koi", label="target")
    assert events == [
        "label:target",
        "inline.koi@2:second",
    ]

    with pytest.raises(KoiRuntimeCommandNotFoundError) as exc_info:
        rt.execute_str("#missing_cmd\n", name="broken.koi")
    assert exc_info.value.call_stack[0].display_name == "broken.koi"


def test_lifecycle_start_fifo_and_end_lifo_order() -> None:
    order: list[str] = []

    class NamedEnv:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        def at_start(self) -> None:
            order.append(f"start:{self.tag}")

        def at_end(self) -> None:
            order.append(f"end:{self.tag}")

        def do_noop(self) -> None:
            order.append(f"noop:{self.tag}")

    rt = Runtime()
    rt.env_enter(NamedEnv("outer"))
    rt.env_enter(NamedEnv("inner"))

    rt.execute_str("#noop\n")

    assert order == [
        "start:outer",
        "start:inner",
        "noop:inner",
        "end:inner",
        "end:outer",
    ]


def test_parser_next_ast_spans_and_locations() -> None:
    src = '#greet "你好" age(20)\n#draw \\\n  pos(x: 1, y: 2)\n'
    stream = io.StringIO(src)
    stream.name = "scene.koi"  # type: ignore[attr-defined]
    parser = Parser(stream)

    a1 = parser.next_ast()
    assert isinstance(a1, AstCommand)
    assert a1.name == "greet"
    assert a1.location.filename == "scene.koi"
    assert a1.location.lineno == 1
    assert a1.location.column == 1
    assert a1.command == Command("greet", ["你好", ("age", 20)])

    arg0_span = a1.arg_span(0)
    assert arg0_span is not None
    assert src.encode("utf-8")[arg0_span.start : arg0_span.end].decode("utf-8") == '"你好"'

    kw_span = a1.kwarg_span("age")
    assert kw_span is not None
    assert src.encode("utf-8")[kw_span.start : kw_span.end].decode("utf-8") == "age(20)"
    kw_loc = a1.location_of(kw_span)
    assert isinstance(kw_loc, SourceLocation)
    assert kw_loc.start == LineCol(1, 13)

    a2 = parser.next_ast()
    assert a2 is not None
    assert a2.name == "draw"
    assert a2.location.start == LineCol(2, 1)
    assert a2.location.end.line == 3
    assert parser.next_ast() is None


def test_flat_parse_error_diagnostic_and_fields() -> None:
    bad = '#draw color(1, 2 3)\n'
    stream = io.StringIO(bad)
    stream.name = "broken.koi"  # type: ignore[attr-defined]
    parser = Parser(stream)

    with pytest.raises(KoiParseError) as exc_info:
        parser.next_ast()

    err = exc_info.value
    assert err.kind == "unexpected_token"
    assert err.filename == "broken.koi"
    assert err.lineno == 1
    assert err.column == 18
    assert err.position == (1, 18)
    assert err.found == "3"
    assert isinstance(err.span, Span)
    rendered = str(err)
    assert "broken.koi:1:18" in rendered
    assert "#draw color(1, 2 3)" in rendered
    assert "^" in rendered


def test_runtime_current_ast_and_real_line_col_call_stack() -> None:
    seen: list[tuple[str, str]] = []

    class Env:
        def do_log(self, msg: str) -> None:
            ast = current_ast()
            assert ast is not None
            top = call_stack()[-1]
            seen.append((str(top), ast.name))

    rt = Runtime()
    rt.env_enter(Env())
    rt.execute_str('\n#log "line2"\n\n#log "line4"\n', name="story.koi")

    assert seen == [
        ("story.koi:2:1", "log"),
        ("story.koi:4:1", "log"),
    ]
    assert rt.current_ast() is None
