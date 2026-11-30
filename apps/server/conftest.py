"""apps/server 根目录的 pytest 配置。

根目录下的 test_delete_360.py / test_features.py / test_store_360.py 不是 pytest 用例，
而是「手工冒烟脚本」：HTTP 请求写在模块顶层，import 即执行。pytest 在收集阶段
导入模块，就会真实截屏、真的通过 cmd /c start 拉起 Word/PowerPoint/应用商店，
并向后端发请求（后端没起时直接 ConnectionError 让整个收集中断）。

所以在这里显式排除：跑单元测试不该顺带打开四个应用。
需要手工验证时请直接运行脚本，例如：

    cd apps/server && python test_features.py
"""

collect_ignore = [
    "test_delete_360.py",
    "test_features.py",
    "test_store_360.py",
]
