from pathlib import Path

from koilang.runtime.exception import (
    CallSignal,
    JumpSignal,
    KoiCacheRequiredError,
    KoiLabelNotFoundError,
    KoiMaxCallDepthError,
    KoiPositionError,
    KoiRuntimeError,
    KoiSourceError,
    ReturnSignal,
    _ControlFlowSignal,
)
from koilang.runtime.source import (
    CallFrameInfo,
    EntryPoint,
    FileSourceResolver,
    SourceId,
)


def test_source_id() -> None:
    named = SourceId.named("chapters/ch1.koi")
    assert named.is_named
    assert named.as_str() == "chapters/ch1.koi"
    assert str(named) == "chapters/ch1.koi"

    anon = SourceId.anonymous(3)
    assert not anon.is_named
    assert anon.as_str() is None
    assert str(anon) == "<anon:3>"


def test_file_source_resolver_relative_paths(tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    a_file = tmp_path / "a.koi"
    b_file = sub / "b.koi"
    c_file = sub / "c.koi"
    a_file.write_text("#cmd a\n", encoding="utf-8")
    b_file.write_text("#cmd b\n", encoding="utf-8")
    c_file.write_text("#cmd c\n", encoding="utf-8")

    resolver = FileSourceResolver()
    a_id = resolver.resolve_id(str(a_file), None)
    b_id = resolver.resolve_id("sub/b.koi", a_id)
    c_id = resolver.resolve_id("c.koi", b_id)
    back_a = resolver.resolve_id("../a.koi", c_id)

    assert back_a == a_id
    opened = resolver.open(c_id)
    assert Path(str(opened)) == c_file.resolve()


def test_entry_point_and_frame_info() -> None:
    assert EntryPoint.start().kind == "start"
    assert EntryPoint.at_position(5).position == 5
    assert EntryPoint.at_label("intro").label == "intro"

    info = CallFrameInfo(
        source_id=SourceId.named("main.koi"),
        display_name="main.koi",
        position=4,
    )
    assert str(info) == "main.koi@4"


def test_control_flow_signals_not_caught_by_exception() -> None:
    assert issubclass(JumpSignal, _ControlFlowSignal)
    assert issubclass(CallSignal, _ControlFlowSignal)
    assert issubclass(ReturnSignal, _ControlFlowSignal)
    assert not issubclass(_ControlFlowSignal, Exception)

    assert issubclass(KoiSourceError, KoiRuntimeError)
    assert issubclass(KoiMaxCallDepthError, KoiRuntimeError)
    assert issubclass(KoiLabelNotFoundError, KoiRuntimeError)
    assert issubclass(KoiCacheRequiredError, KoiRuntimeError)
    assert issubclass(KoiPositionError, KoiRuntimeError)

    info = CallFrameInfo(SourceId.named("a.koi"), "a.koi", 2)
    err = KoiMaxCallDepthError(limit=4, call_stack=[info])
    assert "4" in str(err)
    assert "a.koi@2" in str(err)
