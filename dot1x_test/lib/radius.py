"""The RADIUS server and the sync script that feeds it.

`ones_radius_sync.py` is the product's own deliverable: it reads the fabric's RADIUS export and
writes three files — the NVIDIA dictionary, the leaves as clients, and one rule per allocated
port. Two things about it shape this module:

  * **FreeRADIUS must be restarted, not reloaded.** The rules live in a file pulled in by
    `$INCLUDE`, and a SIGHUP re-reads only the files FreeRADIUS tracks, so a withdrawn rule would
    keep being served from memory with nothing in the log to say so.
  * **`--restart-command` is split with `shlex`, not run through a shell**, so `a && b` passes
    `&&` to `a` as an argument. Anything compound belongs in a script of its own.

The script cannot clean up after `DELETE /dot1x/config`: the export then answers 404 and it
leaves the previous files in place by design. `clear()` is what empties them.
"""

import os
import re
import shlex

RULE = "{identity} NAS-Identifier == \"{leaf}\", NAS-Port-Id == \"{port}\""


class Radius:
    """The RADIUS host: the sync script, the service, and the rules file."""

    def __init__(self, runner, script, ones_url, fabric, output_dir, identity,
                 restart_command=None, stop_command=None, start_command=None,
                 token_file=None, rules_file=None):
        self.runner = runner
        self.script = script
        self.ones_url = ones_url
        self.fabric = fabric
        self.output_dir = output_dir.rstrip("/")
        self.identity = identity
        self.restart_command = restart_command
        self.stop_command = stop_command
        self.start_command = start_command
        self.token_file = token_file
        self.rules_file = "{}/{}".format(self.output_dir,
                                         rules_file or "authorize-{}".format(fabric))
        self.clients_file = "{}/clients-{}.conf".format(self.output_dir, fabric)
        self.dictionary_file = "{}/dictionary.nvidia".format(self.output_dir)
        self.state_file = "{}/.state-{}.json".format(self.output_dir, fabric)

    # ----------------------------------------------------------------- the script

    def command(self, dry_run=False, restart=True, extra=()):
        argv = ["python3", self.script,
                "--ones-url", self.ones_url,
                "--fabric", self.fabric,
                "--output-dir", self.output_dir,
                "--identity", self.identity,
                "--insecure"]
        if self.token_file:
            argv += ["--token-file", self.token_file]
        if restart and self.restart_command:
            argv += ["--restart-command", self.restart_command]
        if dry_run:
            argv += ["--dry-run"]
        argv += list(extra)
        return " ".join(shlex.quote(part) for part in argv)

    def sync(self, dry_run=False, restart=True, extra=(), timeout=300):
        """One run of the sync script. Its log goes to stderr, so read `output`."""
        return self.runner.run(self.command(dry_run=dry_run, restart=restart, extra=extra),
                               timeout=timeout)

    @staticmethod
    def wrote_something(result):
        return "changed:" in result.output

    @staticmethod
    def no_change(result):
        return "no change" in result.output

    @staticmethod
    def mapping_count(result):
        """The number of port mappings the run reported."""
        match = re.search(r"(\d+) port mapping", result.output)
        return int(match.group(1)) if match else None

    def apply(self, timeout=300):
        """Sync, fix the file mode, then restart — in that order.

        The script would restart FreeRADIUS itself, but it writes 0640 first, and a server whose
        user cannot read the file dies at that restart and then restarts for ever. Doing the two
        steps separately keeps a missed group ownership from looking like a feature failure.
        """
        result = self.sync(restart=False, timeout=timeout)
        self.make_readable()
        if self.restart_command:
            self.restart()
        return result

    # ----------------------------------------------------------------- the service

    def restart(self, timeout=180):
        assert self.restart_command, "RADIUS_RESTART_CMD is not set"
        return self.runner.run(self.restart_command, timeout=timeout)

    def stop(self, timeout=180):
        assert self.stop_command, "RADIUS_STOP_CMD is not set"
        return self.runner.run(self.stop_command, timeout=timeout)

    def start(self, timeout=180):
        assert self.start_command, "RADIUS_START_CMD is not set"
        return self.runner.run(self.start_command, timeout=timeout)

    # ----------------------------------------------------------------- the files

    def read(self, path):
        result = self.runner.run("cat {} 2>/dev/null".format(shlex.quote(path)), timeout=60)
        return result.stdout

    def write(self, path, text):
        """Writes a file through stdin, so the content never reaches a command line."""
        return self.runner.run("cat > {}".format(shlex.quote(path)), timeout=60, stdin=text)

    def rules(self):
        return self.read(self.rules_file)

    def rule_count(self):
        return len(re.findall(r"NAS-Port-Id ==", self.rules()))

    def has_rule(self, leaf, port):
        return bool(re.search(r'NAS-Identifier == "{}", NAS-Port-Id == "{}"'.format(
            re.escape(leaf), re.escape(port)), self.rules()))

    def vrf_of(self, leaf, port):
        """The VRF the rules file returns for one port, or None when it has no rule."""
        text = self.rules()
        pattern = (r'NAS-Identifier == "{}", NAS-Port-Id == "{}".*?\n\s*\S+ := "([^"]+)"'
                   .format(re.escape(leaf), re.escape(port)))
        match = re.search(pattern, text, re.S)
        return match.group(1) if match else None

    def set_vrf(self, leaf, port, vrf, restart=True):
        """Points one port's rule at another VRF — how `vrf_mismatch` is produced on purpose."""
        text = self.rules()
        pattern = (r'(NAS-Identifier == "{}", NAS-Port-Id == "{}".*?\n\s*\S+ := ")[^"]+(")'
                   .format(re.escape(leaf), re.escape(port)))
        changed, count = re.subn(pattern, lambda m: m.group(1) + vrf + m.group(2), text,
                                 count=1, flags=re.S)
        assert count == 1, "no rule for {} {} in {}".format(leaf, port, self.rules_file)
        self.write(self.rules_file, changed)
        if restart:
            self.restart()
        return changed

    def set_password(self, leaf, port, password, restart=True):
        """Changes the password one port's rule expects.

        A supplicant whose password no longer matches is what `rejected` looks like in the
        wild; editing the rule is the same thing from the other end, and does not need the
        host's supplicant configuration rewritten.
        """
        text = self.rules()
        pattern = (r'(NAS-Identifier == "{}", NAS-Port-Id == "{}", Cleartext-Password := ")[^"]+(")'
                   .format(re.escape(leaf), re.escape(port)))
        changed, count = re.subn(pattern, lambda m: m.group(1) + password + m.group(2), text,
                                 count=1)
        assert count == 1, "no rule for {} {} in {}".format(leaf, port, self.rules_file)
        self.write(self.rules_file, changed)
        if restart:
            self.restart()
        return changed

    def snapshot(self):
        """The rules file as it is now, to put back later."""
        return self.rules()

    def restore(self, text, restart=True):
        self.write(self.rules_file, text)
        if restart:
            self.restart()

    def clear(self, restart=False):
        """Empties the rules file and forgets the script's cached export.

        Cleanup has to do this itself: once the fabric's configuration is deleted the export
        answers 404, which the script treats as "ONES refused" and leaves the old rules in place.
        """
        self.write(self.rules_file, "# emptied by the test suite\n")
        self.runner.run("rm -f {}".format(shlex.quote(self.state_file)), timeout=60)
        if restart and self.restart_command:
            self.restart()

    def make_readable(self):
        """Gives the generated files a mode FreeRADIUS can read.

        The script writes 0640 — correctly, they hold the shared secret — and the server fails at
        its *next* restart, not at sync time, when its user is not in the owning group. A real
        deployment fixes this with group ownership; the suite makes sure a missed group does not
        look like a feature failure.
        """
        return self.runner.run("chmod 0644 {}/* 2>/dev/null; true".format(
            shlex.quote(self.output_dir)), timeout=60)


def script_path():
    """`tools/dot1x-radius/ones_radius_sync.py`, found relative to this suite."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(os.path.dirname(here), "tools", "dot1x-radius", "ones_radius_sync.py")
