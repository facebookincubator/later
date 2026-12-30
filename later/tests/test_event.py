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

import asyncio
from contextlib import suppress

from later import BiDirectionalEvent
from later.unittest import TestCase


class Test_BiDirectionalEvent(TestCase):
    async def test_end_to_end(self) -> None:
        event: BiDirectionalEvent = BiDirectionalEvent()
        woke = False

        async def waiter() -> None:
            nonlocal woke
            while True:
                # do some work
                await event.wait()
                woke = True

        task = asyncio.get_running_loop().create_task(waiter())
        self.assertFalse(woke)
        await event.set()
        self.assertTrue(woke)
        woke = False
        await event.set()
        self.assertTrue(woke)
        self.assertFalse(event.is_set())
        event.set_nowait()
        self.assertTrue(event.is_set())
        # clean up the task
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def test_set_waits_after_set_nowait(self) -> None:
        # The waiter acknowledges a set_nowait() when it waits again; that
        # acknowledgment must not end the next set() early.
        event: BiDirectionalEvent = BiDirectionalEvent()
        processed = 0

        async def waiter() -> None:
            nonlocal processed
            while True:
                await event.wait()
                processed += 1

        task = asyncio.get_running_loop().create_task(waiter())
        await asyncio.sleep(0)
        event.set_nowait()
        for _ in range(10):  # the waiter handles it and waits again
            await asyncio.sleep(0)
        self.assertEqual(processed, 1)
        await asyncio.wait_for(event.set(), timeout=1)
        self.assertEqual(processed, 2)
        await asyncio.wait_for(event.set(), timeout=1)
        self.assertEqual(processed, 3)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
