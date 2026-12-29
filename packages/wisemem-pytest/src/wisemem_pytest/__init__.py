"""Opt-in pytest plugin for Wise Memory (``wisemem-pytest``).

Importing this package is strictly side-effect-free.  Activation requires both
an explicit pytest flag (``--wisemem``, ``--wisemem-output``, or
``--wisemem-capture``) AND ``WISEMEM_PYTEST_ENABLE=1`` in the environment.
"""

from __future__ import annotations

__version__ = "1.1.0"
__all__ = ["__version__"]
