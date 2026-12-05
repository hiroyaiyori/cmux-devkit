"""Invoked on the SSH host over stdin; stdout is reserved for the wire format."""
import json
import os
import shutil
import stat
import sys


def metadata(path, info):
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("通常ファイルを指定してください")
    try:
        namespace = os.readlink("/proc/self/ns/mnt")
    except OSError:
        namespace = ""
    return {"name": os.path.basename(path), "size": info.st_size,
            "version": [os.uname().nodename, os.getuid(), namespace, os.path.realpath(path),
                        info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]}


def main():
    request = json.load(sys.stdin)
    path = os.path.expanduser(request["path"])
    if not os.path.isabs(path):
        raise ValueError("SSH 先の絶対パスを指定してください")
    # Nonblocking open also lets us reject FIFOs promptly.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as remote:
        current = metadata(path, os.fstat(remote.fileno()))
        if request["op"] == "stat":
            print(json.dumps(current))
            return
        if current["version"] != request["version"]:
            raise ValueError("確認中にファイルが更新されました。開き直してください")
        shutil.copyfileobj(remote, sys.stdout.buffer, 256 * 1024)
        sys.stdout.buffer.flush()
        if current != metadata(path, os.stat(path)) or current != metadata(path, os.fstat(remote.fileno())):
            raise ValueError("転送中にファイルが更新されました。開き直してください")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
