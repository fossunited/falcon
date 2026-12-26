"""livecode kernel to execute code in a sandbox.

Hardened variant: the per-run temp dir is the only place a request can write
(no path traversal onto the Falcon host), and the runner container has no
network, no extra capabilities, a non-root user, a read-only rootfs and a
process cap. A run that outlives RUN_TIMEOUT is killed from here.
"""
import asyncio
import aiodocker
from contextlib import contextmanager
from pathlib import Path
import os
import shutil
import tempfile
import json
from .msgtypes import ExecMessage
from . import config

# Seconds a run may take, above the in-container `timeout` some runtimes have.
RUN_TIMEOUT = 15


class Kernel:
    def __init__(self, runtime):
        self.runtime = runtime

    async def execute(self, msg: ExecMessage):
        """Executes the code and yields the messages whenever something is printed by that code.
        """
        kspec = config.get_runtime(self.runtime)
        code_filename = msg.code_filename or kspec['code_filename']
        with self.run_dir() as root:
            if msg.code:
                self.save_file(root, code_filename, msg.code)

            for f in msg.files:
                self.save_file(root, f['filename'], f['contents'])

            container = await self.create_container(
                image=kspec['image'],
                command=msg.command or kspec['command'],
                root=root,
                env=msg.env)

            try:
                await container.start()
                # The log stream stays open until the container exits, so the
                # clock has to run beside it.
                watchdog = asyncio.create_task(self.kill_after(container, RUN_TIMEOUT))
                try:
                    # TODO: read stdout and stderr seperately
                    async for line in self.read_docker_log_lines(container):
                        yield self.parse_line(line)
                    status = await container.wait()
                finally:
                    watchdog.cancel()
            finally:
                # Shielded, so that a client that disconnects cannot leave the
                # container behind.
                await asyncio.shield(self.remove_container(container))
            yield {"msgtype": "exitstatus", "exitstatus": status['StatusCode']}

    @contextmanager
    def run_dir(self):
        """Creates the dir that is mounted at /app for one run.

        It is world-writable for the container user, so it sits in a 0700
        parent that keeps other users of the host out.
        """
        parent = tempfile.mkdtemp()
        try:
            root = os.path.join(parent, "app")
            os.mkdir(root)
            os.chmod(root, 0o777)
            yield root
        finally:
            # A submission can leave directories only the container user may
            # empty. That must not fail the run.
            shutil.rmtree(parent, ignore_errors=True)

    async def kill_after(self, container, seconds):
        await asyncio.sleep(seconds)
        await container.kill()

    async def remove_container(self, container):
        try:
            await container.delete(force=True)
        finally:
            await container.docker.close()

    def parse_line(self, line):
        """Returns the message a line of output stands for.

        The program controls its output, so a line that only looks like a
        message is treated as plain output.
        """
        if line.startswith("--MSG--"):
            try:
                msg = json.loads(line[len("--MSG--"):])
            except ValueError:
                msg = None
            # only the kernel reports output and the exit status
            if isinstance(msg, dict) and msg.get("msgtype") not in (None, "write", "exitstatus"):
                return msg
        return dict(msgtype="write", file="stdout", data=line)

    async def read_docker_log_lines(self, container, max_line_length=1000000):
        """Reads the docker log line by line.

        When a line is longer, the docker api gives the line in chunks.
        This function combines the chunks into a line and returns one
        line at a time as an generator.

        Also includes a protection against very long lines. if a line
        has more than max_line_length (default 1 million), reading
        is aborted and no further data is read.
        """
        logs = container.log(stdout=True, stderr=True, follow=True)

        remaining = ""

        async for line in logs:
            line = remaining + line
            remaining = ""

            if line.endswith("\n"):
                yield line
            else:
                # protection against very large images
                # stop reading further when the line has more than max_line_length
                if len(line) > max_line_length:
                    return
                remaining = line

        if remaining:
            yield remaining

    def save_file(self, root, filename, contents):
        # A request controls `filename` (files[].filename, code_filename, or a
        # multipart field name). Resolve it and refuse anything that lands
        # outside the per-run dir, so `../x` or `/etc/cron.d/x` cannot write to
        # the Falcon host.
        root_path = Path(root).resolve()
        target = (root_path / filename).resolve()
        if target.parent != root_path:
            raise ValueError(f"invalid filename: {filename!r}")
        target.write_text(contents)
        target.chmod(0o644)

    async def create_container(self, image, command, root, env):
        docker = aiodocker.Docker()
        print('== creating a container ==')
        # The runner must stay sealed off: no network (exercises read their
        # input from the `stdin` file, not the wire), no privilege gain, a
        # read-only rootfs, a non-root user and a process cap.
        # HOME is /tmp because Go needs a writable build cache. /tmp needs an
        # explicit `exec`, as Docker defaults to noexec and the C, C++ and Go
        # runtimes run their binaries from there.
        env_entries = [f'{k}={v}' for k, v in env.items()]
        config = {
            'Cmd': command,
            'Image': image,
            'User': '65534:65534',
            'Env': ["PYTHONUNBUFFERED=1", "PYTHONDONTWRITEBYTECODE=1", "HOME=/tmp"] + env_entries,
            'HostConfig': {
                'Binds': [
                    root + ":/app"
                ],
                'NetworkMode': 'none',
                'CapDrop': ['ALL'],
                'SecurityOpt': ['no-new-privileges'],
                'ReadonlyRootfs': True,
                'Tmpfs': {'/tmp': 'rw,exec,nosuid,size=16m'},
                'PidsLimit': 256,  # a Go build alone peaks near 75
                "Memory": 100*1024*1024,
                "MemorySwap": 100*1024*1024,
                "CPUQuota": 50000,
                "CPUPeriod": 100000,
            }
        }
        return await docker.containers.create(config=config)
