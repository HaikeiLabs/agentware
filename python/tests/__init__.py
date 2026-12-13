"""Makes tests a package, so ``tests/deepagents`` imports as ``tests.deepagents``.

Without this file pytest puts ``tests/`` on ``sys.path`` and ``import deepagents``
loads the test package instead of the installed library.
"""
