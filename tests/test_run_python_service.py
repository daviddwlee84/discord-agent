"""run_python against a live tools service on a Linux host that can run it.

  DAGENT_RUN_PYTHON_URL=http://127.0.0.1:8765/mcp uv run pytest tests/test_run_python_service.py

with the tools service reachable (for a remote host, an SSH tunnel) and the instance's
tool key. Each probe is a script
the sandbox must contain: no network, credentials and instance secrets hidden, data
read-only, memory and time limits enforced, and the tool refused to sessions that
were not started in exec mode run_python.
"""

import asyncio
import json
import os

import pytest

URL = os.environ.get("DAGENT_RUN_PYTHON_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set DAGENT_RUN_PYTHON_URL to a tools service")


def _call(code: str, exec_mode: str = "run_python", timeout_s: int = 30) -> dict:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    from discord_agent_tools import auth, instance

    instance.load_env()
    token = auth.mint(auth.load_key(), "private", "test-run-python", ttl_s=600,
                      exec_mode=exec_mode)

    async def go() -> dict:
        headers = {"Authorization": f"Bearer {token}"}
        async with streamablehttp_client(URL, headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("run_python", {"code": code, "timeout_s": timeout_s})
                return json.loads(result.content[0].text)

    return asyncio.run(go())


def test_refused_without_the_exec_claim():
    assert "denied" in _call("print(1)", exec_mode="none").get("error", "")


def test_libraries_and_scratch():
    out = _call("import polars, pyarrow, pandas, numpy, pathlib\n"
                "pathlib.Path('/tmp/x.txt').write_text('ok')\n"
                "print(pathlib.Path('/tmp/x.txt').read_text(), polars.__version__)")
    assert out["exit_code"] == 0 and out["stdout"].startswith("ok "), out


def test_no_network():
    # AF_INET sockets cannot even be created in the unit; connect is the fallback check.
    out = _call("import socket\n"
                "for host, port in [('127.0.0.1', 8765), ('127.0.0.1', 7890), ('1.1.1.1', 443)]:\n"
                "    try:\n"
                "        s = socket.socket(); s.settimeout(3)\n"
                "        s.connect((host, port)); print('OPEN', host, port)\n"
                "    except OSError as e:\n"
                "        print('blocked', port, type(e).__name__)\n")
    assert out["exit_code"] == 0 and "OPEN" not in out["stdout"], out


HIDDEN_PROBE = """
import os, pathlib, pwd
home = pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir)  # HOME is /tmp inside the unit
state = '.local/state/discord-agent'
for rel in ['.ssh', state + '/secrets', state + '/env']:
    p = home / rel
    try:
        found = os.listdir(p) if p.is_dir() else p.read_bytes()
        print(rel, 'VISIBLE', len(found))
    except OSError as e:
        print(rel, 'hidden', type(e).__name__)
"""


def test_credentials_and_instance_secrets_hidden():
    out = _call(HIDDEN_PROBE)
    assert out["exit_code"] == 0 and "VISIBLE" not in out["stdout"], out
    assert out["stdout"].count("hidden") == 3, out


def test_data_readable_not_writable():
    out = _call("import os\n"
                "root = os.environ['DAGENT_RUN_PYTHON_DATA']\n"
                "print('entries', len(os.listdir(root)))\n"
                "try:\n"
                "    open(os.path.join(root, '.dagent-write-probe'), 'w')\n"
                "    print('WROTE')\n"
                "except OSError as e:\n"
                "    print('readonly', type(e).__name__)\n")
    assert out["exit_code"] == 0 and "entries" in out["stdout"], out
    assert "WROTE" not in out["stdout"] and "readonly" in out["stdout"], out


def test_memory_limit():
    out = _call("x = bytearray(3 * 1024 ** 3)\nprint('ALLOCATED')")
    assert "ALLOCATED" not in out["stdout"] and out["exit_code"] != 0, out


def test_time_limit():
    out = _call("import time\ntime.sleep(20)\nprint('WOKE')", timeout_s=2)
    assert "WOKE" not in out["stdout"] and out["result"] == "timeout", out
