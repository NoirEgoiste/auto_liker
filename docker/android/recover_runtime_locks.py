"""Recover only emulator PID markers left by a stopped, exclusively owned AVD.

Linux Emulator FileLock appends .lock and writes a decimal PID plus NUL. The
PID is namespace-local and can belong to socat after a container restart.
multiinstance.lock is the SDK's separate, kernel-backed instance guard. Keep
its inode and obtain both Linux lock families before examining stale markers.
This startup probe assumes Compose owns a single emulator for this volume;
it must not race an independently launched emulator outside that contract.
"""

from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import re
import stat
import sys
import uuid


MARKERS = ("snapshot.lock.lock", "hardware-qemu.ini.lock")


def regular_owned(metadata, name):
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid():
        raise RuntimeError(f"{name} is not a regular file owned by this user; preserved.")


def unchanged(first, second):
    # Reading old markers can update atime; it is not evidence of a writer.
    fields = ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink",
              "st_size", "st_mtime_ns", "st_ctime_ns")
    return all(getattr(first, field) == getattr(second, field) for field in fields)


def process_is_emulator(pid):
    process = Path("/proc") / str(pid)
    try:
        arguments = (process / "cmdline").read_bytes().split(b"\0")
        executable = os.readlink(process / "exe")
    except (FileNotFoundError, ProcessLookupError):
        # A zombie cannot retain the kernel guard, and has no executable.
        return False
    except PermissionError as error:
        raise RuntimeError(f"Cannot verify PID {pid}; runtime markers were preserved.") from error
    names = [Path(executable).name]
    names.extend(os.fsdecode(argument).rsplit("/", 1)[-1] for argument in arguments[:2])
    return any(name == "emulator" or name.startswith("qemu-system-") for name in names)


def recover(directory):
    with ExitStack() as stack:
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, directory_fd)
        markers = []
        for name in MARKERS:
            try:
                metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            regular_owned(metadata, name)
            markers.append((name, metadata))
        if not markers:
            return

        try:
            guard_fd = os.open("multiinstance.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                               dir_fd=directory_fd)
        except FileNotFoundError as error:
            raise RuntimeError("AVD instance guard is missing; runtime markers were preserved.") from error
        stack.callback(os.close, guard_fd)
        guard_metadata = os.fstat(guard_fd)
        regular_owned(guard_metadata, "multiinstance.lock")
        try:
            # flock and POSIX/OFD locks use different families on Linux. Probing
            # both respects the SDK lock and other volume owners across PID namespaces.
            fcntl.flock(guard_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.lockf(guard_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Another emulator is running; runtime markers were preserved.") from error

        validated = []
        for name, metadata in markers:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 dir_fd=directory_fd)
            stack.callback(os.close, descriptor)
            current = os.fstat(descriptor)
            regular_owned(current, name)
            if (current.st_dev, current.st_ino) != (metadata.st_dev, metadata.st_ino):
                raise RuntimeError(f"{name} changed during recovery; preserved.")
            contents = os.read(descriptor, 33)
            if (current.st_size > 32 or not re.fullmatch(rb"[1-9][0-9]{0,9}\x00", contents)
                    or int(contents[:-1]) > 2**31 - 1):
                raise RuntimeError(f"{name} has unrecognized PID metadata; all markers were preserved.")
            pid = int(contents[:-1])
            if process_is_emulator(pid):
                raise RuntimeError(f"Emulator PID {pid} is running; runtime markers were preserved.")
            validated.append((name, current))

        # Validate everything before renaming either marker. Retain their exact
        # bytes for diagnosis; never remove multiinstance.lock or image files.
        suffix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex
        guard_current = os.stat("multiinstance.lock", dir_fd=directory_fd, follow_symlinks=False)
        if not unchanged(guard_current, guard_metadata):
            raise RuntimeError("AVD instance guard changed during recovery; markers were preserved.")
        for name, metadata in validated:
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if not unchanged(current, metadata):
                raise RuntimeError(f"{name} changed during recovery; preserved.")
        for name, _ in validated:
            os.rename(name, name + ".stale-" + suffix,
                      src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            print(f"Twinby Android: preserved stale {name} as {name}.stale-{suffix}.")


if __name__ == "__main__":
    try:
        recover(sys.argv[1])
    except (OSError, RuntimeError) as error:
        print(f"Twinby Android: {error}", file=sys.stderr)
        sys.exit(2)
