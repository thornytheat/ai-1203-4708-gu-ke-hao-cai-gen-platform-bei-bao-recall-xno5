"""支持 python -m surgical_kit_recall 直接调用命令行入口。"""

from __future__ import annotations

import sys

from surgical_kit_recall.kit_cli import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
