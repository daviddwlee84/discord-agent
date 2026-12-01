"""``run_python``: Python in a fresh systemd sandbox per call (Linux tools hosts).

The script may read ``DAGENT_RUN_PYTHON_DATA`` (a directory exposed read-only) and
nothing private: credential paths and the instance's secrets are hidden.
"""

from __future__ import annotations

import os

from discord_agent_tools import instance, sandbox_run
from discord_agent_tools.auth import Claims
from discord_agent_tools.registry import ToolAnnotations

SANDBOXED = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False,
                            idempotentHint=False)


def register(api) -> None:
    keep = api.settings.get("keep_script")

    @api.tool(exec_mode="run_python", annotations=SANDBOXED, errors=(sandbox_run.RunError,))
    def run_python(claims: Claims, code: str,
                   timeout_s: int = sandbox_run.DEFAULT_TIMEOUT_S) -> dict:
        """Run a Python script in a fresh sandbox per call: no network, the file system
        read-only (write scratch files to /tmp, which is discarded), 2 GB memory, at most
        300 s. If a data directory is configured its path is in the DAGENT_RUN_PYTHON_DATA
        environment variable. Print compact results (aggregates, small tables, at most a
        few KB): output beyond 12 KB is cut. Returns exit code, stdout, stderr and time."""
        digest = keep(code) if callable(keep) else ""
        result = sandbox_run.run(code, timeout_s, instance_home=instance.home(),
                                 data_root=os.environ.get("DAGENT_RUN_PYTHON_DATA"))
        return {"script_sha256": digest[:12], **result} if digest else result
