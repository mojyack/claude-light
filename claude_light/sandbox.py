"""Optional sandbox for the model's commands (Linux Landlock): the whole
filesystem is read-only except the paths given with --allow-write.

Only the commands are restricted, not claude-light itself (it still saves
sessions and writes command logs). The ruleset is built once at startup,
so a bad path or a kernel without Landlock fails there; each command then
only enters it, between fork and exec. The restriction is inherited by
everything the command starts and cannot be lifted.

It guards against accidents, not a determined escape: reading, the
network and talking to processes outside the sandbox stay possible.
"""
import ctypes
import os
import stat
import subprocess

# Same numbers on every architecture.
SYS_CREATE_RULESET, SYS_ADD_RULE, SYS_RESTRICT_SELF = 444, 445, 446
CREATE_RULESET_VERSION = 1
RULE_PATH_BENEATH = 1
PR_SET_NO_NEW_PRIVS = 38

WRITE_FILE = 1 << 1
REMOVE_DIR = 1 << 4
REMOVE_FILE = 1 << 5
MAKE_CHAR = 1 << 6
MAKE_DIR = 1 << 7
MAKE_REG = 1 << 8
MAKE_SOCK = 1 << 9
MAKE_FIFO = 1 << 10
MAKE_BLOCK = 1 << 11
MAKE_SYM = 1 << 12
REFER = 1 << 13     # ABI 2: rename / link across directories
TRUNCATE = 1 << 14  # ABI 3
MIN_ABI = 3

# Everything that changes the filesystem; reading and executing stay free.
WRITE_ACCESS = (WRITE_FILE | REMOVE_DIR | REMOVE_FILE | MAKE_CHAR | MAKE_DIR
                | MAKE_REG | MAKE_SOCK | MAKE_FIFO | MAKE_BLOCK | MAKE_SYM
                | REFER | TRUNCATE)
# The part of it that applies to a file (the rest needs a directory).
FILE_WRITE_ACCESS = WRITE_FILE | TRUNCATE


class RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


_libc = ctypes.CDLL(None, use_errno=True)
_libc.syscall.restype = ctypes.c_long


def _syscall(name, number, *args):
    """Raw syscall; integer arguments are passed as longs."""
    args = [ctypes.c_long(a) if isinstance(a, int) else a for a in args]
    ret = _libc.syscall(ctypes.c_long(number), *args)
    if ret < 0:
        err = ctypes.get_errno()
        raise OSError(err, f"{name}: {os.strerror(err)}")
    return ret


class Sandbox:
    def __init__(self, paths):
        """paths: what commands may write to (directories: everything
        under them; files: just the file). Raises OSError if Landlock is
        unavailable or a path does not exist."""
        try:
            abi = _syscall("landlock_create_ruleset", SYS_CREATE_RULESET,
                           None, 0, CREATE_RULESET_VERSION)
        except OSError as e:
            raise OSError(f"Landlock is not available ({e.strerror})") from None
        if abi < MIN_ABI:
            raise OSError(f"Landlock ABI {abi} is too old (need {MIN_ABI}, Linux 6.2+)")
        attr = RulesetAttr(WRITE_ACCESS)
        self.fd = _syscall("landlock_create_ruleset", SYS_CREATE_RULESET,
                           ctypes.byref(attr), ctypes.sizeof(attr), 0)
        self.paths = []
        for path in paths:
            real = os.path.realpath(os.path.expanduser(path))
            try:
                fd = os.open(real, os.O_PATH | os.O_CLOEXEC)
            except OSError as e:
                raise OSError(f"{path}: {e.strerror}") from None
            try:
                is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
                rule = PathBeneathAttr(WRITE_ACCESS if is_dir else FILE_WRITE_ACCESS, fd)
                _syscall("landlock_add_rule", SYS_ADD_RULE,
                         self.fd, RULE_PATH_BENEATH, ctypes.byref(rule), 0)
            finally:
                os.close(fd)
            if real not in self.paths:
                self.paths.append(real)
        # Fail now rather than on the model's first command.
        try:
            subprocess.run(["true"], preexec_fn=self.enter, check=True)
        except subprocess.SubprocessError as e:
            raise OSError(f"cannot enter the sandbox ({e})") from None

    def enter(self):
        """Restrict the calling process (a command, after fork)."""
        if _libc.prctl(ctypes.c_int(PR_SET_NO_NEW_PRIVS),
                       *map(ctypes.c_ulong, (1, 0, 0, 0))) != 0:
            err = ctypes.get_errno()
            raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS): {os.strerror(err)}")
        _syscall("landlock_restrict_self", SYS_RESTRICT_SELF, self.fd, 0)

    def writable(self, path):
        return any(path == p or path.startswith(p.rstrip("/") + "/")
                   for p in self.paths)

    def describe(self):
        """For the system prompt."""
        if self.paths:
            text = ("Sandbox: commands cannot write to the filesystem except: "
                    + ", ".join(self.paths) + ".")
        else:
            text = "Sandbox: commands cannot write anywhere; the whole filesystem is read-only."
        if not self.writable("/dev/null"):
            # The model uses it all the time, and a failed redirect skips
            # the whole command.
            text += " Not even /dev/null: redirecting to it fails."
        return text
