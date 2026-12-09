import argparse
import os
from datetime import datetime
from pathlib import Path
import sqlite3
import sys

from . import __version__
from .data_paths import prepare_data_dir


def main():
    if sys.argv[1:2] == ["decode-audio"]:
        from .speech_recognition.decode_worker import main as decode_main
        decode_main(sys.argv[2:])
        return
    if sys.argv[1:2] == ["handoff-receive"]:
        # 只做文件接收与路径改写：不启动服务、不开界面、也不碰 ServiceLock。
        from .handoff.client import receive_main
        sys.exit(receive_main(sys.argv[2:]))
    parser = argparse.ArgumentParser(description="本地配音工作台")
    parser.add_argument("--version", action="version", version=f"声笺 {__version__}")
    parser.add_argument("mode", choices=["gui", "serve", "mcp", "slave"], nargs="?", default="gui")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", type=Path, default=None,
                        help="指定数据目录；安装版默认使用用户目录并迁移旧版 data")
    args = parser.parse_args()
    if args.mode == "mcp":
        # MCP 只做协议翻译，复用已在运行的服务，因此不准备数据目录、不碰 ServiceLock。
        from .mcp_server import main as mcp_main
        mcp_main()
        return
    try:
        args.data_dir = args.data_dir if args.data_dir is not None else prepare_data_dir(args.port)
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        if args.mode == "gui":
            from PyQt6.QtWidgets import QApplication, QMessageBox
            app = QApplication([])
            QMessageBox.critical(None, "数据目录准备失败", str(exc))
            raise SystemExit(1)
        parser.error(str(exc))
    if args.mode == "serve":
        import uvicorn
        from .api import create_app
        from .services.port_guard import clear_identity, write_identity
        app = create_app(args.data_dir)
        # GUI 每秒多次轮询 /handoff、/health 和进度接口；uvicorn 默认的 access
        # log 会把每次 200 都写进 service.log，长跑时一天能涨上百 MB。默认只留
        # warning 及以上，排查请求时用环境变量临时恢复 info。
        log_level = (os.environ.get("SHENGJIAN_SERVICE_LOG_LEVEL") or "warning").strip().lower()
        # 默认 warning 时 uvicorn 连「正在关闭」都不写，进程没了日志里也一个字没有，
        # 排查只能靠猜（这一轮就吃了这个亏）。起止各留一行，异常退出留原因。
        def note(message):
            print(f"[service] {datetime.now().strftime('%H:%M:%S')} pid={os.getpid()} {message}", flush=True)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port,
                                             log_level=log_level, timeout_graceful_shutdown=10,
                                             loop="asyncio", http="h11", ws="none", lifespan="on"))
        app.state.server = server
        # A killed parent leaves this service listening; the marker is how the next
        # launch knows the occupant is its own leftover rather than another program.
        write_identity(args.data_dir, args.port)
        note("启动")
        try:
            server.run()
        except BaseException as exc:
            note(f"异常退出 {type(exc).__name__}: {exc}")
            raise
        finally:
            clear_identity(args.data_dir)
            note("退出")
    elif args.mode == "slave":
        # 从机只开一个极简控制台：接指令、显示运行库，别的一概不给。
        from .desktop.slave_window import launch as launch_slave
        launch_slave(args.port, args.data_dir)
    else:
        from .gui import launch
        launch(args.port, args.data_dir)


if __name__ == "__main__":
    main()
