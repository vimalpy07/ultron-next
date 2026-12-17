"""Run all root tests explicitly, without descending into runtime directories."""
import isolated_test_env as guard
from pathlib import Path
import sys
import unittest


def main():
    names = sorted(path.stem for path in Path(__file__).parent.glob("test_*.py"))
    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    result = unittest.TextTestRunner().run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
