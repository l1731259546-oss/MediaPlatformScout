"""项目根入口：把 CLI 编排交给 `YuanMa.main`（#09）。

用法：
    python main.py                       # 交互式问卷驱动完整流程（采集→评审→HTML，Langfuse 观测）
    python main.py --smoke [root_dir]    # 真实触网冒烟：喂编造数据跑完整流程（跳过真实浏览器抓取）
"""

import sys

from YuanMa.main import main, smoke_test


if __name__ == "__main__":
    if "--smoke" in sys.argv:
        idx = sys.argv.index("--smoke")
        root = sys.argv[idx + 1] if len(sys.argv) > idx + 1 else "."
        smoke_test(root_dir=root)
    else:
        main()