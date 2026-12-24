import io
from typing import Any

import pytest

from koilang import Command, Runtime, Writer
from koilang.runtime import KoiRuntimeCommandNotFoundError, call_stack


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
