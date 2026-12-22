"""
tests/module_patch.py  –  replace or hide one module for the length of a block

``mock.patch.dict(sys.modules, ...)`` restores the whole mapping, so it also drops
every module first imported inside the block. The next import then builds a second
copy, and a later test patches one copy while the URLconf serves the other. Which
test that hits depends on the random order.
"""

import contextlib
import sys


@contextlib.contextmanager
def replaced_module(name, module=None):
    """``sys.modules[name]`` is ``module``; ``None`` makes importing it fail."""
    missing = object()
    before = sys.modules.get(name, missing)
    sys.modules[name] = module
    try:
        yield module
    finally:
        if before is missing:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = before
