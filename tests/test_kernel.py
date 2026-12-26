"""How the kernel bounds and cleans up a run, without needing docker."""
import asyncio
import os
import stat
from unittest.mock import AsyncMock, patch

import pytest

from livecode_server import kernel
from livecode_server.kernel import Kernel
from livecode_server.msgtypes import ExecMessage


class FakeContainer:
    """Prints the given lines, then runs until it is killed."""
    def __init__(self, lines=(), start_error=None):
        self.lines = lines
        self.start = AsyncMock(side_effect=start_error)
        self.docker = AsyncMock()
        self.killed = asyncio.Event()
        self.deleted = False

    async def log(self, **kwargs):
        for line in self.lines:
            yield line
        await self.killed.wait()

    async def wait(self):
        await self.killed.wait()
        return {"StatusCode": 137}

    async def kill(self):
        self.killed.set()

    async def delete(self, force=False):
        await asyncio.sleep(0)
        self.deleted = True


def execute(container):
    create = patch.object(Kernel, "create_container", AsyncMock(return_value=container))
    message = ExecMessage({"runtime": "rust", "code": ""})
    return create, Kernel("rust").execute(message)


def test_endless_run_is_killed_and_removed():
    async def run():
        container = FakeContainer()
        create, messages = execute(container)
        with create, patch.object(kernel, "RUN_TIMEOUT", 0.01):
            return container, [m async for m in messages]

    container, messages = asyncio.run(asyncio.wait_for(run(), 5))
    assert messages == [{"msgtype": "exitstatus", "exitstatus": 137}]
    assert container.deleted


def test_container_is_removed_when_the_client_disconnects():
    async def run():
        container = FakeContainer(lines=["hello\n"])
        create, messages = execute(container)
        with create:
            await messages.__anext__()
            await messages.aclose()
        return container

    assert asyncio.run(asyncio.wait_for(run(), 5)).deleted


def test_container_is_removed_when_it_fails_to_start():
    async def run():
        container = FakeContainer(start_error=RuntimeError("no such command"))
        create, messages = execute(container)
        with create, pytest.raises(RuntimeError):
            await messages.__anext__()
        return container

    assert asyncio.run(asyncio.wait_for(run(), 5)).deleted


@pytest.mark.parametrize("filename", ["../x.py", "/tmp/x.py", "..", "a/b.py"])
def test_file_outside_the_run_dir_is_refused(tmp_path, filename):
    with pytest.raises(ValueError):
        Kernel("python").save_file(tmp_path, filename, "")


def test_run_dir_is_closed_to_other_host_users():
    with Kernel("python").run_dir() as root:
        assert stat.S_IMODE(os.stat(os.path.dirname(root)).st_mode) == 0o700
    assert not os.path.exists(os.path.dirname(root))


@pytest.mark.parametrize("line", [
    "--MSG-- hi\n",
    "--MSG-- [1]\n",
    '--MSG-- {"msgtype": "write"}\n',
    '--MSG-- {"msgtype": "exitstatus", "exitstatus": 0}\n',
])
def test_output_cannot_pose_as_a_kernel_message(line):
    assert Kernel("python").parse_line(line) == {"msgtype": "write", "file": "stdout", "data": line}


def test_draw_message_is_passed_on():
    assert Kernel("python").parse_line('--MSG-- {"msgtype": "draw"}\n') == {"msgtype": "draw"}
