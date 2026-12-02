import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for folder in ("", "recorder", "service", "agent"):
    path = os.path.join(ROOT, folder) if folder else ROOT
    if path not in sys.path:
        sys.path.insert(0, path)
