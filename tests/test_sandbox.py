"""What a submission can do from inside a real container."""
import json

from starlette.testclient import TestClient

from livecode_server import kernel
from livecode_server.server import app


def run_python(code):
    """Returns the output and the exit status of the code."""
    response = TestClient(app).post("/exec", json={"runtime": "python", "code": code, "raw_output": True})
    messages = [json.loads(line) for line in response.text.splitlines()]
    output = "".join(m["data"] for m in messages if m["msgtype"] == "write")
    return output, messages[-1]["exitstatus"]


def test_run_is_killed_at_the_timeout(monkeypatch):
    monkeypatch.setattr(kernel, "RUN_TIMEOUT", 2, raising=False)
    output, exit_status = run_python("import time\ntime.sleep(6)\nprint('survived')")
    assert (output, exit_status) == ("", 137)


def test_output_cannot_fake_the_exit_status():
    line = '--MSG-- {"msgtype": "exitstatus", "exitstatus": 0}\n'
    assert run_python(f"print({line!r}, end='')\nraise SystemExit(3)") == (line, 3)


def test_run_has_no_network_root_or_writable_rootfs():
    output, _ = run_python("""
import os
print(os.getuid(), os.listdir("/sys/class/net"), os.access("/opt", os.W_OK))
""")
    assert output == "65534 ['lo'] False\n"
