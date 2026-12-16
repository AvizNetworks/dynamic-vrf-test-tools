"""Running a command here or on a leaf, a host or the RADIUS server.

Two traps are built in, both of which cost real time in the manual runs:

  * A stale `known_hosts` entry silently disables password authentication. The error is a MITM
    warning plus `Permission denied`, which reads exactly like a wrong password. Every
    connection therefore passes `-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null`.
  * `sudo` over SSH needs a password on these switches. Without `-S` it fails *silently*, which
    looks like a command that ran and did nothing. `run_sudo` feeds the password on stdin.
"""

import shlex
import subprocess

SSH_OPTIONS = [
    "-q",
    "-o", "StrictHostKeyChecking=no",
    "-o", "UserKnownHostsFile=/dev/null",
    "-o", "ConnectTimeout=12",
    "-o", "LogLevel=ERROR",
]


class Result:
    """What a command did. Never raises on a non-zero exit; ask for `ok`."""

    def __init__(self, command, returncode, stdout, stderr):
        self.command = command
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    @property
    def ok(self):
        return self.returncode == 0

    @property
    def output(self):
        """stdout, or stderr when the command said nothing on stdout."""
        return self.stdout if self.stdout.strip() else self.stderr

    @property
    def lines(self):
        return [line for line in self.stdout.splitlines() if line.strip()]

    def expect_ok(self):
        assert self.ok, "command failed ({}): {}\n{}".format(
            self.returncode, self.command, self.output.strip()[:2000])
        return self

    def __repr__(self):
        return "Result(rc={}, cmd={!r})".format(self.returncode, self.command)


class Runner:
    """A place to run commands."""

    name = "?"

    def run(self, command, timeout=60, stdin=None):
        raise NotImplementedError

    def run_sudo(self, command, timeout=60):
        raise NotImplementedError


class LocalRunner(Runner):
    """The machine pytest runs on."""

    name = "local"

    def run(self, command, timeout=60, stdin=None):
        done = subprocess.run(command, shell=True, capture_output=True, text=True,
                              timeout=timeout, input=stdin)
        return Result(command, done.returncode, done.stdout, done.stderr)

    def run_sudo(self, command, timeout=60):
        return self.run("sudo -n " + command, timeout=timeout)


class SshRunner(Runner):
    """A leaf, a GPU server or the RADIUS host, reached over SSH.

    `sshpass` is used when a password is given, as the lab scripts do; with no password the
    connection falls back to whatever key the agent offers.
    """

    def __init__(self, address, user, password=None, port=22):
        self.address = address
        self.user = user
        self.password = password
        self.port = port

    @property
    def name(self):
        return "{}@{}".format(self.user, self.address)

    def _argv(self, command):
        argv = []
        if self.password:
            argv += ["sshpass", "-p", self.password]
        argv += ["ssh"] + SSH_OPTIONS
        if self.port != 22:
            argv += ["-p", str(self.port)]
        argv += ["{}@{}".format(self.user, self.address), command]
        return argv

    def run(self, command, timeout=60, stdin=None):
        try:
            done = subprocess.run(self._argv(command), capture_output=True, text=True,
                                  timeout=timeout, input=stdin if stdin is not None else "")
        except subprocess.TimeoutExpired:
            return Result(command, 124, "", "timed out after {}s".format(timeout))
        return Result(command, done.returncode, done.stdout, done.stderr)

    def run_sudo(self, command, timeout=60):
        """Runs `command` as root, with the login password on stdin.

        `-p ''` removes the prompt so it cannot be mistaken for output.
        """
        wrapped = "sudo -S -p '' sh -c {}".format(shlex.quote(command))
        return self.run(wrapped, timeout=timeout,
                        stdin=(self.password + "\n") if self.password else "")

    def reachable(self, timeout=15):
        return self.run("true", timeout=timeout).ok
