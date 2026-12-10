"""命令列：python3 -m bmclab run [--cycles N] [--report-dir DIR]"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from bmclab.config import PreconditionError, load_config
from bmclab.preflight import check_cycles, run_preflight
from bmclab.session import Session

PROJECT_DIR = Path(__file__).resolve().parent.parent


def parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python3 -m bmclab", description="BMC 韌體自動驗證")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="開機 QEMU、跑完全部測項、產生報告")
    run.add_argument("--cycles", default="5", metavar="N", help="壓力回歸次數，1～1000，預設 5")
    run.add_argument("--report-dir", type=Path, metavar="DIR",
                     help="報告資料夾，預設 reports/<執行時間>/")
    return parser.parse_args(argv)


def _remove_if_new_and_empty(path: Path, existed: bool) -> None:
    """前置檢查會試建報告資料夾；沒有要執行時，不留下空資料夾。"""
    if not existed:
        try:
            path.rmdir()
        except OSError:
            pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    args = parse_args(argv)
    report_dir = (args.report_dir or
                  PROJECT_DIR / "reports" / datetime.now().strftime("%Y%m%d-%H%M%S")).absolute()
    existed = report_dir.exists()
    try:
        config = load_config()
        preflight = run_preflight(config, args.cycles, report_dir)
        return Session(config, preflight, check_cycles(args.cycles), report_dir).run()
    except PreconditionError as e:
        _remove_if_new_and_empty(report_dir, existed)
        print(f"前置條件不符，沒有開機：\n{e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        _remove_if_new_and_empty(report_dir, existed)
        print("收到中斷，還沒開機", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
