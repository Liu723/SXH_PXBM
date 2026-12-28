"""M3 兼容层（compat）：复刻老系统 SgzData SOAP 契约。

注意：spyne 2.14.0 自带的 six 在 Python 3.12 下无法加载 `spyne.util.six.moves`，
这里在导入 spyne 之前把 `spyne.util.six*` 别名到标准 six，避免改 site-packages。
"""

import importlib
import importlib.abc
import importlib.util
import sys


class _AliasLoader(importlib.abc.Loader):
    """把 spyne.util.six* 的导入指向真实的 six 模块。"""

    def __init__(self, real_name: str):
        self.real_name = real_name

    def create_module(self, spec):
        return importlib.import_module(self.real_name)

    def exec_module(self, module):  # 复用已导入对象，无需再执行
        return None


class _SixAliasFinder(importlib.abc.MetaPathFinder):
    """spyne.util.six -> six，spyne.util.six.moves -> six.moves。"""

    PREFIX = "spyne.util.six"

    def find_spec(self, fullname, path=None, target=None):
        if fullname != self.PREFIX and not fullname.startswith(self.PREFIX + "."):
            return None
        real_name = "six" + fullname[len(self.PREFIX):]
        try:
            if importlib.util.find_spec(real_name) is None:
                return None
        except (ImportError, AttributeError, ValueError):
            return None
        return importlib.util.spec_from_loader(fullname, _AliasLoader(real_name))


def _install_six_alias() -> None:
    if any(isinstance(finder, _SixAliasFinder) for finder in sys.meta_path):
        return
    try:
        importlib.import_module("six")
    except ImportError:  # 没装 six 就保持原样，让 spyne 自己报错
        return
    sys.meta_path.insert(0, _SixAliasFinder())


def _patch_modern_six() -> None:
    """补齐 spyne 依赖、但新版 six 已移除的小工具函数。"""
    try:
        import six
    except ImportError:
        return
    if not hasattr(six, "get_function_name"):
        six.get_function_name = lambda func: getattr(func, "__name__", "")


_install_six_alias()
_patch_modern_six()
