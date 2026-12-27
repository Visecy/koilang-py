import io
import os
from pathlib import Path
from typing import List, Optional

from koilang import Finished, Runtime, Stepped, Yielded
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
from koilang.runtime.source import CallFrameInfo, FileSourceResolver
from koilang.types import StrPathLike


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
    # Accepts Path objects directly without pre-converting to str
    a_id = resolver.resolve_id(a_file, None)
    b_id = resolver.resolve_id(Path("sub/b.koi"), a_id)
    c_id = resolver.resolve_id("c.koi", b_id)
    back_a = resolver.resolve_id("../a.koi", c_id)

    assert isinstance(a_id, str)
    assert back_a == a_id
    opened = resolver.open(c_id)
    assert Path(str(opened)) == c_file.resolve()


def test_custom_resolver_receives_raw_pathlike() -> None:
    class CustomAssetPath(os.PathLike[str]):
        def __init__(self, asset_id: str) -> None:
            self.asset_id = asset_id

        def __fspath__(self) -> str:
            return f"asset://{self.asset_id}"

    seen_targets: List[StrPathLike] = []

    class AssetResolver:
        def resolve_id(self, target: StrPathLike, current: Optional[str]) -> str:
            seen_targets.append(target)
            if isinstance(target, CustomAssetPath):
                return f"asset:{target.asset_id}"
            return os.fspath(target)

        def open(self, source_id: str) -> io.StringIO:
            buf = io.StringIO('#ping "ok"\n')
            buf.name = source_id
            return buf

    logged: List[str] = []

    class Env:
        def do_ping(self, val: str) -> None:
            logged.append(val)

    rt = Runtime(resolver=AssetResolver())
    rt.env_enter(Env())

    asset = CustomAssetPath("intro")
    rt.execute(asset)

    assert len(seen_targets) == 1
    assert seen_targets[0] is asset
    assert logged == ["ok"]


def test_step_outcome_pattern_matching_and_frame_info() -> None:
    def classify(outcome: Stepped | Yielded | Finished) -> str:
        match outcome:
            case Stepped():
                return "stepped"
            case Yielded(value=v):
                return f"yielded:{v}"
            case Finished():
                return "finished"

    assert classify(Stepped()) == "stepped"
    assert classify(Yielded("hello")) == "yielded:hello"
    assert classify(Yielded(None)) == "yielded:None"
    assert classify(Finished()) == "finished"

    info = CallFrameInfo(
        source_id="main.koi",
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

    info = CallFrameInfo("a.koi", "a.koi", 2)
    err = KoiMaxCallDepthError(limit=4, call_stack=[info])
    assert "4" in str(err)
    assert "a.koi@2" in str(err)
