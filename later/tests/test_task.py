# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import asyncio
import gc
from contextlib import suppress
from typing import cast
from unittest.mock import call, Mock

import later
from later.unittest import TestCase
from later.unittest.mock import AsyncMock


class TaskTests(TestCase):
    async def test_as_task(self) -> None:
        tsleep = later.as_task(asyncio.sleep)
        task = tsleep(500)
        self.assertIsInstance(task, asyncio.Task)
        await later.cancel(task)
        self.assertTrue(task.done())
        self.assertTrue(task.cancelled())

    async def test_cancel_task(self) -> None:
        task: asyncio.Task = asyncio.get_running_loop().create_task(asyncio.sleep(500))
        await later.cancel(task)
        self.assertTrue(task.done())
        self.assertTrue(task.cancelled())

    async def test_cancel_raises_other_exception(self) -> None:
        started = False

        @later.as_task
        async def _coro() -> None:
            nonlocal started
            started = True
            try:
                await asyncio.sleep(500)
            except asyncio.CancelledError:
                raise TypeError

        task: asyncio.Task = _coro()
        await asyncio.sleep(0)
        self.assertTrue(started)
        with self.assertRaises(TypeError):
            await later.cancel(task)
        self.assertTrue(task.done())
        self.assertFalse(task.cancelled())

    async def test_cancel_already_done_task(self) -> None:
        started = False

        @later.as_task
        async def _coro() -> None:
            nonlocal started
            started = True

        task: asyncio.Task = _coro()
        await asyncio.sleep(0)
        self.assertTrue(started)
        self.assertTrue(task.done())
        await later.cancel(task)

    async def test_cancel_task_completes(self) -> None:
        started = False

        @later.as_task
        async def _coro() -> int | None:
            nonlocal started
            started = True
            try:
                await asyncio.sleep(500)
            except asyncio.CancelledError:
                return 5

        task: asyncio.Task = _coro()
        await asyncio.sleep(0)
        self.assertTrue(started)
        with self.assertRaises(asyncio.InvalidStateError):
            await later.cancel(task)
        self.assertTrue(task.done())
        self.assertFalse(task.cancelled())

    async def test_cancel_when_cancelled(self) -> None:
        started, cancelled = False, False

        @later.as_task
        async def test() -> None:
            nonlocal cancelled, started
            started = True
            try:
                await asyncio.sleep(500)
            except asyncio.CancelledError:
                cancelled = True
                await asyncio.sleep(0.5)
                raise

        # neat :P
        cancel_as_task = later.as_task(later.cancel)
        otask = test()  # task created a scheduled.
        await asyncio.sleep(0)  # let test start
        self.assertTrue(started)
        ctask = cast(asyncio.Task, cancel_as_task(otask))
        await asyncio.sleep(0)  # let the cancel as task start
        self.assertFalse(otask.cancelled())
        ctask.cancel()
        await asyncio.sleep(0)  # Insure the cancel was raised in the ctask
        self.assertTrue(cancelled)
        # Not done yet since the original task is sleeping
        self.assertFalse(ctask.cancelled())
        # we are not cancelled yet, there is a 0.5 sleep in the cancellation flow
        with self.assertRaises(asyncio.CancelledError):
            # now our cancel must raise a CancelledError as per contract
            await ctask
        self.assertTrue(ctask.cancelled())
        self.assertTrue(otask.cancelled())

    async def test_repeated_cancel_during_target_cleanup(self) -> None:
        started = [asyncio.Event() for _ in range(3)]
        cleaning = [asyncio.Event() for _ in range(3)]
        release = asyncio.Event()
        finished = set()

        async def target(index: int) -> int:
            started[index].set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleaning[index].set()
                await release.wait()
                finished.add(index)
                if index == 0:
                    return 42
                if index == 1:
                    raise TypeError("cleanup failed")
                raise
            raise AssertionError("target should be cancelled")

        tasks = [asyncio.create_task(target(index)) for index in range(3)]
        cancellers = []
        async with asyncio.timeout(10):
            try:
                await asyncio.gather(*(event.wait() for event in started))
                cancellers = [asyncio.create_task(later.cancel(task)) for task in tasks]
                await asyncio.gather(*(event.wait() for event in cleaning))
                for _ in range(2):
                    for canceller in cancellers:
                        canceller.cancel()
                    turn = asyncio.Event()
                    asyncio.get_running_loop().call_soon(turn.set)
                    await turn.wait()
                    self.assertFalse(any(canceller.done() for canceller in cancellers))
                    self.assertEqual(finished, set())
            finally:
                release.set()
                for task, event in zip(tasks, cleaning, strict=True):
                    if not event.is_set():
                        task.cancel()
                results = await asyncio.gather(*cancellers, return_exceptions=True)
                await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual(finished, {0, 1, 2})
        self.assertEqual([task.cancelling() for task in tasks], [1, 1, 1])
        self.assertIsInstance(results[0], asyncio.InvalidStateError)
        self.assertIsInstance(results[1], TypeError)
        self.assertIsInstance(results[2], asyncio.CancelledError)
        self.assertEqual(tasks[0].result(), 42)
        self.assertTrue(tasks[2].cancelled())
        # Collect abandoned shields while TestCase still monitors asyncio errors.
        gc.collect()


class WatcherTests(TestCase):
    async def test_empty_watcher(self) -> None:
        async with later.Watcher():
            pass

    async def test_preexit_callbacks(self) -> None:
        callback = Mock()
        callback.side_effect = Exception("DERP!")

        # The failing callback is logged and ignored; capture that log so the
        # expected traceback doesn't clutter the test output.
        with self.assertLogs("later.task", level="ERROR") as logs:
            async with later.Watcher() as w:
                w.add_preexit_callback(callback, 1, 2)

        self.assertTrue(callback.called)
        callback.assert_has_calls([call(1, 2)])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("ignoring exception from pre-exit callback", logs.output[0])
        self.assertIn("DERP!", logs.output[0])

    async def test_add_task_and_remove_task(self) -> None:
        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

        def fixer(orig_task: asyncio.Task) -> asyncio.Task:
            return loop.create_task(asyncio.sleep(0.5))

        task: asyncio.Task = loop.create_task(asyncio.sleep(10))
        watcher: later.Watcher = later.Watcher(context=True)
        watcher.watch(fixer=fixer)

        async def work() -> None:
            await asyncio.sleep(0.1)
            watcher.watch(task)
            await asyncio.sleep(0)
            self.assertTrue(await watcher.unwatch(task))
            self.assertTrue(await watcher.unwatch(fixer=fixer))
            await asyncio.sleep(10)

        async with watcher:
            watcher.watch(loop.create_task(work()))
            watcher.watch(task, shield=True)
            self.assertTrue(await watcher.unwatch(task, shield=True))
            self.assertFalse(await watcher.unwatch(task, shield=True))
            loop.call_later(0.2, watcher.cancel)

        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def test_unwatch_after_watch_waits_for_the_watcher(self) -> None:
        # watch() signals with set_nowait(); once the watcher has handled that,
        # unwatch() must still wait for the watcher to drop the task, or the
        # task unwatch(fixer=...) cancels reaches the watcher as a failure.
        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        watcher: later.Watcher = later.Watcher(cancel_timeout=1)

        def fixer(orig_task: asyncio.Task) -> asyncio.Task:
            return loop.create_task(asyncio.sleep(10))

        async def work() -> None:
            watcher.watch(loop.create_task(asyncio.sleep(10)), fixer)
            for _ in range(10):  # the watcher handles the watch() signal
                await asyncio.sleep(0)
            async with later.timeout(1):
                self.assertTrue(await watcher.unwatch(fixer=fixer))
            watcher.cancel()

        async with watcher:
            watcher.watch(loop.create_task(work()))

    async def test_unwatch_after_cancel_returns(self) -> None:
        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        watcher: later.Watcher = later.Watcher(cancel_timeout=1)
        task: asyncio.Task = loop.create_task(asyncio.sleep(10))

        async def work() -> bool:
            for _ in range(10):  # the watcher handles the watch() signal
                await asyncio.sleep(0)
            watcher.cancel()
            # The watcher stops without waiting again for changes.
            return await watcher.unwatch(task)

        # Not watched, so the watcher does not cancel it on exit.
        worker: asyncio.Task = loop.create_task(work())
        async with watcher:
            watcher.watch(task)
        async with later.timeout(1):
            self.assertTrue(await worker)

        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def test_create_task(self) -> None:
        async with later.Watcher() as w:
            w.create_task(asyncio.sleep(0.1))
            w.create_task(asyncio.sleep(0.1))
            w.create_task(asyncio.sleep(0.1))

    def test_bad_watch_call(self) -> None:
        w = later.Watcher()
        with self.assertRaises(ValueError):
            w.watch()

    async def test_watcher_fail_with_no_fix(self) -> None:
        loop = asyncio.get_running_loop()

        task: asyncio.Task = loop.create_task(asyncio.sleep(0.1))
        with self.assertRaises(RuntimeError):
            async with later.Watcher(done_ok=False) as watcher:
                watcher.watch(task)

    async def test_watcher_cancel_timeout(self) -> None:
        async def coro() -> None:
            try:
                await asyncio.sleep(300)
            except asyncio.CancelledError:
                await asyncio.sleep(2)
                raise

        loop = asyncio.get_running_loop()
        task = loop.create_task(coro())
        with self.assertRaises(later.WatcherError):
            async with later.Watcher(cancel_timeout=0.5) as watcher:
                watcher.watch(task)
                loop.call_later(0.2, watcher.cancel)
        # insure the task isn't still pending so we don't fail the later TestCase checks
        await later.cancel(task)

    async def test_watcher_cancel(self) -> None:
        loop = asyncio.get_running_loop()

        async with later.Watcher(cancel_timeout=0.5) as watcher:
            watcher.watch(loop.create_task(asyncio.sleep(500)))
            loop.call_later(0.2, watcher.cancel)

    async def test_watcher_fail_with_callable_fixer(self) -> None:
        loop = asyncio.get_running_loop()
        fixer = Mock()
        replacement_task: asyncio.Task = loop.create_task(asyncio.sleep(0.1))
        fixer.side_effect = [replacement_task, None]
        task: asyncio.Task = loop.create_task(asyncio.sleep(0.1))
        with self.assertRaises(TypeError):  # from fixer returning None
            async with later.Watcher(done_ok=False) as watcher:
                watcher.watch(task, fixer)

        self.assertTrue(fixer.called)
        fixer.assert_has_calls([call(task), call(replacement_task)])

    async def test_watcher_fail_with_async_fixer(self) -> None:
        loop = asyncio.get_running_loop()
        fixer = AsyncMock()
        replacement_task: asyncio.Task = loop.create_task(asyncio.sleep(0.1))
        fixer.side_effect = [replacement_task, None]
        task: asyncio.Task = loop.create_task(asyncio.sleep(0.1))
        with self.assertRaises(TypeError):  # from fixer returning None
            async with later.Watcher(done_ok=False) as watcher:
                watcher.watch(task, fixer)

        self.assertTrue(fixer.called)
        fixer.assert_awaited()
        fixer.assert_has_awaits([call(task), call(replacement_task)])

    async def test_watcher_START_TASK_with_bad_callable_fixer(self) -> None:
        fixer = Mock()
        fixer.return_value = None

        with self.assertRaises(TypeError):
            async with later.Watcher() as watcher:
                watcher.watch(fixer=fixer)

        self.assertTrue(fixer.called)
        fixer.assert_has_calls([call(later.START_TASK)])

    async def test_watcher_START_TASK_with_bad_async_fixer(self) -> None:
        fixer = AsyncMock()
        fixer.return_value = None

        with self.assertRaises(TypeError):
            async with later.Watcher() as watcher:
                watcher.watch(fixer=fixer)

        self.assertTrue(fixer.called)
        fixer.assert_awaited()
        fixer.assert_has_calls([call(later.START_TASK)])

    async def test_watcher_START_TASK_with_working_fixer(self) -> None:
        loop = asyncio.get_running_loop()
        fixer = AsyncMock()
        task: asyncio.Task = loop.create_task(asyncio.sleep(0.1))
        fixer.side_effect = [task, None]

        with self.assertRaises(TypeError):  # from fixer returning None
            async with later.Watcher(done_ok=False) as watcher:
                watcher.watch(fixer=fixer)

        self.assertTrue(fixer.called)
        fixer.assert_awaited()
        fixer.assert_has_awaits([call(later.START_TASK), call(task)])

    async def test_watcher_canceled_parent_aexit(self) -> None:
        loop = asyncio.get_running_loop()
        task: asyncio.Task = loop.create_task(asyncio.sleep(500))
        with self.assertRaises(asyncio.TimeoutError):
            async with later.timeout(0.2):
                async with later.Watcher() as watcher:
                    watcher.watch(task)
        self.assertTrue(task.cancelled())

    async def test_watcher_raise_in_body(self) -> None:
        loop = asyncio.get_running_loop()
        task: asyncio.Task = loop.create_task(asyncio.sleep(500))
        with self.assertRaises(RuntimeError):
            async with later.Watcher() as watcher:
                watcher.watch(task)
                await asyncio.sleep(0)
                raise RuntimeError
        self.assertTrue(task.cancelled())

    async def test_watcher_cancel_task_badly(self) -> None:
        loop = asyncio.get_running_loop()

        async def coro() -> None:
            try:
                await asyncio.sleep(300)
                return None
            except asyncio.CancelledError:
                raise Exception("OMG!")

        task: asyncio.Task = loop.create_task(coro())
        with self.assertRaises(later.WatcherError):
            async with later.Watcher(cancel_timeout=0.5) as watcher:
                watcher.watch(task)
                loop.call_later(0.2, watcher.cancel)

    def test_watch_non_task(self) -> None:
        watcher = later.Watcher()
        # Can't watch coros, or anything else
        with self.assertRaises(TypeError):
            # pyre-fixme[6]: Expected `Task[typing.Any]` for 1st param but got
            #  `Future[Variable[asyncio.tasks._T]]`.
            watcher.watch(asyncio.sleep(1))

    async def test_watcher_context(self) -> None:
        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

        def start_a_task() -> None:
            later.Watcher.get().watch(loop.create_task(asyncio.sleep(5)))

        async with later.Watcher() as watcher:
            loop.call_later(0.2, watcher.cancel)
            start_a_task()

    async def test_watcher_context_at_init(self) -> None:
        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

        def start_a_task() -> None:
            later.Watcher.get().watch(loop.create_task(asyncio.sleep(5)))

        watcher = later.Watcher(context=True)
        start_a_task()
        async with watcher:
            loop.call_later(0.2, watcher.cancel)

    def test_watcher_context_non_exist(self) -> None:
        with self.assertRaises(LookupError):
            later.Watcher.get()

    async def test_watch_with_shield(self) -> None:
        loop = asyncio.get_running_loop()
        task: asyncio.Task[None] = loop.create_task(asyncio.sleep(0.1))
        async with later.Watcher() as watcher:
            watcher.watch(task, shield=True)
            with self.assertRaises(ValueError):
                # This is not permitted
                watcher.watch(task, fixer=lambda x: task, shield=True)
            watcher.cancel()

        await task


class HerdTests(TestCase):
    async def test_new_waiter_joins_fetch_after_another_waiter_is_cancelled(
        self,
    ) -> None:
        called = 0
        started = asyncio.Event()
        release = asyncio.Event()

        @later.herd
        async def fetch(key: int) -> int:
            nonlocal called
            called += 1
            started.set()
            await release.wait()
            return key

        calls = [asyncio.create_task(fetch(7)), asyncio.create_task(fetch(7))]
        try:
            await started.wait()
            await later.cancel(calls[0])
            calls.append(asyncio.create_task(fetch(7)))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(called, 1)
        finally:
            release.set()
            results = await asyncio.gather(*calls, return_exceptions=True)
        self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assertEqual(results[1:], [7, 7])

    async def test_new_call_during_last_waiter_cleanup_uses_a_fresh_herd(self) -> None:
        called = 0
        started = asyncio.Event()
        cleanup_started = asyncio.Event()
        cleanup_release = asyncio.Event()
        replacement_started = asyncio.Event()
        replacement_release = asyncio.Event()

        @later.herd
        async def fetch(key: int) -> int:
            nonlocal called
            called += 1
            if called == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleanup_started.set()
                    await cleanup_release.wait()
            else:
                replacement_started.set()
                await replacement_release.wait()
            return key

        calls = [asyncio.create_task(fetch(7))]
        try:
            await started.wait()
            calls[0].cancel()
            await cleanup_started.wait()
            calls.append(asyncio.create_task(fetch(7)))
            await asyncio.wait_for(replacement_started.wait(), timeout=2)
            self.assertFalse(calls[0].done())
            cleanup_release.set()
            with self.assertRaises(asyncio.CancelledError):
                await calls[0]
            calls.append(asyncio.create_task(fetch(7)))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(called, 2)
        finally:
            cleanup_release.set()
            replacement_release.set()
            results = await asyncio.gather(*calls, return_exceptions=True)
        self.assertEqual(results[1:], [7, 7])

    async def test_herd_cancellation(self) -> None:
        called = 0
        original_cancelled = False

        @later.herd
        async def fun(event: asyncio.Event) -> None:
            nonlocal called
            nonlocal original_cancelled
            called += 1
            try:
                await event.wait()
            except asyncio.CancelledError:
                original_cancelled = True
                raise

        event = asyncio.Event()
        call1 = asyncio.create_task(fun(event))
        call2 = asyncio.create_task(fun(event))

        done, pending = await asyncio.wait({call1, call2}, timeout=0.05)
        self.assertFalse(done)
        self.assertEqual(called, 1)
        self.assertFalse(original_cancelled)

        await later.cancel(call1)
        self.assertFalse(original_cancelled)

        # even with the first call cancelled call2 can continue
        done, pending = await asyncio.wait([call2], timeout=0.05)
        self.assertFalse(done)

        # Only after there is only one pending left do we allow the original task
        # to be cancelled.
        await later.cancel(call2)
        self.assertTrue(original_cancelled)

    async def test_herd(self) -> None:
        called = 0
        waited = 0

        @later.herd(ignored_args={1})
        async def fun(event: asyncio.Event, ignored_arg: object) -> None:
            nonlocal called
            called += 1
            await event.wait()
            nonlocal waited
            waited += 1

        event = asyncio.Event()
        call1 = asyncio.create_task(fun(event, object()))
        call2 = asyncio.create_task(fun(event, object()))
        call3 = asyncio.create_task(fun(event, object()))

        done, pending = await asyncio.wait({call1, call2, call3}, timeout=0.05)
        self.assertFalse(done)
        self.assertEqual(called, 1)
        self.assertEqual(waited, 0)

        event.set()
        done, pending = await asyncio.wait({call1, call2, call3})
        self.assertTrue(done)
        self.assertFalse(pending)
        self.assertEqual(called, 1)
        self.assertEqual(waited, 1)

    async def test_herd_exception(self) -> None:
        called = 0

        @later.herd
        async def fun(event: asyncio.Event) -> None:
            nonlocal called
            called += 1
            await event.wait()
            raise RuntimeError

        event = asyncio.Event()
        call1 = asyncio.create_task(fun(event))
        call2 = asyncio.create_task(fun(event))

        done, pending = await asyncio.wait({call1, call2}, timeout=0.05)
        self.assertFalse(done)
        self.assertEqual(called, 1)

        event.set()
        done, pending = await asyncio.wait({call1, call2})
        self.assertTrue(done)
        self.assertFalse(pending)
        self.assertEqual(called, 1)
        # access the exception so we don't blow up the test
        with self.assertRaises(RuntimeError):
            await call1

        with self.assertRaises(RuntimeError):
            await call2

    def test_herd_usage_no_args(self) -> None:
        @later.herd
        async def hax(test: int) -> None:
            """docstring"""
            ...

        # Testing wraps
        self.assertEqual(hax.__name__, "hax")
        self.assertEqual(hax.__doc__, "docstring")
