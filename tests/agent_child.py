"""P1-3 子进程：起一个真实 Agent，等测试 kill。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

from crash_runtime import DurableRuntime

from voice_workbench.dispatch.agent import Agent


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    root, host, port, code = argv[:4]
    runtime = DurableRuntime(Path(root))
    agent = Agent(runtime, interval=0.05, timeout=5.0)
    agent.start(host, int(port), code, "STUDIO")
    print("agent-started", flush=True)
    while True:
        time.sleep(1.0)


if __name__ == "__main__":
    main()
