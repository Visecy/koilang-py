import io
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from koilang.core import Command
from koilang.runtime import (
    KoiCacheRequiredError,
    KoiLabelNotFoundError,
    KoiMaxCallDepthError,
    KoiPositionError,
    KoiSourceError,
    Runtime,
    SourceId,
    call,
    disable_cache,
    enable_cache,
    env_enter,
    jump,
    register_label,
    ret,
)


def label_extractor(cmd: Command) -> Optional[str]:
    if cmd.name == "label" and cmd.args:
        return str(cmd.args[0])
    return None


class CountingMemoryResolver:
    def __init__(self, files: Dict[str, str]) -> None:
        self.files = dict(files)
        self.open_counts: Dict[str, int] = {}

    def resolve_id(self, target: str, current: Optional[SourceId]) -> SourceId:
        return SourceId.named(target)

    def open(self, source_id: SourceId) -> io.StringIO:
        key = source_id.as_str()
        if key is None or key not in self.files:
            raise FileNotFoundError(f"not found: {source_id}")
        self.open_counts[key] = self.open_counts.get(key, 0) + 1
        stream = io.StringIO(self.files[key])
        stream.name = key  # type: ignore[attr-defined]
        return stream


class ExtraEnv:
    def __init__(self, log: List[str]) -> None:
        self.log = log

    def do_extra(self) -> None:
        self.log.append("extra_env")


class ScriptEnv:
    def __init__(self) -> None:
        self.log: List[str] = []
        self.counter = 0
        self.starts = 0
        self.ends = 0

    def at_start(self) -> None:
        self.starts += 1

    def at_end(self) -> None:
        self.ends += 1

    def do_emit(self, msg: str) -> None:
        self.log.append(str(msg))

    def do_include(self, path: str) -> None:
        call(path)

    def do_call_label(self, path: str, label: str) -> None:
        call(path, label=label)

    def do_call_local(self, label: str) -> None:
        call(None, label=label)

    def do_call_pos(self, path: str, pos: int) -> None:
        call(path, position=int(pos))

    def do_switch_file(self, path: str) -> None:
        jump(path)

    def do_goto_file(self, path: str, label: str) -> None:
        jump(path, label=label)

    def do_return(self) -> None:
        ret()

    def do_label(self, name: str) -> None:
        from koilang.runtime import current_runtime

        if current_runtime().is_cache_enabled():
            register_label(str(name))

    def do_enable_cache(self) -> None:
        enable_cache()

    def do_disable_cache(self) -> None:
        disable_cache()

    def do_dec_and_recurse(self, label: str) -> None:
        current = self.counter
        self.log.append(f"n={current}")
        if current > 0:
            self.counter -= 1
            call(None, label=label)

    def do_call_inline(self, content: str) -> None:
        stream = io.StringIO(content)
        stream.name = "<inline>"  # type: ignore[attr-defined]
        call(stream)

    def do_guarded_include(self, path: str) -> None:
        try:
            call(path)
        except Exception:
            self.log.append("SWALLOWED")

    def do_push_extra_env(self) -> None:
        env_enter(ExtraEnv(self.log))


def test_streaming_nested_include_and_relative_paths(tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    (tmp_path / "a.koi").write_text(
        '#emit "a1"\n#include "sub/b.koi"\n#emit "a2"\n', encoding="utf-8"
    )
    (sub / "b.koi").write_text(
        '#emit "b1"\n#include "c.koi"\n#emit "b2"\n', encoding="utf-8"
    )
    (sub / "c.koi").write_text('#emit "c1"\n', encoding="utf-8")

    rt = Runtime()
    env = ScriptEnv()
    rt.env_enter(env)
    assert not rt.is_cache_enabled()

    rt.execute(tmp_path / "a.koi")
    assert env.log == ["a1", "b1", "c1", "b2", "a2"]


def test_streaming_early_return() -> None:
    resolver = CountingMemoryResolver(
        {
            "main.koi": '#emit "m1"\n#include "sub.koi"\n#emit "m2"\n',
            "sub.koi": '#emit "s1"\n#return\n#emit "s_skipped"\n',
        }
    )
    rt = Runtime(resolver=resolver)
    env = ScriptEnv()
    rt.env_enter(env)

    rt.execute("main.koi")
    assert env.log == ["m1", "s1", "m2"]


def test_streaming_switch_does_not_grow_call_stack() -> None:
    files = {}
    for i in range(20):
        if i < 19:
            files[f"f{i}.koi"] = (
                f'#emit "f{i}"\n#switch_file "f{i + 1}.koi"\n#emit "dead"\n'
            )
        else:
            files[f"f{i}.koi"] = f'#emit "f{i}"\n'

    rt = Runtime(resolver=CountingMemoryResolver(files), max_call_depth=4)
    env = ScriptEnv()
    rt.env_enter(env)

    rt.execute("f0.koi")
    assert env.log == [f"f{i}" for i in range(20)]


def test_cached_include_reuses_unit_and_invalidate_reopens() -> None:
    resolver = CountingMemoryResolver(
        {
            "main.koi": '#include "common.koi"\n#include "common.koi"\n#include "common.koi"\n',
            "common.koi": '#emit "hi"\n',
        }
    )
    rt = Runtime(resolver=resolver, cache_enabled=True)
    env = ScriptEnv()
    rt.env_enter(env)

    rt.execute("main.koi")
    assert env.log == ["hi", "hi", "hi"]
    assert resolver.open_counts["common.koi"] == 1

    rt.invalidate_source(SourceId.named("common.koi"))
    rt.execute("main.koi")
    assert resolver.open_counts["common.koi"] == 2


def test_cross_file_jump_to_label_with_lazy_probing() -> None:
    resolver = CountingMemoryResolver(
        {
            "a.koi": '#emit "a_start"\n#goto_file "b.koi" "target"\n#emit "a_skipped"\n',
            "b.koi": '#emit "b_skipped"\n#label "other"\n#emit "b_other"\n#label "target"\n#emit "b_target"\n',
        }
    )
    rt = Runtime(
        resolver=resolver, label_extractor=label_extractor, cache_enabled=True
    )
    env = ScriptEnv()
    rt.env_enter(env)

    rt.execute("a.koi")
    assert env.log == ["a_start", "b_target"]


def test_ping_pong_cross_file_jumps() -> None:
    resolver = CountingMemoryResolver(
        {
            "a.koi": '#emit "a1"\n#goto_file "b.koi" "b1"\n#label "a2"\n#emit "a2"\n#goto_file "b.koi" "b2"\n',
            "b.koi": '#label "b1"\n#emit "b1"\n#goto_file "a.koi" "a2"\n#label "b2"\n#emit "b2"\n',
        }
    )
    rt = Runtime(
        resolver=resolver, label_extractor=label_extractor, cache_enabled=True
    )
    env = ScriptEnv()
    rt.env_enter(env)

    rt.execute("a.koi")
    assert env.log == ["a1", "b1", "a2", "b2"]
    assert resolver.open_counts["a.koi"] == 1
    assert resolver.open_counts["b.koi"] == 1


def test_same_file_subroutine_call_and_recursion() -> None:
    script = """
#emit "start"
#call_local "sub"
#emit "done"
#return
#label "sub"
#dec_and_recurse "sub"
#emit "unwinding"
#return
"""
    rt = Runtime(label_extractor=label_extractor, cache_enabled=True)
    env = ScriptEnv()
    env.counter = 2
    rt.env_enter(env)

    rt.execute(io.StringIO(script.strip()))
    assert env.log == [
        "start",
        "n=2",
        "n=1",
        "n=0",
        "unwinding",
        "unwinding",
        "unwinding",
        "done",
    ]


def test_custom_resolver_and_direct_stringio() -> None:
    resolver = CountingMemoryResolver(
        {
            "main.koi": '#emit "before"\n#call_inline "#emit \\"inline1\\"\\n#emit \\"inline2\\""\n#emit "after"\n',
        }
    )
    rt = Runtime(resolver=resolver)
    env = ScriptEnv()
    rt.env_enter(env)

    rt.execute("main.koi")
    assert env.log == ["before", "inline1", "inline2", "after"]


def test_cycle_include_hits_max_call_depth_with_stack() -> None:
    resolver = CountingMemoryResolver(
        {
            "a.koi": '#include "b.koi"\n',
            "b.koi": '#include "a.koi"\n',
        }
    )
    rt = Runtime(resolver=resolver, max_call_depth=5)
    env = ScriptEnv()
    rt.env_enter(env)

    with pytest.raises(KoiMaxCallDepthError) as exc_info:
        rt.execute("a.koi")

    err = exc_info.value
    assert err.limit == 5
    assert len(err.call_stack) == 5
    assert err.call_stack[0].display_name == "a.koi"
    assert err.call_stack[1].display_name == "b.koi"
    assert rt.call_stack() == []


def test_error_traces_and_atomic_failures() -> None:
    resolver = CountingMemoryResolver(
        {
            "main.koi": '#include "mid.koi"\n',
            "mid.koi": '#include "missing.koi"\n',
            "bad_label_main.koi": '#goto_file "target.koi" "nope"\n',
            "target.koi": '#emit "only"\n',
            "bad_pos_main.koi": '#call_pos "target.koi" 99\n',
        }
    )
    rt = Runtime(
        resolver=resolver, label_extractor=label_extractor, cache_enabled=True
    )
    env = ScriptEnv()
    rt.env_enter(env)

    with pytest.raises(KoiSourceError) as src_exc:
        rt.execute("main.koi")
    assert [f.display_name for f in src_exc.value.call_stack] == ["main.koi", "mid.koi"]

    with pytest.raises(KoiLabelNotFoundError) as lbl_exc:
        rt.execute("bad_label_main.koi")
    assert lbl_exc.value.label == "nope"
    assert len(lbl_exc.value.call_stack) == 1

    with pytest.raises(KoiPositionError):
        rt.execute("bad_pos_main.koi")


def test_streaming_mode_rejects_position_and_label_entries() -> None:
    resolver = CountingMemoryResolver(
        {
            "a.koi": '#goto_file "b.koi" "lbl"\n',
            "a_pos.koi": '#call_pos "b.koi" 0\n',
            "b.koi": '#label "lbl"\n',
        }
    )
    rt = Runtime(resolver=resolver)
    env = ScriptEnv()
    rt.env_enter(env)

    with pytest.raises(KoiCacheRequiredError):
        rt.execute("a.koi")

    with pytest.raises(KoiCacheRequiredError):
        rt.execute("a_pos.koi")


def test_handler_except_exception_does_not_swallow_signals() -> None:
    resolver = CountingMemoryResolver(
        {
            "main.koi": '#guarded_include "sub.koi"\n#emit "after"\n',
            "sub.koi": '#emit "from_sub"\n',
        }
    )
    rt = Runtime(resolver=resolver)
    env = ScriptEnv()
    rt.env_enter(env)

    rt.execute("main.koi")
    assert env.log == ["from_sub", "after"]


def test_lifecycle_hooks_and_env_stack_orthogonality() -> None:
    resolver = CountingMemoryResolver(
        {
            "main.koi": '#include "setup.koi"\n#extra\n#switch_file "tail.koi"\n',
            "setup.koi": "#push_extra_env\n",
            "tail.koi": "#extra\n",
        }
    )
    rt = Runtime(resolver=resolver)
    env = ScriptEnv()
    rt.env_enter(env)

    rt.execute("main.koi")
    assert env.starts == 1
    assert env.ends == 1
    assert env.log == ["extra_env", "extra_env"]


def test_dynamic_cache_switching_across_files() -> None:
    resolver = CountingMemoryResolver(
        {
            "main.koi": '#emit "m1"\n#enable_cache\n#include "sub.koi"\n#emit "m2"\n',
            "sub.koi": '#emit "s1"\n#disable_cache\n#emit "s2"\n',
        }
    )
    rt = Runtime(resolver=resolver)
    env = ScriptEnv()
    rt.env_enter(env)

    rt.execute("main.koi")
    assert not rt.is_cache_enabled()
    assert env.log == ["m1", "s1", "s2", "m2"]
