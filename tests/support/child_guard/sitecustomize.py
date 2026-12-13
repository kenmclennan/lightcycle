import os
import shutil
import sys

LOG_ENV = "LC_TEST_OUTBOUND_LOG"
REAL_GH_ENV = "LC_TEST_REAL_GH"
ALLOW_REAL_GH_ENV = "LC_TEST_ALLOW_REAL_GH"

_LOCAL_HOSTS = ("", "localhost", "::1", "::", "0.0.0.0")


class OutboundAccessError(OSError):
    pass


def _remote_host(host):
    if isinstance(host, bytes):
        host = host.decode("utf-8", "replace")
    if host is None or host in _LOCAL_HOSTS or host.startswith("127."):
        return None
    return host


def _real_gh(executable, env):
    name = os.fsdecode(executable)
    if os.path.basename(name) != "gh":
        return None
    if os.sep not in name:
        name = shutil.which(name, path=(os.environ if env is None else env).get("PATH"))
    if name is None:
        return None
    if os.path.realpath(name) in os.environ.get(REAL_GH_ENV, "").split(os.pathsep):
        return name
    return None


def outbound_target(event, args):
    if event in ("socket.connect", "socket.sendto"):
        address = args[1]
        return _remote_host(address[0]) if isinstance(address, tuple) else None
    if event in ("socket.getaddrinfo", "socket.gethostbyname"):
        return _remote_host(args[0])
    if event == "subprocess.Popen" and not os.environ.get(ALLOW_REAL_GH_ENV):
        return _real_gh(args[0], args[3])
    return None


def refuse(event, target):
    raise OutboundAccessError("%s reached outside the test run: %s" % (event, target))


def _child_hook(event, args):
    target = outbound_target(event, args)
    if target is None:
        return
    log = os.environ.get(LOG_ENV)
    if log:
        with open(log, "a") as handle:
            handle.write("%s\t%s\n" % (event, target))
    refuse(event, target)


if __name__ == "sitecustomize":
    sys.addaudithook(_child_hook)
