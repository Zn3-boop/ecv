"""apps/server 根目录的 pytest 配置。

根目录下的 smoke_delete_360.py / smoke_features.py / smoke_store_360.py 不是 pytest 用例，
而是「手工冒烟脚本」：HTTP 请求写在模块顶层，import 即执行。pytest 在收集阶段
导入模块，就会真实截屏、真的通过 cmd /c start 拉起 Word/PowerPoint/应用商店，
并向后端发请求（后端没起时直接 ConnectionError 让整个收集中断）。

这些脚本已统一改为 smoke_ 前缀（pytest 默认只收集 test_*.py / *_test.py），
下面的 collect_ignore 作为兜底：防止以后新增脚本忘记改名前缀又被误收集。
需要手工验证时请直接运行脚本，例如：

    cd apps/server && python smoke_features.py
"""

collect_ignore = [
    "smoke_delete_360.py",
    "smoke_features.py",
    "smoke_store_360.py",
]
