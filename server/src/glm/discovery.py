"""Import immediate package modules in deterministic order; underscore modules are private."""

import importlib
import pkgutil
from types import ModuleType


def modules(package_name: str) -> list[ModuleType]:
    package = importlib.import_module(package_name)
    return [
        importlib.import_module(f"{package_name}.{module.name}")
        for module in sorted(pkgutil.iter_modules(package.__path__), key=lambda m: m.name)
        if not module.name.startswith("_")
    ]
