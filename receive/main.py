#!/usr/bin/env python3
"""Unified RayzHub Receiver Launcher (delegates to receiver/main.py)."""

import importlib.util
import os
import sys

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
RAYZHUB_DIR = os.path.dirname(CURRENT_DIR)
RECEIVER_MAIN = os.path.join(RAYZHUB_DIR, "receiver", "main.py")


def _load_receiver_module():
    spec = importlib.util.spec_from_file_location("rayzhub_receiver_main", RECEIVER_MAIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    mod = _load_receiver_module()
    if "RECEIVE_PORT" in os.environ and "RECEIVER_PORT" not in os.environ:
        mod.RECEIVER_PORT = int(os.environ["RECEIVE_PORT"])
    mod.main()


if __name__ == "__main__":
    main()
