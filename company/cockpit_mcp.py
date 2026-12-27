#!/usr/bin/env python3
"""Stdio relay for Cockpit Tools' MCP server: cockpit_mcp.py <cockpit-cli-bundled>

Cockpit Tools 1.6.9 holds back about 4% of its replies until more input arrives, so clients
time out. While a request is unanswered, send a blank line (ignored by the server) to release it.
Delete this file and call `<cockpit-cli-bundled> mcp` directly once Cockpit fixes that.
"""
import json
import subprocess
import sys
import threading


def main(cli):
    server = subprocess.Popen([cli, "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    lock, waiting, done = threading.Lock(), set(), threading.Event()

    def send(line):
        with lock:
            server.stdin.write(line)
            server.stdin.flush()

    def message(line):
        try:
            data = json.loads(line)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def from_client():
        try:
            for line in sys.stdin.buffer:
                data = message(line)
                if "method" in data and "id" in data:
                    waiting.add(str(data["id"]))
                send(line)
            with lock:
                server.stdin.close()
        except (OSError, ValueError):
            pass  # server is gone; the main loop ends too

    def nudge():
        while not done.wait(0.3):
            if waiting:
                try:
                    send(b"\n")
                except (OSError, ValueError):
                    return

    for target in (from_client, nudge):
        threading.Thread(target=target, daemon=True).start()
    try:
        for line in server.stdout:
            data = message(line)
            if "method" not in data:
                waiting.discard(str(data.get("id")))
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        server.terminate()
    done.set()
    return server.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
