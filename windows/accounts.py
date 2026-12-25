#!/usr/bin/env python3
"""Pass one saved-account request from the dashboard to the Windows launcher.

The Windows counterpart of the Mac app's helper, with the same commands and exit codes:
list, add, session ID, play ID PLACE and remove ID. "joined ID" says "yes" once the account got into
a game in the Roblox app, because its log is on Windows. host.py relays it. Nothing is stored in Linux.
"""
import json
import os
import socket
import sys

if sys.argv[1:2] == ["session"] and sys.stdout.isatty():
    sys.exit("This prints a secret. The EasyAFK launcher reads it through a pipe.")
try:
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(os.environ["EASYAFK_SOCKET"])
        s.sendall(json.dumps(sys.argv[1:]).encode() + b"\n")
        with s.makefile("rb") as reader:
            reply = json.loads(reader.readline())
except (KeyError, OSError, ValueError):
    sys.exit("Open EasyAFK on Windows to use saved accounts.")
if reply["out"]:
    print(reply["out"])
if reply["err"]:
    print(reply["err"], file=sys.stderr)
sys.exit(reply["code"])
