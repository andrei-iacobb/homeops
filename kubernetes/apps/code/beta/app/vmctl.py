#!/usr/bin/env python3
"""Talks to beta's VM from inside the pod.

alive     the liveness probe: QEMU answers and the VM is not paused
shutdown  pod stop: a clean guest shutdown through the guest agent. T3OS tells
          logind to ignore the power button, so that is only the fallback.
"""
import json
import os
import socket
import sys

RUN = "/run/vm"


def connect(name):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(5)
    s.connect(f"{RUN}/{name}.sock")
    return s, s.makefile("rw")


def send(f, execute, **arguments):
    f.write(json.dumps({"execute": execute, "arguments": arguments}) + "\n")
    f.flush()


def qmp(execute, **arguments):
    s, f = connect("qmp")
    with s:
        f.readline()  # greeting
        for command, args in (("qmp_capabilities", {}), (execute, arguments)):
            send(f, command, **args)
            while "return" not in (reply := json.loads(f.readline())):
                if "error" in reply:
                    raise RuntimeError(reply["error"]["desc"])
        return reply["return"]


def agent_shutdown():
    s, f = connect("qga")
    with s:
        # Answers left over from an earlier caller are skipped up to our own id.
        send(f, "guest-sync", id=os.getpid())
        while json.loads(f.readline()).get("return") != os.getpid():
            pass
        send(f, "guest-shutdown", mode="powerdown")  # no answer when it works


def main():
    if sys.argv[1:] == ["alive"]:
        if os.path.exists(f"{RUN}/waiting"):
            return 0  # no disk yet, nothing to restart
        status = qmp("query-status")
        if not status["running"]:
            print("VM is", status["status"])
        return 0 if status["running"] else 1
    if sys.argv[1:] == ["shutdown"]:
        try:
            agent_shutdown()
            print("the guest agent is shutting the guest down", flush=True)
        except (OSError, ValueError) as e:
            print(f"guest agent did not answer ({e}), pressing the power button", flush=True)
            qmp("system_powerdown")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
