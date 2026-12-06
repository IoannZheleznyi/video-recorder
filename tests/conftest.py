import os
import sys

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
for folder in (TESTS, ROOT, os.path.join(ROOT, "recorder"), os.path.join(ROOT, "service"), os.path.join(ROOT, "agent")):
    if os.path.isdir(folder) and folder not in sys.path:
        sys.path.insert(0, folder)