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

"""
This module provides a pool of event loops like IG does so we create the least number of loops.
And provides some primatives for supporting nested loops.
"""

from __future__ import annotations

import asyncio
import asyncio.events
import asyncio.events as asyncio_events
import atexit
import logging
import os
import threading
import weakref
from asyncio import AbstractEventLoop
from asyncio.events import (
    _get_running_loop as get_running_loop,
    _set_running_loop,
    new_event_loop,
)
from collections import deque
from contextlib import contextmanager
from os import getpid
from typing import Awaitable, Iterator, TypeVar
from weakref import ref as _loop_ref

__all__: list[str] = ["run_nested"]

T = TypeVar("T")
ALLOW_NESTED_LOOPS: bool = os.environ.get("ALLOW_NESTED_LOOPS", "1") == "1"
logger: logging.Logger = logging.getLogger(__name__)
PID: int = getpid()
_pooled_loops: weakref.WeakValueDictionary[int, AbstractEventLoop] = (
    weakref.WeakValueDictionary()
)
_pool_shutdown: bool = False
# Unlike the shutdown registry, this also tracks borrowed and cleaning loops.
_live_loops: weakref.WeakValueDictionary[int, AbstractEventLoop] = (
    weakref.WeakValueDictionary()
)
_fork_captures: dict[int, dict[int, AbstractEventLoop]] = {}


class _ForkState(threading.local):
    def __init__(self) -> None:
        self.stack: list[dict[int, AbstractEventLoop]] = []


_fork_state = _ForkState()
_inherited_loops: list[AbstractEventLoop] = []

try:  # pragma: no cover
    # pyre-ignore[21]: Suppress error that type checker can't import these
    from uvloop import Loop as uvloop  # @manual
except ImportError:
    uvloop = type(None)

try:  # pragma: no cover
    # pyre-ignore[21]: Suppress error that type checker can't import these
    from ig_uvloop.loop import Loop as ig_uvloop  # @manual
except ImportError:
    ig_uvloop = type(None)


def cancel_all_tasks(
    loop: AbstractEventLoop,
    timeout: float = 0.1,  # 100ms should be enough
) -> None:
    to_cancel = asyncio.all_tasks(loop)
    if not to_cancel:
        return

    for task in to_cancel:
        task.cancel()

    loop.run_until_complete(
        asyncio.wait(
            to_cancel,
            timeout=timeout,
        )
    )

    for task in to_cancel:
        if task.cancelled():
            continue

        if task.done():
            if task.exception() is not None:
                loop.call_exception_handler(
                    {
                        "message": "unhandled exception during task cancellation in runner.cancel_all_tasks()",
                        "exception": task.exception(),
                        "task": task,
                    }
                )

            else:
                loop.call_exception_handler(
                    {
                        "message": "failed to raise a asyncio.CancelledError when cancelled in runner.cancel_all_tasks()",
                        "task": task,
                    }
                )
        else:
            loop.call_exception_handler(
                {
                    "message": "task did not cancel after runner.cancel_all_tasks()",
                    "task": task,
                }
            )


_closing_threads: set[int] = set()


class _ParkedLoops(deque[AbstractEventLoop]):
    """A thread's parked loops. Close their resources when the thread exits,
    rather than leaving their reference cycles to cyclic GC."""

    def __init__(self) -> None:
        super().__init__()
        self.pid: int = getpid()

    def __del__(self) -> None:
        # Other threads' locals disappear in the child before our at-fork hook
        # updates PID. Use getpid() so closing inherited loops cannot unregister
        # the parent's I/O. An empty stack need not read any shutdown globals.
        if not self or self.pid != getpid():
            return
        ident = threading.get_ident()
        marked_here = ident not in _closing_threads
        _closing_threads.add(ident)
        loop = None
        try:
            while self:
                loop = self.pop()
                if _pooled_loops.pop(id(loop), None) is None:
                    continue
                # Thread-state teardown must not drive task/asyncgen cleanup: on
                # 3.12 asyncio can recreate an already-cleared thread-state dict.
                # close() releases the loop's FDs and requests executor shutdown.
                try:
                    loop.close()
                except Exception:
                    # One close failure must not strand the remaining loops.
                    pass
        finally:
            # Dropping the last loop reference can finalize its handler/factory.
            del loop
            if marked_here:
                _closing_threads.discard(ident)


class _ThreadLocalPool(threading.local):
    stack: _ParkedLoops
    _dirty_loop: weakref.ReferenceType[AbstractEventLoop] | None = None

    def __init__(self) -> None:
        self.stack = _ParkedLoops()
        self.dirty_loop = None

    @property
    def dirty_loop(self) -> AbstractEventLoop | None:
        ref = self._dirty_loop
        return None if ref is None else ref()

    @dirty_loop.setter
    def dirty_loop(self, loop: AbstractEventLoop | None) -> None:
        # The stack owns parked loops. A second strong TLS reference would
        # release loop-owned finalizers after the stack's close guard is gone.
        self._dirty_loop = None if loop is None else _loop_ref(loop)

    def atFork(self) -> None:  # pragma: no cover
        # Fork, all kids out of the pool
        self.stack = _ParkedLoops()
        self.dirty_loop = None
        global PID
        PID = getpid()

    @staticmethod
    def cleanup_loop(loop: AbstractEventLoop) -> None:
        # Clean the loop
        if not isinstance(loop, (ig_uvloop, uvloop)):
            # If its not uvloop we can cleanup asyncgens
            loop.run_until_complete(loop.shutdown_asyncgens())
            # pyre-ignore[16]: Suppress error that shutdown_asyncgens was called
            loop._asyncgens_shutdown_called = False
            cancel_all_tasks(loop)
            # Lets throw away the default executor if it exists
            # pyrefly: ignore [missing-attribute]
            if (executor := loop._default_executor) is not None:
                executor.shutdown(wait=False, cancel_futures=True)
                # pyrefly: ignore [missing-attribute]
                loop._default_executor = None
        else:  # pragma: no cover
            cancel_all_tasks(loop)

    def _cleanup_dirty_loop(self) -> None:
        """Clean the dirty loop without exposing it to the shutdown drain."""
        while (loop := self.dirty_loop) is not None:
            claimed = _pooled_loops.pop(id(loop), None)
            if self.dirty_loop is loop:
                self.dirty_loop = None
            if claimed is None or loop.is_closed() or loop.is_running():
                continue
            try:
                _ThreadLocalPool.cleanup_loop(loop)
            finally:
                _pooled_loops[id(loop)] = loop
                if _pool_shutdown and _pooled_loops.pop(id(loop), None) is not None:
                    _close_loop(loop)

    def return_loop(self, loop: AbstractEventLoop) -> None:
        "Give a loop back to the pool"
        # Publishing can run GC finalizers that reenter the pool. Clean any loops
        # they leave dirty before burying them beneath this one.
        _track_loop(loop)
        _pooled_loops[id(loop)] = loop
        dirty_ref = _loop_ref(loop)
        self._cleanup_dirty_loop()
        self.stack.append(loop)
        self._dirty_loop = dirty_ref
        # A return racing with the shutdown drain may publish after it finishes.
        # Either this pop or the drain's popitem claims responsibility for closing.
        if _pool_shutdown:
            claimed = _pooled_loops.pop(id(loop), None)
            self.stack.clear()
            self.dirty_loop = None
            if claimed is not None:
                _close_loop(loop)

    def borrow_loop(self) -> AbstractEventLoop:
        "Returns a loop 'borrowed' from the pool, order LIFO"
        stack = self.stack
        while True:
            try:
                loop = stack.pop()
            except IndexError:
                loop = new_event_loop()
                _track_loop(loop)
                return loop
            # WeakValueDictionary.pop removes the underlying integer-keyed dict
            # entry atomically, including on free-threaded Python. No Python lock
            # may span allocations: GC finalizers can themselves call run_nested.
            claimed = _pooled_loops.pop(id(loop), None)
            if loop is self.dirty_loop:
                self.dirty_loop = None
            if claimed is None:
                continue
            if loop.is_running():
                logger.error("Running eventloop in pool, discarding")
                continue
            if loop.is_closed():
                logger.error("Closed eventloop in pool, discarding")
                continue
            return loop

    def __len__(self) -> int:
        """This is mostly for unittest to quickly see the loop count"""
        return len(self.stack)


_thread_local_pool: _ThreadLocalPool = _ThreadLocalPool()


def _track_loop(loop: AbstractEventLoop) -> None:
    _live_loops[id(loop)] = loop
    # Publish first: a concurrent capture either sees the weak entry or is
    # already in this copy. Each capture has its own lifetime.
    for capture in _fork_captures.copy().values():
        capture[id(loop)] = loop


# At fork, reinitialize the `_thread_local_pool` so it is useable in the child
if hasattr(os, "register_at_fork"):

    def _before_fork() -> None:  # pragma: no cover
        capture: dict[int, AbstractEventLoop] = {}
        _fork_state.stack.append(capture)
        _fork_captures[id(capture)] = capture
        # Copy weak references before dereferencing: callbacks and other threads
        # may change the inventory while we promote its entries to strong refs.
        for ref in _live_loops.valuerefs():
            if (loop := ref()) is not None:
                capture[id(loop)] = loop

    def _after_fork_in_parent() -> None:  # pragma: no cover
        capture = _fork_state.stack.pop()
        del _fork_captures[id(capture)]

    def _after_fork_in_child() -> None:  # pragma: no cover
        global _pool_shutdown, _fork_captures
        # Other threads' locals can disappear before this hook. Their captures
        # remain process-owned, including loops published after the before hook.
        for capture in _fork_captures.copy().values():
            _inherited_loops.extend(capture.values())
        # Only the innermost fork completed. The surviving thread can still
        # be in enclosing before callbacks, which can create child-owned loops.
        _fork_state.stack.pop()
        _fork_captures = {id(capture): capture for capture in _fork_state.stack}
        _live_loops.clear()
        _pooled_loops.clear()
        _closing_threads.clear()
        _pool_shutdown = False
        _thread_local_pool.atFork()

    os.register_at_fork(
        before=_before_fork,
        after_in_parent=_after_fork_in_parent,
        after_in_child=_after_fork_in_child,
    )


def _close_loop(loop: AbstractEventLoop) -> None:
    """Close an open, stopped loop that the caller has claimed for shutdown."""
    if loop.is_running() or loop.is_closed():
        return
    # Best-effort: neither cancelling tasks nor closing may raise, or one bad
    # loop would abort the drain and become the very shutdown noise this exists
    # to suppress. Logging is unsafe this late in teardown, so swallow.
    try:
        _ThreadLocalPool.cleanup_loop(loop)
    except Exception:
        pass
    try:
        loop.close()
    except Exception:
        pass


def _close_pooled_loops(pool: _ThreadLocalPool | None = None) -> None:
    """Close loops parked in a pool so none are garbage-collected while still open.

    Pooled loops are deliberately kept open for reuse across `run_nested` calls, so
    the only safe time to close them is when they can never be borrowed again. A
    loop that reaches `BaseEventLoop.__del__` still open raises
    `ValueError: Invalid file descriptor` from `_close_self_pipe` (its self-pipe
    socket fd is already `-1`), which surfaces as noisy `Exception ignored in ...`
    output. `cleanup_loop` cancels any lingering tasks / async generators first so a
    parked loop with unfinished work does not emit "Task was destroyed" on close.

    Registered via `atexit` for the process-global pool (`pool=None`). A
    process-wide weak registry makes loops parked by worker threads visible to the
    main thread during interpreter shutdown. `pool` is injectable so a test drains
    one pool without disturbing loops parked elsewhere.

    A global drain ends pooling: loops still borrowed or being cleaned are closed
    by whichever thread claims their registry entry after they are returned.
    """
    global _pool_shutdown
    if pool is None:
        _pool_shutdown = True
        # Do not check whether the registry is empty before you call popitem().
        # Another thread or garbage collection can remove the last entry after the check.
        while True:
            try:
                _, loop = _pooled_loops.popitem()
            except KeyError:
                break
            _close_loop(loop)
        _thread_local_pool.stack.clear()
        _thread_local_pool.dirty_loop = None
        return

    loops = list(pool.stack)
    pool.stack.clear()
    if (dirty_loop := pool.dirty_loop) is not None:
        loops.append(dirty_loop)
        pool.dirty_loop = None
    for loop in loops:
        _pooled_loops.pop(id(loop), None)
        _close_loop(loop)


atexit.register(_close_pooled_loops)


def _get_event_loop() -> AbstractEventLoop | None:
    """
    Return the set event loop or None, will not return the running loop
    """
    # This uses implementation details of asyncio, that could change in python 3.16
    # But it prevents the warning messages about not having a set event loop
    if (policy := getattr(asyncio_events, "_event_loop_policy", False)) is not False:
        if policy is None:  # pragma: no cover
            return None
        try:
            # pyrefly: ignore [missing-attribute]
            return policy._local._loop
        except AttributeError:  # pragma: no cover
            # https://fburl.com/code/llqrtjvq
            # This is some custom policy, lets call its get_event_loop
            # pyrefly: ignore [missing-attribute]
            return policy.get_event_loop()
    else:  # pragma: no cover
        # This is 3.16 and we are cooked.
        # TODO(T192006199): fried fix this for 3.16 which has different set_event_loop/get_event_loop behaviors
        return None


@contextmanager
def pause_existing_loop() -> Iterator[None]:
    # We need to clear out the running event loop so we can start a new one
    # _get_running_loop() will return the current event loop if it exists without raising an exception
    running_loop = get_running_loop()
    if not running_loop:
        # No running loop to pause; nothing to leave or restore.
        yield
        return
    if not ALLOW_NESTED_LOOPS:
        raise RuntimeError(
            "Nested event loops are not allowed by ENV variable ALLOW_NESTED_LOOPS"
        )

    current_task = asyncio.current_task()

    # Python 3.14+ tracks task execution state separately; we must leave the
    # current task before running a nested loop
    if current_task is not None:
        asyncio._leave_task(running_loop, current_task)
    # _set_running_loop() will set the current event loop
    _set_running_loop(None)
    try:
        yield
    finally:
        # Restore the previously running event loop
        _set_running_loop(running_loop)
        if current_task is not None:
            asyncio._enter_task(running_loop, current_task)


def run_nested(awaitable: Awaitable[T]) -> T:
    """
    This will execute an awaitable using either the current loop if its not running/closed or a loop
    from a "freelist" of eventloops.  This idea came from IG's wait_for.
    Raises RuntimeError when re-entered while a thread's parked loops are closing.
    """
    # close() can drop queued callbacks and run their finalizers. Re-entering
    # asyncio here would resurrect state while its thread is being torn down.
    if _closing_threads and threading.get_ident() in _closing_threads:
        raise RuntimeError("Cannot run_nested while closing a thread's parked loops")
    # Track what the pid was when we started
    pid: int = PID
    rloop: AbstractEventLoop | None = get_running_loop()

    # Check the legacy "set" event loop for a "default" loop for the thread
    if (loop := _get_event_loop()) is not None and (
        loop.is_running() or loop.is_closed()
    ):
        loop = None

    if rloop is None:
        # Fast path: nothing is running on this thread, so there is no running
        # loop or task to pause, and run_until_complete manages the running-loop
        # state itself.
        if loop is not None:
            return loop.run_until_complete(awaitable)
        loop = _thread_local_pool.borrow_loop()
        # Do not inherit a previous borrower's task factory.
        loop.set_task_factory(None)
        try:
            return loop.run_until_complete(awaitable)
        finally:
            # The worst case we get a fork in the run_until_complete and try to put the parent
            # loop into the child pool. This global is updated in child after fork
            if pid == PID:
                _thread_local_pool.return_loop(loop)

    # A loop is already running on this thread, so we must pause it (and the
    # current task) before driving the inner loop.
    borrowed: bool = False
    if loop is None:
        loop = _thread_local_pool.borrow_loop()
        borrowed = True
        # This is the old carve out for request context. Copy the running loop's
        # task factory (which may be None) so we never inherit a stale one.
        loop.set_task_factory(rloop.get_task_factory())

    with pause_existing_loop():
        try:
            return loop.run_until_complete(awaitable)
        finally:
            # return_loop (and its lazy cleanup) must run while the outer loop is
            # still paused, so any cleanup run_until_complete sees no running loop.
            if borrowed and pid == PID:
                _thread_local_pool.return_loop(loop)
