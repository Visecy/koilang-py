from __future__ import annotations

import asyncio
import io
import json
import os
from typing import Any, Dict, List, Optional

import pytest

from koilang import ExecutionSnapshot, Finished, Runtime, Stepped, Yielded
from koilang.runtime import (
    KoiRuntimeError,
    current_command,
    current_runtime,
    jump_to_label,
    take_resume_value,
    yield_execution,
)
from koilang.types import StrPathLike


class MemoryResolver:
    def __init__(self, files: Dict[str, str]) -> None:
        self.files = dict(files)

    def resolve_id(self, target: StrPathLike, current: Optional[str]) -> str:
        return os.fspath(target)

    def open(self, source_id: str) -> io.StringIO:
        if source_id not in self.files:
            raise FileNotFoundError(source_id)
        buf = io.StringIO(self.files[source_id])
        buf.name = source_id
        return buf


class InteractiveEnv:
    def __init__(self) -> None:
        self.log: List[str] = []

    def at_start(self) -> None:
        self.log.append("@start")

    def at_end(self) -> None:
        self.log.append("@end")

    def do_note(self, msg: str) -> None:
        self.log.append(f"note:{msg}")

    def do_say(self, speaker: str, text: str) -> None:
        self.log.append(f"say:{speaker}:{text}")
        yield_execution({"speaker": speaker, "text": text})

    def do_consume(self) -> None:
        self.log.append(f"resume:{take_resume_value()}")

    def do_include(self, path: str) -> None:
        current_runtime().call(path)

    def do_label(self, name: str) -> None:
        self.log.append(f"label:{name}")


def test_sync_step_yield_resume_and_abort() -> None:
    env = InteractiveEnv()
    rt = Runtime()
    rt.env_enter(env)

    script = """
#note "a"
#say "Alice" "Pick"
#consume
#say "Bob" "Done"
"""
    rt.start_str(script)
    assert rt.is_running
    assert not rt.is_suspended
    assert env.log == ["@start"]

    o1 = rt.step()
    assert isinstance(o1, Stepped)
    assert env.log == ["@start", "note:a"]

    o2 = rt.step()
    assert isinstance(o2, Yielded)
    assert o2.value == {"speaker": "Alice", "text": "Pick"}
    assert rt.is_suspended

    o3 = rt.resume_with("option_b")
    assert isinstance(o3, Yielded)
    assert o3.value == {"speaker": "Bob", "text": "Done"}

    o4 = rt.resume()
    assert isinstance(o4, Finished)
    assert not rt.is_running
    assert env.log == [
        "@start",
        "note:a",
        "say:Alice:Pick",
        "resume:option_b",
        "say:Bob:Done",
        "@end",
    ]

    # Abort mid-session cleans up cleanly
    env.log.clear()
    rt.start_str('#say "A" "pause"\n#note "never"')
    assert isinstance(rt.run_until_yield(), Yielded)
    rt.abort()
    assert not rt.is_running
    assert env.log == ["@start", "say:A:pause", "@end"]


def test_blocking_execute_rejects_yield_and_closes_session() -> None:
    env = InteractiveEnv()
    rt = Runtime()
    rt.env_enter(env)

    with pytest.raises(KoiRuntimeError, match="yielded during execute"):
        rt.execute_str('#say "A" "stop"')

    assert not rt.is_running
    assert env.log == ["@start", "say:A:stop", "@end"]


def test_sync_generator_handler_multi_yield_jump_and_cleanup() -> None:
    events: List[str] = []

    class GenEnv:
        def at_start(self) -> None:
            events.append("@start")

        def at_end(self) -> None:
            events.append("@end")

        def do_branch(self, *options: str):
            try:
                assert current_command().name == "branch"
                first = yield ("pick", list(options))
                assert current_command().name == "branch"
                confirm = yield ("confirm", first)
                events.append(f"chosen:{first}:{confirm}")
                if confirm:
                    jump_to_label(first)
            finally:
                events.append("gen:finally")

        def do_noop_gen(self):
            events.append("noop_gen")
            if False:
                yield "never"

        def do_label(self, name: str) -> None:
            events.append(f"label:{name}")

        def do_note(self, msg: str) -> None:
            events.append(f"note:{msg}")

    rt = Runtime(
        cache_enabled=True,
        label_extractor=lambda cmd: cmd.args[0] if cmd.name == "label" else None,
    )
    rt.env_enter(GenEnv())

    # Generator that doesn't yield works inside blocking execute_str
    rt.execute_str("#noop_gen")
    assert events == ["@start", "noop_gen", "@end"]
    events.clear()

    script = """
#branch "left" "right"
#note "skipped"
#label "left"
#note "went_left"
"""
    gen = rt.iter_yields_str(script)
    p1 = next(gen)
    assert p1 == ("pick", ["left", "right"])
    p2 = gen.send("left")
    assert p2 == ("confirm", "left")
    with pytest.raises(StopIteration):
        gen.send(True)

    assert events == [
        "@start",
        "chosen:left:True",
        "gen:finally",
        "label:left",
        "note:went_left",
        "@end",
    ]

    # Breaking early out of iter_yields runs generator finally + @end
    events.clear()
    gen2 = rt.iter_yields_str('#branch "a" "b"\n#note "after"')
    assert next(gen2) == ("pick", ["a", "b"])
    gen2.close()
    assert not rt.is_running
    assert events == ["@start", "gen:finally", "@end"]


def test_multi_file_snapshot_restore_and_generator_guard() -> None:
    files = {
        "main.koi": '#note "m1"\n#include "sub.koi"\n#note "m2"\n',
        "sub.koi": '#note "s1"\n#say "Narrator" "ckpt"\n#note "s2"\n',
    }

    env1 = InteractiveEnv()
    rt1 = Runtime(resolver=MemoryResolver(files), cache_enabled=True)
    rt1.env_enter(env1)
    rt1.start("main.koi")
    assert isinstance(rt1.run_until_yield(), Yielded)

    snap_next = rt1.snapshot()
    snap_cur = rt1.snapshot(include_current=True)
    payload_json = json.dumps(snap_next.to_dict())
    reloaded = ExecutionSnapshot.from_dict(json.loads(payload_json))
    assert reloaded == snap_next
    assert len(reloaded.frames) == 2
    assert reloaded.frames[0].source_id == "main.koi"
    assert reloaded.frames[1].source_id == "sub.koi"

    # Restore next: continues at s2 -> returns to m2
    env2 = InteractiveEnv()
    rt2 = Runtime(resolver=MemoryResolver(files), cache_enabled=True)
    rt2.env_enter(env2)
    rt2.restore(reloaded)
    assert isinstance(rt2.run_until_yield(), Finished)
    assert env2.log == ["@start", "note:s2", "note:m2", "@end"]

    # Restore include_current: re-runs #say "Narrator" "ckpt"
    env3 = InteractiveEnv()
    rt3 = Runtime(resolver=MemoryResolver(files), cache_enabled=True)
    rt3.env_enter(env3)
    rt3.restore(snap_cur)
    o = rt3.run_until_yield()
    assert isinstance(o, Yielded) and o.value["text"] == "ckpt"
    assert isinstance(rt3.resume(), Finished)
    assert env3.log == ["@start", "say:Narrator:ckpt", "note:s2", "note:m2", "@end"]

    # Anonymous source rejected
    rt_anon = Runtime(cache_enabled=True)
    rt_anon.env_enter(InteractiveEnv())
    rt_anon.start_str('#say "A" "hi"')
    assert isinstance(rt_anon.run_until_yield(), Yielded)
    with pytest.raises(KoiRuntimeError, match="anonymous source"):
        rt_anon.snapshot()
    rt_anon.abort()

    # Mid-generator snapshot rejected unless include_current=True
    class SingleGenEnv:
        def __init__(self) -> None:
            self.calls = 0

        def do_ask(self, q: str):
            self.calls += 1
            ans = yield q
            return ans

    gfiles = {"g.koi": '#ask "Q1"\n'}
    genv = SingleGenEnv()
    rt_g = Runtime(resolver=MemoryResolver(gfiles), cache_enabled=True)
    rt_g.env_enter(genv)
    rt_g.start("g.koi")
    g_out = rt_g.run_until_yield()
    assert isinstance(g_out, Yielded) and g_out.value == "Q1"

    with pytest.raises(KoiRuntimeError, match="suspended inside a generator"):
        rt_g.snapshot()

    gsnap = rt_g.snapshot(include_current=True)
    rt_g.abort()

    genv2 = SingleGenEnv()
    rt_g2 = Runtime(resolver=MemoryResolver(gfiles), cache_enabled=True)
    rt_g2.env_enter(genv2)
    rt_g2.restore(gsnap)
    g_out2 = rt_g2.run_until_yield()
    assert isinstance(g_out2, Yielded) and g_out2.value == "Q1"
    assert isinstance(rt_g2.resume_with("A1"), Finished)
    assert genv2.calls == 1


def test_sync_mode_pre_call_async_detection_no_side_effects_or_warnings() -> None:
    invoked = False

    class AsyncEnv:
        async def do_fetch(self, url: str) -> None:
            nonlocal invoked
            invoked = True

        async def do_stream(self):
            nonlocal invoked
            invoked = True
            yield 1

        def do_dynamic_coro(self):
            async def _inner() -> None:
                pass

            return _inner()

    rt = Runtime()
    rt.env_enter(AsyncEnv())

    with pytest.raises(KoiRuntimeError, match="cannot be executed synchronously"):
        rt.execute_str('#fetch "https://example.com"')
    assert not invoked

    with pytest.raises(KoiRuntimeError, match="cannot be executed synchronously"):
        rt.execute_str("#stream")
    assert not invoked

    # Fallback post-call check closes coroutine cleanly without RuntimeWarning
    with pytest.raises(KoiRuntimeError, match="returned an awaitable"):
        rt.execute_str("#dynamic_coro")

    # Sync mode also rejects async middleware before invoking it
    mw_called = False

    async def bad_mw(runtime: Runtime, cmd: Any, nxt: Any) -> Any:
        nonlocal mw_called
        mw_called = True
        return await nxt(cmd)

    rt2 = Runtime(middleware=[bad_mw])
    rt2.env_enter(InteractiveEnv())
    with pytest.raises(KoiRuntimeError, match="Async middleware"):
        rt2.execute_str('#note "hi"')
    assert not mw_called


def test_sync_execute_safe_inside_running_event_loop() -> None:
    """Verify sync execute() never calls asyncio.run() and works inside an active loop."""

    async def _run() -> None:
        env = InteractiveEnv()
        rt = Runtime()
        rt.env_enter(env)
        rt.execute_str('#note "inside_loop"')
        assert env.log == ["@start", "note:inside_loop", "@end"]

    asyncio.run(_run())


def test_async_mixed_handlers_generators_middleware_and_contextvars() -> None:
    async def _run() -> None:
        events: List[str] = []

        class MixedEnv:
            async def at_start(self) -> None:
                await asyncio.sleep(0)
                assert current_runtime() is rt
                events.append("async:@start")

            async def at_end(self) -> None:
                await asyncio.sleep(0)
                events.append("async:@end")

            def do_sync_cmd(self, val: str) -> None:
                assert current_command().name == "sync_cmd"
                events.append(f"sync:{val}")

            async def do_async_cmd(self, val: str) -> None:
                assert current_command().name == "async_cmd"
                await asyncio.sleep(0)
                assert current_command().name == "async_cmd"
                events.append(f"async:{val}")

            def do_sync_gen(self, prompt: str):
                ans = yield f"sgen:{prompt}"
                events.append(f"sgen_ans:{ans}")

            async def do_async_gen(self, prompt: str):
                try:
                    await asyncio.sleep(0)
                    assert current_command().name == "async_gen"
                    ans = yield f"agen:{prompt}"
                    await asyncio.sleep(0)
                    assert current_command().name == "async_gen"
                    events.append(f"agen_ans:{ans}")
                finally:
                    events.append("agen:finally")

        def sync_passthrough_mw(runtime: Runtime, cmd: Any, nxt: Any) -> Any:
            events.append(f"sync_mw:pre:{cmd.name}")
            return nxt(cmd)

        async def async_mw(runtime: Runtime, cmd: Any, nxt: Any) -> Any:
            events.append(f"async_mw:pre:{cmd.name}")
            await asyncio.sleep(0)
            res = await nxt(cmd)
            events.append(f"async_mw:post:{cmd.name}")
            return res

        rt = Runtime(middleware=[sync_passthrough_mw, async_mw])
        rt.env_enter(MixedEnv())

        script = """
#sync_cmd "s1"
#async_cmd "a1"
#sync_gen "p1"
#async_gen "p2"
"""
        agen = rt.aiter_yields_str(script)
        y1 = await agen.asend(None)
        assert y1 == "sgen:p1"
        y2 = await agen.asend("ans1")
        assert y2 == "agen:p2"
        with pytest.raises(StopAsyncIteration):
            await agen.asend("ans2")

        assert events == [
            "async:@start",
            "sync_mw:pre:sync_cmd",
            "async_mw:pre:sync_cmd",
            "sync:s1",
            "async_mw:post:sync_cmd",
            "sync_mw:pre:async_cmd",
            "async_mw:pre:async_cmd",
            "async:a1",
            "async_mw:post:async_cmd",
            "sync_mw:pre:sync_gen",
            "async_mw:pre:sync_gen",
            "async_mw:post:sync_gen",
            "sgen_ans:ans1",
            "sync_mw:pre:async_gen",
            "async_mw:pre:async_gen",
            "async_mw:post:async_gen",
            "agen_ans:ans2",
            "agen:finally",
            "async:@end",
        ]

        # Early aclose runs async generator finally + async:@end
        events.clear()
        agen2 = rt.aiter_yields_str('#async_gen "abort_me"\n#sync_cmd "never"')
        assert await agen2.asend(None) == "agen:abort_me"
        await agen2.aclose()
        assert not rt.is_running
        assert "agen:finally" in events
        assert events[-1] == "async:@end"

    asyncio.run(_run())


def test_sync_middleware_pre_and_post_around_sync_handler_in_async_mode() -> None:
    async def _run() -> None:
        events: List[str] = []

        class SyncEnv:
            def do_ping(self) -> None:
                events.append("ping")

        def pre_post_sync_mw(runtime: Runtime, cmd: Any, nxt: Any) -> Any:
            events.append("before")
            res = nxt(cmd)
            events.append("after")
            return res

        rt = Runtime(middleware=[pre_post_sync_mw])
        rt.env_enter(SyncEnv())
        await rt.execute_str_async("#ping")
        assert events == ["before", "ping", "after"]

    asyncio.run(_run())
