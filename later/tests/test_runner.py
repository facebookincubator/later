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
import multiprocessing
import os
import threading
import time
import weakref
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from typing import Awaitable, Callable, cast, Iterator
from unittest import TestCase
from unittest.mock import DEFAULT, patch

from later.runner import (
    _close_pooled_loops,
    _get_event_loop,
    _ParkedLoops,
    _thread_local_pool,
    _ThreadLocalPool,
    new_event_loop,
    pause_existing_loop,
    run_nested,
)


class TestPoolShutdown(TestCase):
    def setUp(self) -> None:
        self.pool = _ThreadLocalPool()
        self.registry: weakref.WeakValueDictionary[int, asyncio.AbstractEventLoop] = (
            weakref.WeakValueDictionary()
        )
        self.enterContext(patch("later.runner._thread_local_pool", self.pool))
        self.enterContext(patch("later.runner._pooled_loops", self.registry))
        self.enterContext(patch("later.runner._pool_shutdown", False))
        self.addCleanup(_close_pooled_loops)

    def run_in_forked_process(
        self, target: Callable[[], None], timeout: float = 10
    ) -> None:
        process = multiprocessing.get_context("fork").Process(target=target)
        process.start()
        try:
            process.join(timeout=timeout)
            self.assertEqual(process.exitcode, 0)
        finally:
            if process.is_alive():
                process.kill()
                process.join(timeout=10)
            process.close()

    @contextmanager
    def collect_on_weakref_allocation(self) -> Iterator[None]:
        collect_next = False

        def collect_before_ref(*args: object) -> object:
            nonlocal collect_next
            if collect_next:
                collect_next = False
                gc.collect()
            return DEFAULT

        # Weak-reference allocation can start cyclic GC. Force that timing
        # without relying on the interpreter's GC thresholds.
        with (
            patch("_weakrefset.ref", side_effect=collect_before_ref, wraps=weakref.ref),
            patch(
                "weakref.KeyedRef",
                side_effect=collect_before_ref,
                wraps=weakref.KeyedRef,
            ),
        ):
            collect_next = True
            yield

    @contextmanager
    def finalize_on_weakref_allocation(
        self, callback: Callable[[], None]
    ) -> Iterator[None]:
        gc_enabled = gc.isenabled()
        gc.disable()
        errors: list[Exception] = []
        finalized: list[bool] = []

        class Finalizer:
            def __del__(self) -> None:
                try:
                    callback()
                    finalized.append(True)
                except Exception as error:
                    errors.append(error)

        cycle: list[object] = [Finalizer()]
        cycle.append(cycle)
        del cycle
        try:
            with self.collect_on_weakref_allocation():
                yield
            self.assertEqual(errors, [])
            self.assertEqual(finalized, [True])
        finally:
            if gc_enabled:
                gc.enable()

    def test_reentrant_cleanup_completes(self) -> None:
        def check_child() -> None:
            dirty = asyncio.new_event_loop()
            returned = asyncio.new_event_loop()
            task = dirty.create_task(asyncio.sleep(999))
            try:
                self.pool.return_loop(dirty)
                with self.finalize_on_weakref_allocation(self.pool._cleanup_dirty_loop):
                    self.pool.return_loop(returned)
                self.assertTrue(task.cancelled())
                self.assertIs(self.pool.dirty_loop, returned)
                self.assertIs(self.registry[id(dirty)], dirty)
                self.assertFalse(dirty.is_closed())
            finally:
                _close_pooled_loops()
                dirty.close()
                returned.close()

        self.run_in_forked_process(check_child)

    def test_reentrant_return_during_dirty_ref_allocation(self) -> None:
        inner = asyncio.new_event_loop()
        outer = asyncio.new_event_loop()
        task = inner.create_task(asyncio.sleep(999))
        pool = self.pool
        finalized: list[bool] = []

        class Finalizer:
            def __del__(self) -> None:
                pool.return_loop(inner)
                finalized.append(True)

        def collect_on_outer_ref(loop: asyncio.AbstractEventLoop) -> object:
            if loop is outer:
                gc.collect()
            return DEFAULT

        gc_enabled = gc.isenabled()
        gc.disable()
        try:
            cycle: list[object] = [Finalizer()]
            cycle.append(cycle)
            del cycle
            with patch(
                "later.runner._loop_ref",
                side_effect=collect_on_outer_ref,
                wraps=weakref.ref,
            ):
                pool.return_loop(outer)
            self.assertEqual([True], finalized)
            self.assertTrue(task.cancelled())
            self.assertEqual([inner, outer], list(pool.stack))
            self.assertIs(pool.dirty_loop, outer)
        finally:
            _close_pooled_loops()
            if gc_enabled:
                gc.enable()

    def test_reentrant_return_parks(self) -> None:
        def check_child() -> None:
            inner = asyncio.new_event_loop()
            outer = asyncio.new_event_loop()
            try:
                with self.finalize_on_weakref_allocation(
                    lambda: self.pool.return_loop(inner)
                ):
                    self.pool.return_loop(outer)
                self.assertEqual(list(self.pool.stack), [inner, outer])
                self.assertIs(self.pool.dirty_loop, outer)
                self.assertIs(self.registry[id(inner)], inner)
                self.assertFalse(inner.is_closed())
            finally:
                _close_pooled_loops()
                inner.close()
                outer.close()

        self.run_in_forked_process(check_child)

    def test_reentrant_borrow_reuses(self) -> None:
        def check_child() -> None:
            parked = asyncio.new_event_loop()
            returned = asyncio.new_event_loop()
            borrowed: list[asyncio.AbstractEventLoop] = []

            def borrow() -> None:
                borrowed.append(self.pool.borrow_loop())

            try:
                self.pool.return_loop(parked)
                with self.finalize_on_weakref_allocation(borrow):
                    self.pool.return_loop(returned)
                self.assertEqual(borrowed, [parked])
                self.assertNotIn(id(parked), self.registry)
                self.assertEqual(list(self.pool.stack), [returned])
                self.assertFalse(parked.is_closed())
            finally:
                _close_pooled_loops()
                parked.close()
                returned.close()

        self.run_in_forked_process(check_child)

    def test_finalizer_inside_borrow_completes(self) -> None:
        def check_child() -> None:
            asyncio.set_event_loop(None)
            finalized: list[bool] = []
            errors: list[Exception] = []

            async def noop() -> None:
                await asyncio.sleep(0)

            class FinalizingEntry:
                def __del__(self) -> None:
                    try:
                        run_nested(noop())
                        finalized.append(True)
                    except Exception as error:
                        errors.append(error)

            real = asyncio.new_event_loop()
            try:
                self.pool.return_loop(real)
                entry = FinalizingEntry()
                self.pool.return_loop(cast(asyncio.AbstractEventLoop, entry))
                self.pool.dirty_loop = real
                # Dropping a stale entry's last reference in borrow_loop can
                # invoke its finalizer before the next loop has been claimed.
                self.registry.pop(id(entry))
                del entry
                self.assertIs(self.pool.borrow_loop(), real)
                self.assertEqual(errors, [])
                self.assertEqual(finalized, [True])
            finally:
                _close_pooled_loops()
                real.close()

        self.run_in_forked_process(check_child)

    def test_finalizer_awaiting_executor_work_completes(self) -> None:
        def check_child() -> None:
            asyncio.set_event_loop(None)
            threads_before = set(threading.enumerate())
            finalized: list[asyncio.AbstractEventLoop] = []
            errors: list[Exception] = []

            async def get_loop() -> asyncio.AbstractEventLoop:
                return asyncio.get_running_loop()

            async def finalize() -> asyncio.AbstractEventLoop:
                return await asyncio.to_thread(run_nested, get_loop())

            class FinalizingEntry:
                def __del__(self) -> None:
                    try:
                        finalized.append(run_nested(finalize()))
                    except Exception as error:
                        errors.append(error)

            real = asyncio.new_event_loop()
            try:
                self.pool.return_loop(real)
                entry = FinalizingEntry()
                self.pool.return_loop(cast(asyncio.AbstractEventLoop, entry))
                self.pool.dirty_loop = real
                self.registry.pop(id(entry))
                del entry
                self.assertIs(self.pool.borrow_loop(), real)
                self.assertEqual(errors, [])
                self.assertEqual(len(finalized), 1)
                self.assertIsNot(finalized[0], real)
                workers = set(threading.enumerate()) - threads_before
                _close_pooled_loops()
                # The drain stops the executor, and its worker closes its own
                # loop if it claims it first.
                for thread in workers:
                    thread.join(timeout=10)
                self.assertTrue(finalized[0].is_closed())
                self.assertFalse(real.is_closed())
            finally:
                _close_pooled_loops()
                real.close()

        self.run_in_forked_process(check_child)

    def test_finalizer_does_not_wedge_concurrent_borrowers(self) -> None:
        def check_child() -> None:
            asyncio.set_event_loop(None)
            parked = threading.Event()
            entered = threading.Event()
            borrowed = threading.Event()
            finalized: list[bool] = []
            errors: list[Exception] = []

            async def noop() -> None:
                await asyncio.sleep(0)

            class FinalizingEntry:
                def __del__(self) -> None:
                    try:
                        entered.set()
                        run_nested(noop())
                        # Keep the finalizer active until the other thread borrows.
                        if not borrowed.wait(timeout=10):
                            raise TimeoutError("Concurrent borrower did not finish")
                        finalized.append(True)
                    except Exception as error:
                        errors.append(error)

            def borrow_during_finalization() -> None:
                loop = asyncio.new_event_loop()
                try:
                    self.pool.return_loop(loop)
                    parked.set()
                    self.assertTrue(entered.wait(timeout=10))
                    self.assertIs(self.pool.borrow_loop(), loop)
                    self.assertNotIn(id(loop), self.registry)
                    borrowed.set()
                finally:
                    loop.close()

            real = asyncio.new_event_loop()
            try:
                with ThreadPoolExecutor(1) as executor:
                    future = executor.submit(borrow_during_finalization)
                    self.assertTrue(parked.wait(timeout=10))
                    self.pool.return_loop(real)
                    entry = FinalizingEntry()
                    self.pool.return_loop(cast(asyncio.AbstractEventLoop, entry))
                    self.pool.dirty_loop = real
                    self.registry.pop(id(entry))
                    del entry
                    self.assertIs(self.pool.borrow_loop(), real)
                    future.result(timeout=10)
                self.assertEqual(errors, [])
                self.assertEqual(finalized, [True])
            finally:
                _close_pooled_loops()
                real.close()

        self.run_in_forked_process(check_child, timeout=30)

    def test_close_pooled_loops_survives_finalizer_storm(self) -> None:
        def check_child() -> None:
            asyncio.set_event_loop(None)
            gc.disable()
            attempts = 20
            batch_size = 500
            finalized: list[bool] = []
            errors: list[Exception] = []
            popitem = self.registry.popitem
            collect_next = False

            async def get_loop() -> asyncio.AbstractEventLoop:
                return asyncio.get_running_loop()

            class Finalizer:
                def __del__(self) -> None:
                    try:
                        loop = run_nested(get_loop())
                        finalized.append(loop.is_closed())
                    except Exception as error:
                        errors.append(error)

            def collect_during_pop() -> tuple[int, asyncio.AbstractEventLoop]:
                nonlocal collect_next
                item = popitem()
                if collect_next:
                    collect_next = False
                    gc.collect()
                return item

            for attempt in range(attempts):
                with patch("later.runner._pool_shutdown", False):
                    loops = [asyncio.new_event_loop() for _ in range(batch_size)]
                    try:
                        for loop in loops:
                            self.pool.return_loop(loop)
                        for _ in range(batch_size):
                            cycle: list[object] = [Finalizer()]
                            cycle.append(cycle)
                            del cycle
                        self.assertEqual(len(finalized), attempt * batch_size)
                        self.assertEqual(len(self.registry), batch_size)
                        # Collect only after the drain has claimed its first loop.
                        # Keep the other loops alive so each must be closed.
                        collect_next = True
                        with patch.object(
                            self.registry, "popitem", new=collect_during_pop
                        ):
                            _close_pooled_loops()
                        self.assertEqual(errors, [])
                        self.assertEqual(
                            finalized, [True] * ((attempt + 1) * batch_size)
                        )
                        self.assertTrue(all(loop.is_closed() for loop in loops))
                        self.assertEqual(len(self.registry), 0)
                        self.assertEqual(len(self.pool.stack), 0)
                        self.assertIsNone(self.pool.dirty_loop)
                    finally:
                        for loop in loops:
                            loop.close()

        self.run_in_forked_process(check_child, timeout=120)

    def test_pool_reuses_loops_under_contention(self) -> None:
        def check_child() -> None:
            created: list[int] = []
            worker_count = 32
            start = threading.Barrier(worker_count, timeout=30)

            def counting_new_loop() -> asyncio.AbstractEventLoop:
                loop = new_event_loop()
                created.append(1)
                return loop

            async def noop() -> None:
                await asyncio.sleep(0)

            def hammer(_: int) -> None:
                start.wait()
                for _ in range(100):
                    run_nested(noop())

            with (
                ThreadPoolExecutor(worker_count) as executor,
                patch("later.runner.new_event_loop", side_effect=counting_new_loop),
            ):
                list(executor.map(hammer, range(worker_count)))
            self.assertLessEqual(
                len(created), 64, f"pool churned {len(created)} loops for 32 threads"
            )
            _close_pooled_loops()

        self.run_in_forked_process(check_child, timeout=60)

    def test_run_nested_from_gc_finalizer(self) -> None:
        for use_executor in (False, True):
            with self.subTest(use_executor=use_executor):

                def check_child(with_executor: bool = use_executor) -> None:
                    asyncio.set_event_loop(None)
                    gc.disable()
                    threads_before = set(threading.enumerate())
                    seen: list[asyncio.AbstractEventLoop] = []
                    errors: list[Exception] = []

                    async def get_loop() -> asyncio.AbstractEventLoop:
                        return asyncio.get_running_loop()

                    async def finalize() -> asyncio.AbstractEventLoop:
                        if with_executor:
                            return await asyncio.to_thread(run_nested, get_loop())
                        return run_nested(get_loop())

                    class Finalizer:
                        def __del__(self) -> None:
                            try:
                                seen.append(run_nested(finalize()))
                            except Exception as error:
                                errors.append(error)

                    parked_loop = run_nested(get_loop())
                    cycle: list[object] = [Finalizer()]
                    cycle.append(cycle)
                    del cycle
                    with self.collect_on_weakref_allocation():
                        self.assertIs(run_nested(get_loop()), parked_loop)
                    self.assertEqual(errors, [])
                    self.assertEqual(len(seen), 1)
                    self.assertIs(run_nested(get_loop()), parked_loop)
                    workers = set(threading.enumerate()) - threads_before
                    _close_pooled_loops()
                    # An executor worker closes its own loop if it claims it first.
                    for thread in workers:
                        thread.join(timeout=10)
                    self.assertTrue(parked_loop.is_closed())
                    self.assertTrue(seen[0].is_closed())

                self.run_in_forked_process(check_child)

    def test_run_nested_during_task_cleanup(self) -> None:
        asyncio.set_event_loop(None)
        tasks: list[asyncio.Task[None]] = []

        async def park_task() -> None:
            tasks.append(asyncio.create_task(asyncio.sleep(999)))
            await asyncio.sleep(0)

        async def reenter_on_cancel() -> None:
            try:
                await asyncio.sleep(999)
            finally:
                run_nested(park_task())

        async def start_task() -> None:
            tasks.append(asyncio.create_task(reenter_on_cancel()))
            await asyncio.sleep(0)

        async def outer() -> None:
            run_nested(start_task())

        run_nested(outer())

        self.assertEqual(len(tasks), 2)
        self.assertTrue(all(task.cancelled() for task in tasks))

    def test_close_pooled_loops_closes_parked_loops(self) -> None:
        # A loop parked in the pool must be closed by the drain so it is never
        # garbage-collected while still open (which raises from
        # BaseEventLoop.__del__ at interpreter shutdown). Use an isolated pool so
        # the drain never touches loops other tests parked in the global pool.
        pool = _ThreadLocalPool()
        loop = asyncio.new_event_loop()
        pool.return_loop(loop)
        self.assertIn(loop, pool.stack)
        _close_pooled_loops(pool)
        self.assertTrue(loop.is_closed())
        self.assertEqual(len(pool.stack), 0)
        self.assertIsNone(pool.dirty_loop)

    def test_close_pooled_loops_swallows_close_errors(self) -> None:
        # One loop failing to close must not stop the drain from closing the rest.
        class _RaisingLoop:
            def is_running(self) -> bool:
                return False

            def is_closed(self) -> bool:
                return False

            def close(self) -> None:
                raise RuntimeError("boom")

        pool = _ThreadLocalPool()
        good = asyncio.new_event_loop()
        pool.stack.append(cast(asyncio.AbstractEventLoop, _RaisingLoop()))
        pool.stack.append(good)
        _close_pooled_loops(pool)
        self.assertTrue(good.is_closed())
        self.assertEqual(len(pool.stack), 0)

    def test_close_pooled_loops_defaults_to_global_pool(self) -> None:
        loop = self.pool.borrow_loop()
        self.pool.return_loop(loop)

        _close_pooled_loops()

        self.assertTrue(loop.is_closed())
        self.assertEqual(len(self.pool.stack), 0)
        self.assertIsNone(self.pool.dirty_loop)
        self.assertEqual(len(self.registry), 0)

    def test_close_pooled_loops_closes_worker_thread_loops(self) -> None:
        # The main-thread atexit drain cannot see worker-local pools. Their loops
        # must still close before GC tears down sockets and makes loop.__del__ fail.
        worker_count = 3
        barrier = threading.Barrier(worker_count, timeout=10)

        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        def park_loop() -> asyncio.AbstractEventLoop:
            loop = run_nested(get_loop())
            barrier.wait()
            return loop

        # Drain while the workers are alive: one that exits closes its own loops.
        with ThreadPoolExecutor(worker_count) as executor:
            loops = list(executor.map(lambda _: park_loop(), range(worker_count)))

            self.assertEqual(worker_count, len(set(loops)))
            self.assertTrue(all(not loop.is_closed() for loop in loops))

            _close_pooled_loops()

            self.assertTrue(all(loop.is_closed() for loop in loops))

    def run_in_thread(self, target: Callable[[], None]) -> None:
        errors: list[Exception] = []

        def run() -> None:
            try:
                target()
            except Exception as error:
                errors.append(error)

        thread = threading.Thread(target=run)
        thread.start()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        if errors:
            raise errors[0]

    def test_thread_exit_closes_parked_loops(self) -> None:
        # Parked loops sit in reference cycles. Unless the thread closes them as
        # it exits, they keep their file descriptors until cyclic GC, which can
        # finalize their self-pipe sockets before BaseEventLoop.__del__ runs.
        loops: list[asyncio.AbstractEventLoop] = []

        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        async def nested() -> None:
            loops.append(asyncio.get_running_loop())
            loops.append(run_nested(get_loop()))

        gc_enabled = gc.isenabled()
        gc.disable()
        try:
            self.run_in_thread(lambda: run_nested(nested()))
            self.assertEqual(2, len(set(loops)))
            self.assertTrue(all(loop.is_closed() for loop in loops))
            self.assertEqual(0, len(self.registry))
        finally:
            if gc_enabled:
                gc.enable()

    def test_thread_exit_shuts_down_default_executor(self) -> None:
        def check_child() -> None:
            gc.disable()
            loops: list[asyncio.AbstractEventLoop] = []
            workers: list[threading.Thread] = []

            async def use_executor() -> None:
                loop = asyncio.get_running_loop()
                loops.append(loop)
                workers.append(
                    await loop.run_in_executor(None, threading.current_thread)
                )

            try:
                self.run_in_thread(lambda: run_nested(use_executor()))
                self.assertEqual(1, len(workers))
                # close() requests shutdown without waiting for the worker.
                workers[0].join(timeout=10)
                self.assertFalse(workers[0].is_alive())
                self.assertTrue(loops[0].is_closed())
                self.assertEqual(0, len(self.registry))
            finally:
                for loop in loops:
                    loop.close()
                for worker in workers:
                    worker.join(timeout=10)

        self.run_in_forked_process(check_child, timeout=30)

    def test_thread_exit_does_not_run_task_cleanup(self) -> None:
        def check_child() -> None:
            tasks: list[asyncio.Task[None]] = []
            stacks: list[weakref.ReferenceType[_ParkedLoops]] = []
            cancelled: list[threading.Thread] = []
            messages: list[str] = []
            threads_before = set(threading.enumerate())

            async def noop() -> None:
                pass

            async def pending() -> None:
                try:
                    await asyncio.sleep(999)
                except asyncio.CancelledError:
                    cancelled.append(threading.current_thread())
                    run_nested(noop())
                    raise

            async def start() -> None:
                loop = asyncio.get_running_loop()
                loop.set_exception_handler(
                    lambda loop, context: messages.append(context["message"])
                )
                tasks.append(asyncio.create_task(pending()))
                await asyncio.sleep(0)

            def target() -> None:
                run_nested(start())
                stacks.append(weakref.ref(self.pool.stack))

            try:
                self.run_in_thread(target)
                self.assertTrue(tasks[0].get_loop().is_closed())
                self.assertFalse(tasks[0].done())
                self.assertEqual([], cancelled)
                self.assertIsNone(stacks[0]())
                self.assertEqual(threads_before, set(threading.enumerate()))
            finally:
                while tasks:
                    if (coro := tasks.pop().get_coro()) is not None:
                        coro.close()
                gc.collect()
            # Pending tasks retain the pre-existing warning, not cancellation.
            self.assertEqual(["Task was destroyed but it is pending!"], messages)

        self.run_in_forked_process(check_child)

    def test_thread_exit_discards_queued_callbacks(self) -> None:
        called: list[bool] = []
        released: list[bool] = []
        loops: list[asyncio.AbstractEventLoop] = []

        class Callback:
            def __call__(self) -> None:
                called.append(True)

            def __del__(self) -> None:
                released.append(True)

        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        def target() -> None:
            loop = run_nested(get_loop())
            loops.append(loop)
            loop.call_soon(Callback())
            loop.call_later(999, Callback())

        self.run_in_thread(target)
        self.assertEqual([], called)
        self.assertEqual([True, True], released)
        self.assertTrue(loops[0].is_closed())

    def test_thread_exit_rejects_finalizer_reentry(self) -> None:
        errors: list[str] = []
        loops: list[asyncio.AbstractEventLoop] = []
        stacks: list[weakref.ReferenceType[_ParkedLoops]] = []

        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        class Callback:
            def __init__(self, stack: _ParkedLoops) -> None:
                self.stack = stack

            def __call__(self) -> None:
                errors.append("queued callback ran")

            def __del__(self) -> None:
                # A nested stack close must leave the outer guard in place.
                del self.stack
                coro = get_loop()
                try:
                    run_nested(coro)
                except RuntimeError as error:
                    errors.append(str(error))
                finally:
                    coro.close()

        def target() -> None:
            loop = run_nested(get_loop())
            inner_loop = asyncio.new_event_loop()
            loops.extend([loop, inner_loop])
            self.registry[id(inner_loop)] = inner_loop
            inner = _ParkedLoops()
            inner.append(inner_loop)
            stacks.extend([weakref.ref(self.pool.stack), weakref.ref(inner)])
            loop.call_soon(Callback(inner))

        self.run_in_thread(target)
        self.assertEqual(
            ["Cannot run_nested while closing a thread's parked loops"], errors
        )
        self.assertTrue(all(loop.is_closed() for loop in loops))
        self.assertTrue(all(ref() is None for ref in stacks))
        self.assertEqual(0, len(self.registry))
        # Returning from the outer close removes the guard.
        self.assertFalse(run_nested(get_loop()).is_closed())

    def test_thread_exit_rejects_handler_finalizer_reentry(self) -> None:
        def check_child() -> None:
            gc.disable()
            errors: list[str] = []
            stacks: list[weakref.ReferenceType[_ParkedLoops]] = []

            async def noop() -> None:
                pass

            class Handler:
                def __call__(
                    self, loop: asyncio.AbstractEventLoop, context: dict[str, object]
                ) -> None:
                    errors.append("exception handler ran")

                def __del__(self) -> None:
                    coro = noop()
                    try:
                        run_nested(coro)
                        stacks.append(weakref.ref(self_pool.stack))
                    except RuntimeError as error:
                        errors.append(str(error))
                    finally:
                        coro.close()

            self_pool = self.pool

            async def install() -> None:
                asyncio.get_running_loop().set_exception_handler(Handler())

            def target() -> None:
                run_nested(install())
                stacks.append(weakref.ref(self_pool.stack))

            # Do not retain the loop: its handler must be released by teardown,
            # not later on the main thread or during cyclic GC.
            self.run_in_thread(target)
            self.assertEqual(
                ["Cannot run_nested while closing a thread's parked loops"], errors
            )
            self.assertEqual(1, len(stacks))
            self.assertIsNone(stacks[0]())
            self.assertEqual(0, len(self.registry))

        self.run_in_forked_process(check_child)

    def test_thread_exit_continues_after_close_error(self) -> None:
        class RaisingLoop:
            def close(self) -> None:
                raise RuntimeError("boom")

        loop = asyncio.new_event_loop()
        bad = cast(asyncio.AbstractEventLoop, RaisingLoop())
        self.registry[id(loop)] = loop
        self.registry[id(bad)] = bad
        stack = _ParkedLoops()
        stack.extend([loop, bad])
        del stack
        self.assertTrue(loop.is_closed())
        self.assertEqual(0, len(self.registry))

    def test_forked_child_leaves_inherited_parked_loops_open(self) -> None:
        # The loops parked by the parent's other threads still serve the parent.
        loop = asyncio.new_event_loop()
        self.registry[id(loop)] = loop
        stack = _ParkedLoops()
        stack.append(loop)
        stack.pid += 1
        del stack
        self.assertFalse(loop.is_closed())
        self.assertIs(self.registry[id(loop)], loop)
        loop.close()

    def test_thread_exit_skips_claimed_loops(self) -> None:
        # A loop whose registry entry another owner claimed is left to it.
        parked: list[asyncio.AbstractEventLoop] = []

        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        def target() -> None:
            parked.append(run_nested(get_loop()))
            self.registry.pop(id(parked[0]))

        self.run_in_thread(target)
        self.assertFalse(parked[0].is_closed())
        parked[0].close()

    def test_close_pooled_loops_skips_loop_being_cleaned(self) -> None:
        dirty_loop = asyncio.new_event_loop()
        returned_loop = asyncio.new_event_loop()
        self.addCleanup(dirty_loop.close)
        self.addCleanup(returned_loop.close)
        cleanup_started = threading.Event()
        resume_cleanup = threading.Event()
        run_until_complete = dirty_loop.run_until_complete

        def pause_after_run(awaitable: Awaitable[object]) -> object:
            result = run_until_complete(awaitable)
            if not cleanup_started.is_set():
                cleanup_started.set()
                if not resume_cleanup.wait(timeout=10):
                    raise TimeoutError("Timed out waiting to resume loop cleanup")
            return result

        def bury_dirty_loop() -> None:
            self.pool.return_loop(dirty_loop)
            self.pool.return_loop(returned_loop)

        with (
            ThreadPoolExecutor(1) as executor,
            patch.object(dirty_loop, "run_until_complete", side_effect=pause_after_run),
        ):
            future = executor.submit(bury_dirty_loop)
            try:
                self.assertTrue(cleanup_started.wait(timeout=10))
                _close_pooled_loops()
                self.assertFalse(dirty_loop.is_closed())
            finally:
                resume_cleanup.set()
            future.result(timeout=10)

        self.assertTrue(dirty_loop.is_closed())
        self.assertTrue(returned_loop.is_closed())

    def test_return_loop_after_shutdown_does_not_reuse_closed_loop(self) -> None:
        loop = self.pool.borrow_loop()
        self.pool.return_loop(loop)
        with ThreadPoolExecutor(1) as executor:
            executor.submit(_close_pooled_loops).result(timeout=10)
        self.assertTrue(loop.is_closed())

        returned_loop = asyncio.new_event_loop()
        self.pool.return_loop(returned_loop)
        self.assertNotIn(id(loop), self.registry)
        self.assertTrue(returned_loop.is_closed())
        self.assertEqual(len(self.pool.stack), 0)
        self.assertIsNone(self.pool.dirty_loop)
        replacement = self.pool.borrow_loop()
        self.addCleanup(replacement.close)
        self.assertFalse(replacement.is_closed())

    def test_shutdown_during_loop_publication(self) -> None:
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        publishing = threading.Event()
        resume = threading.Event()

        def pause_publication(obj: object, *args: object) -> object:
            if obj is loop:
                publishing.set()
                if not resume.wait(timeout=10):
                    raise TimeoutError("Timed out waiting to publish loop")
            return DEFAULT

        with (
            ThreadPoolExecutor(1) as executor,
            patch(
                "weakref.KeyedRef",
                side_effect=pause_publication,
                wraps=weakref.KeyedRef,
            ),
        ):
            future = executor.submit(self.pool.return_loop, loop)
            try:
                self.assertTrue(publishing.wait(timeout=10))
                _close_pooled_loops()
                self.assertFalse(loop.is_closed())
            finally:
                resume.set()
            future.result(timeout=10)

        self.assertTrue(loop.is_closed())
        self.assertEqual(len(self.registry), 0)

    def test_return_loop_discards_closed_dirty_loop(self) -> None:
        closed_loop = self.pool.borrow_loop()
        self.pool.return_loop(closed_loop)
        closed_loop.close()

        loop = asyncio.new_event_loop()
        self.pool.return_loop(loop)

        self.assertNotIn(id(closed_loop), self.registry)
        self.assertIn(id(loop), self.registry)

    def test_fork_discards_worker_thread_loops(self) -> None:
        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        def check_child() -> None:
            self.assertEqual(len(self.registry), 0)
            _close_pooled_loops()
            self.assertFalse(loop.is_closed())

        # Fork while the worker is alive: one that exits closes its own loops.
        with ThreadPoolExecutor(1) as executor:
            loop = executor.submit(run_nested, get_loop()).result(timeout=10)
            self.run_in_forked_process(check_child)
            self.assertIn(id(loop), self.registry)
            self.assertFalse(loop.is_closed())

    def test_fork_starts_fresh_pool_after_shutdown(self) -> None:
        _close_pooled_loops()

        def check_child() -> None:
            loop = self.pool.borrow_loop()
            self.pool.return_loop(loop)
            self.assertFalse(loop.is_closed())
            self.assertIn(id(loop), self.registry)
            _close_pooled_loops()

        self.run_in_forked_process(check_child)
        loop = self.pool.borrow_loop()
        self.pool.return_loop(loop)
        self.assertTrue(loop.is_closed())


class TestRunner(TestCase):
    def setUp(self) -> None:
        # Setup a default loop for the test
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.addCleanup(self.cleanup)

    def cleanup(self) -> None:
        # This cleans up the stack of nested loops
        for loop in _thread_local_pool.stack:
            loop.close()
        _thread_local_pool.stack.clear()
        _thread_local_pool.dirty_loop = None
        self.loop.close()
        asyncio.set_event_loop(None)

    def test_simple_run_with_nesting(self) -> None:
        """
        This tests the expected behavior of the run_nested function.
        and proves its management of the event loops.
        """

        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        async def coro(val: int) -> int:
            return val

        async def nested(val: int) -> int:
            return run_nested(coro(val))

        set_loop = _get_event_loop()
        loop = run_nested(get_loop())
        if set_loop is not None:
            # While default loops are a thing, this should be true
            self.assertEqual(set_loop, loop)

        # we don't store existing loops only use them.
        self.assertEqual(len(_thread_local_pool), 0)

        self.assertEqual(run_nested(nested(4)), 4)
        self.assertEqual(len(_thread_local_pool), 1)

        self.assertNotIn(_get_event_loop(), _thread_local_pool.stack)
        # This should match, because the second loop was borrowed
        # from the pool and previous loop was restored.
        self.assertEqual(id(set_loop), id(_get_event_loop()))

        # Lets use the standard run method because it blows away the default loop
        self.assertEqual(asyncio.run(coro(5)), 5)
        self.assertEqual(len(_thread_local_pool), 1)
        loop = run_nested(get_loop())

        self.assertEqual(run_nested(coro(3)), 3)
        self.assertEqual(len(_thread_local_pool), 1)

        self.assertEqual(asyncio.run(nested(3)), 3)
        self.assertEqual(len(_thread_local_pool), 1)

        self.assertEqual(run_nested(coro(3)), 3)
        self.assertEqual(len(_thread_local_pool), 1)

        self.assertEqual(run_nested(nested(4)), 4)
        self.assertEqual(len(_thread_local_pool), 2)

        self.assertEqual(loop, run_nested(get_loop()))
        self.assertEqual(len(_thread_local_pool), 2)

        self.assertEqual(run_nested(nested(4)), 4)
        self.assertEqual(len(_thread_local_pool), 2)

        # Because we use asyncio.run the loop should be None
        self.assertEqual(None, _get_event_loop())

    def test_deep_nesting(self) -> None:
        """
        This shows that the nested system can go quite deep if need be
        """

        async def go_deep(depth: int) -> int:
            if depth < 10:
                return run_nested(go_deep(depth + 1))
            return 10

        self.assertEqual(run_nested(go_deep(1)), 10)
        # First loop already existed so we only have 9 in the freelist
        self.assertEqual(len(_thread_local_pool), 9)

    def test_get_event_loop_threads(self) -> None:
        """
        Loops are not portable across threads. Make sure we don't leak them.
        """
        self.loop.close()

        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        loop: asyncio.AbstractEventLoop = run_nested(get_loop())

        async def _check_loop() -> None:
            self.assertNotEqual(loop, asyncio.get_running_loop())

        def check() -> None:
            self.assertEqual(len(_thread_local_pool), 0)
            run_nested(_check_loop())
            self.assertEqual(len(_thread_local_pool), 1)

        futs: list[Future] = []
        self.assertEqual(len(_thread_local_pool), 1)
        with ThreadPoolExecutor(5) as executor:
            for _ in range(25):
                futs.append(executor.submit(check))
            wait(futs)
        self.assertEqual(len(_thread_local_pool), 1)
        self.assertEqual(loop, run_nested(get_loop()))

    def test_fork(self) -> None:
        """
        Loops are not portable across processes. Make sure we don't leak them.
        This tests the worst possible case where the fork happens in the yield
        statement of the _get_ready_loop context manager
        """

        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        async def nested() -> None:
            run_nested(get_loop())

        # Blow away the default loop
        asyncio.run(asyncio.sleep(0))

        self.assertEqual(len(_thread_local_pool), 0)
        loop: asyncio.AbstractEventLoop = run_nested(get_loop())
        self.assertEqual(len(_thread_local_pool), 1)
        run_nested(nested())
        self.assertEqual(len(_thread_local_pool), 2)

        async def _fork_in_running_loop() -> int:
            return os.fork()

        pid = run_nested(_fork_in_running_loop())
        if pid == 0:
            # Child, after the fork there should be no loops
            self.assertEqual(len(_thread_local_pool), 0)
            # So we don't write any testing output to confuse testx
            # If everything passes above this test case will pass.
            os._exit(0)
        else:
            # parent
            _, result = os.waitpid(pid, 0)
            self.assertEqual(result, 0)
            self.assertEqual(len(_thread_local_pool), 2)
            self.assertEqual(loop, run_nested(get_loop()))
            self.assertEqual(len(_thread_local_pool), 2)

    def test_is_already_running(self) -> None:
        """
        If for some reason a person takes a loop from run_nested and runs it
        it should be removed from the pool
        """

        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        async def coro() -> int:
            return 5

        async def nested() -> int:
            return run_nested(coro())

        loop: asyncio.AbstractEventLoop = run_nested(get_loop())
        run_nested(nested())
        self.assertEqual(len(_thread_local_pool), 1)
        self.assertEqual(5, loop.run_until_complete(nested()))
        self.assertEqual(len(_thread_local_pool), 1)
        loop.close()

    def test_is_closed(self) -> None:
        """
        What if somebody closes the loop
        """
        # Blow away the default loop if it exists
        asyncio.run(asyncio.sleep(0))

        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        async def coro() -> int:
            return 5

        loop: asyncio.AbstractEventLoop = run_nested(get_loop())
        loop.close()
        self.assertEqual(len(_thread_local_pool), 1)
        self.assertEqual(5, run_nested(coro()))
        self.assertEqual(len(_thread_local_pool), 1)
        self.assertIsNot(loop, run_nested(get_loop()))

    def test_task_factory_copy_from_running_loop(self) -> None:
        """
        This is a cut out for folly_context it uses task_factories to insure the folly context object is updated
        And there is an existing feature in `await_sync` that copies the task factory from a running loop.
        """

        async def coro() -> None:
            loop = asyncio.get_running_loop()
            self.assertIs(loop.get_task_factory(), asyncio.eager_task_factory)

        async def nested() -> None:
            loop = asyncio.get_running_loop()
            self.assertIsNone(loop.get_task_factory())
            loop.set_task_factory(asyncio.eager_task_factory)
            self.assertIsNotNone(loop.get_task_factory())
            return run_nested(coro())

        asyncio.run(nested())

    def test_set_loop_different_from_run_loop(self) -> None:
        """
        If a loop is set before calling run_nested, it should be used
        even if a different loop is running
        """
        # self.loop is the first loop we will run

        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        async def nested() -> None:
            new_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(new_loop)

            self.assertEqual(id(run_nested(get_loop())), id(new_loop))
            new_loop.close()

        self.assertEqual(id(run_nested(get_loop())), id(self.loop))
        run_nested(nested())
        # We don't do anything with set loops anymore.
        # nested set a new loop and they closed it.
        self.assertNotEqual(id(_get_event_loop()), id(self.loop))
        loop = _get_event_loop()
        self.assertTrue(loop is not None and loop.is_closed())

        self.assertEqual(len(_thread_local_pool), 0)

    def test_use_existing_loop(self) -> None:
        """
        If a new loop is created by the caller of await_sync and set as the current loop, await_sync will use it
        """
        # Create a new loop and set it as the current loop
        loop = _get_event_loop()
        assert loop is not None

        async def loop_match() -> None:
            self.assertEqual(
                id(loop), id(asyncio.get_running_loop()), "Loop should match"
            )

        run_nested(loop_match())
        self.assertEqual(len(_thread_local_pool), 0)

    def test_created_loops_dont_leak_loops(self) -> None:
        """
        If a loop is barrowed from the pool, it doesn't stay set after run_nested returns
        """
        # Get rid of the existing loop if it exists
        self.loop.close()

        async def nested() -> None:
            self.assertEqual(len(_thread_local_pool), 0)
            running = asyncio.get_running_loop()
            run_nested(asyncio.sleep(0))
            self.assertEqual(len(_thread_local_pool), 1)
            # run_nested borrows a loop from the pool but must not leave it as
            # the running loop; we should still be on nested's own loop.
            self.assertEqual(running, asyncio.get_running_loop())

        run_nested(nested())
        self.assertEqual(len(_thread_local_pool), 2)
        self.assertNotIn(_get_event_loop(), _thread_local_pool.stack)

    def test_created_loops_get_cleaned_up(self) -> None:
        """
        If a loop are created in the pool, tasks are cleaned up after the loop is burried in the pool
        """
        # Get rid of the existing loop if it exists
        self.loop.close()

        async def bad_coro() -> None:
            try:
                await asyncio.sleep(9999)
            except asyncio.CancelledError:
                raise TypeError("Bad Type")

        async def very_bad_coro(count: int) -> None:
            for i in range(count):
                try:
                    await asyncio.sleep(9999)
                except asyncio.CancelledError:
                    if i == count - 1:
                        return

        async def make_task() -> tuple[
            list[asyncio.Task[None]], asyncio.AbstractEventLoop
        ]:
            tasks = [
                # good cancellation citizen
                asyncio.create_task(asyncio.sleep(9999)),
                # Raises a different exception than Cancellation
                asyncio.create_task(bad_coro()),
                # returns instead of raising Cancellation
                asyncio.create_task(very_bad_coro(1)),
                # Never finishes
                asyncio.create_task(very_bad_coro(2)),
            ]
            loop = asyncio.get_running_loop()
            await asyncio.sleep(0)  # Insure it starts
            return tasks, loop

        async def nested() -> tuple[
            list[asyncio.Task[None]], asyncio.AbstractEventLoop
        ]:
            return run_nested(make_task())

        # Burying the nested loop reports the misbehaving tasks through the
        # asyncio logger; capture and check those three expected messages
        # instead of printing them.
        with self.assertLogs("asyncio", level="ERROR") as logs:
            tasks, loop = run_nested(nested())

        messages = "\n".join(logs.output)
        self.assertIn("unhandled exception during task cancellation", messages)
        self.assertIn("failed to raise a asyncio.CancelledError", messages)
        self.assertIn("task did not cancel after runner.cancel_all_tasks()", messages)

        self.assertEqual(len(asyncio.all_tasks(loop)), 1)
        self.assertTrue(tasks[0].cancelled())
        self.assertTrue(tasks[1].exception() is not None and not tasks[1].cancelled())
        # Will get cancelled again when the cleanup cancels
        self.assertTrue(tasks[2].done() and not tasks[2].cancelled())
        self.assertFalse(tasks[3].done())

        self.assertEqual(len(_thread_local_pool), 2)

    def test_pause_existing_loop_is_noop_without_running_loop(self) -> None:
        # run_nested only enters pause_existing_loop when a loop is running; with
        # nothing running the context manager must be a harmless no-op.
        ran = False
        with pause_existing_loop():
            ran = True
        self.assertTrue(ran)

    def test_running_loop_in_pool(self) -> None:
        async def get_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        async def nested() -> None:
            run_nested(asyncio.sleep(0))

        self.loop.close()
        # Lets get a loop from the pool
        loop = run_nested(get_loop())
        self.assertEqual(len(_thread_local_pool), 1)
        loop.run_until_complete(nested())
        self.assertNotIn(loop, _thread_local_pool.stack)
        self.assertEqual(len(_thread_local_pool), 1)
        self.assertIsNot(loop, run_nested(get_loop()))
        self.assertEqual(len(_thread_local_pool), 1)
        loop.close()

    def test_default_executor_still_works(self) -> None:
        async def use_executor() -> None:
            loop = asyncio.get_running_loop()
            f1 = loop.run_in_executor(None, time.sleep, 0.01)
            f2 = loop.run_in_executor(None, time.sleep, 0)
            await asyncio.gather(f1, f2)

        async def nested() -> None:
            # Since cleanup only happens when a loop is burried we to nest 1 level
            run_nested(use_executor())
            run_nested(use_executor())

        self.loop.close()
        run_nested(nested())
        run_nested(nested())
        run_nested(nested())

    def test_do_not_allow_nested_loops(self) -> None:
        """
        This tests that we don't allow nested loops, when asked
        """
        import later.runner as runner

        runner.ALLOW_NESTED_LOOPS = False
        self.addCleanup(setattr, runner, "ALLOW_NESTED_LOOPS", True)

        async def nested() -> None:
            run_nested(asyncio.sleep(0))

        with self.assertRaises(RuntimeError):
            run_nested(nested())

    def test_task_factory_not_inherited_across_borrows(self) -> None:
        """
        A loop returned to the pool must not carry a previous borrower's task
        factory into the next, unrelated run_nested call.
        """
        # Force every run to borrow from the pool.
        self.loop.close()

        # Seed the pool with loops while an eager task factory is set on the
        # running loop, so a borrowed loop picks it up and is returned dirty.
        async def seed() -> None:
            asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
            run_nested(asyncio.sleep(0))

        run_nested(seed())

        # A later run whose running loop has no factory must observe no factory,
        # both on the loop it runs on and on any loop it borrows.
        seen: list[object] = []

        async def record_inner() -> None:
            seen.append(asyncio.get_running_loop().get_task_factory())

        async def driver() -> None:
            self.assertIsNone(asyncio.get_running_loop().get_task_factory())
            run_nested(record_inner())

        run_nested(driver())
        self.assertEqual(seen, [None])
