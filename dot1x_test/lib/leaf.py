"""Reading and poking one Cumulus leaf.

Two ways in, and the tests use both on purpose:

  * the **NVUE REST API** on port 8765, which is what ONES itself talks to. A healthy leaf
    answers 401 to an unauthenticated `GET /nvue_v1/`; anything else means nginx is not serving
    and every ONES operation against that leaf will fail with `Connection refused`.
  * **SSH**, for `nv config show -o commands`. A diff of that output before and after an
    operation is the only reliable evidence of what ONES actually pushed.

`nv show` tables are not parsed anywhere: they print fixed-width columns with blank cells, so
field positions shift, and an unauthenticated port reports the two-token `NOT AUTHORIZED`. Where
a test needs the switch's own view of a session it uses `-o json`.
"""

import json
import re

import requests
import urllib3

from .ssh import SshRunner

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

NVUE_PORT = 8765

PORT_RANGE = re.compile(r"^([A-Za-z/]+?)(\d+)-(\d+)$")


def expand_ports(name):
    """`swp1-2` -> {swp1, swp2}; anything else -> {itself}.

    A comma-separated list (`swp1,swp5-6`) expands part by part.
    """
    found = set()
    for part in name.split(","):
        part = part.strip()
        if not part:
            continue
        match = PORT_RANGE.match(part)
        if not match:
            found.add(part)
            continue
        prefix, first, last = match.group(1), int(match.group(2)), int(match.group(3))
        found |= {"{}{}".format(prefix, n) for n in range(first, last + 1)}
    return found


class Leaf:
    """One east-west leaf."""

    def __init__(self, hostname, mgmt, user, password, nvue_user=None, nvue_password=None):
        self.hostname = hostname
        self.mgmt = mgmt
        self.user = user
        self.password = password
        self.nvue_user = nvue_user or user
        self.nvue_password = nvue_password or password
        self.ssh = SshRunner(mgmt, user, password)

    def __repr__(self):
        return "Leaf({} {})".format(self.hostname, self.mgmt)

    # ----------------------------------------------------------------- NVUE REST

    def nvue_url(self, path):
        return "https://{}:{}/nvue_v1{}".format(self.mgmt, NVUE_PORT, path)

    def nvue_get(self, path, rev="applied", timeout=30, params=None):
        """A read of the applied revision. Returns the decoded body, or None on 404.

        `rev=None` reads operational state instead, which is where sessions live.
        """
        params = dict(params or {}, **({"rev": rev} if rev else {}))
        response = requests.get(self.nvue_url(path), params=params,
                                auth=(self.nvue_user, self.nvue_password),
                                verify=False, timeout=timeout)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json() if response.content else None

    def api_status(self, timeout=10):
        """The status of an unauthenticated probe. 401 means nginx is serving nvued."""
        try:
            return requests.get(self.nvue_url("/"), verify=False, timeout=timeout).status_code
        except requests.RequestException:
            return None

    def api_reachable(self, timeout=10):
        return self.api_status(timeout=timeout) is not None

    def system_dot1x(self):
        """`system/dot1x`, or {} when the leaf has no 802.1X configuration at all."""
        return self.nvue_get("/system/dot1x") or {}

    def radius_servers(self):
        return (self.system_dot1x().get("radius") or {}).get("server") or {}

    def interface(self, port):
        return self.nvue_get("/interface/" + port) or {}

    def port_dot1x(self, port):
        """The port's `dot1x` block, or {} when 802.1X is not enabled on it."""
        return self.interface(port).get("dot1x") or {}

    def port_has_dot1x(self, port):
        return self.port_dot1x(port).get("eap") == "enabled"

    def port_vrf(self, port):
        """The tenant VRF the port is enslaved to, or None.

        NVUE always answers with a VRF: a port that belongs to no tenant reports `default`,
        which is the absence this feature cares about — a dynamic port must be in the default
        VRF until RADIUS puts it somewhere, and back in it after a release. `default` is
        therefore normalised to None, so callers can ask `is None` and mean "no tenant".
        """
        interface = self.interface(port)
        ip_block = interface.get("ip") or {}
        vrf = ip_block.get("vrf") or interface.get("vrf")
        return None if vrf in (None, "", "default") else vrf

    def vrfs(self):
        return list((self.nvue_get("/vrf") or {}).keys())

    def has_vrf(self, vrf):
        return vrf in self.vrfs()

    # ----------------------------------------------------------------- SSH reads

    def config_commands(self):
        """`nv config show -o commands` — every line of the applied configuration."""
        return self.ssh.run("nv config show -o commands 2>/dev/null", timeout=120).stdout

    def config_lines(self):
        return [line.rstrip() for line in self.config_commands().splitlines() if line.strip()]

    def dot1x_lines(self):
        """Only the 802.1X lines.

        Cleanup compares these rather than whole configurations: a tenant create/delete cycle
        leaves three `nv set vrf default router bgp ... state disabled` lines behind, from the
        pre-existing static tenant path, so a leaf does not return byte-identical.
        """
        return [line for line in self.config_lines() if "dot1x" in line]

    def dot1x_line_count(self):
        return len(self.dot1x_lines())

    def dot1x_port_set(self):
        """Every port that carries an 802.1X line, with ranges expanded.

        `nv config show` collapses neighbouring ports into one stanza — `nv set interface
        swp1-2 dot1x eap enabled` covers swp1 and swp2 — so the text names a set, not a port.
        """
        ports = set()
        for line in self.dot1x_lines():
            parts = line.split()
            if "interface" not in parts:
                continue
            ports |= expand_ports(parts[parts.index("interface") + 1])
        return ports

    def sessions(self):
        """The switch's own 802.1X sessions, as {port: [session, ...]}.

        Read through the same view ONES uses, `GET /nvue_v1/interface?view=dot1x-summary`, whose
        shape is::

            {"swp1": {"dot1x": {"authenticated-sessions": {"<mac>": {
                "status": "AUTHORIZED", "username": ..., "vrf": "Vrfred",
                "auth-type": "MD5", "session-id": ...}}}}}

        Ports with no session are left out. The text table is never parsed: it prints
        fixed-width columns with blank cells, and an unauthenticated port reports the two-token
        `NOT AUTHORIZED`, so field positions shift.
        """
        try:
            summary = self.nvue_get("/interface", rev=None, params={"view": "dot1x-summary"})
        except requests.RequestException:
            return {}
        found = {}
        for port, config in (summary or {}).items():
            if not isinstance(config, dict):
                continue
            sessions = ((config.get("dot1x") or {}).get("authenticated-sessions") or {})
            rows = [dict(session, mac=mac) for mac, session in sessions.items()
                    if isinstance(session, dict)]
            if rows:
                found[port] = rows
        return found

    def port_sessions(self, port):
        return self.sessions().get(port, [])

    def port_authorized(self, port):
        """True when the switch reports at least one authorized session on the port.

        A re-authentication that RADIUS did not answer leaves the session `AUTHORIZED_REAUTH_
        TIMEOUT`, which is still authorized — hence the prefix test rather than equality.
        """
        return any(str(session.get("status", "")).upper().startswith("AUTHORIZED")
                   for session in self.port_sessions(port))

    def port_session_vrf(self, port):
        """The VRF the switch actually put the port in, which is where RADIUS sent it."""
        for session in self.port_sessions(port):
            if str(session.get("status", "")).upper().startswith("AUTHORIZED"):
                return session.get("vrf")
        return None

    # ----------------------------------------------------------------- SSH writes

    def nv_set(self, path, apply_now=True):
        """`nv set <path>`, then `nv config apply -y`. Used to plant drift and foreign settings."""
        command = "nv set " + path
        if apply_now:
            command += " && nv config apply -y --assume-yes"
        return self.ssh.run(command, timeout=180)

    def nv_unset(self, path, apply_now=True):
        command = "nv unset " + path
        if apply_now:
            command += " && nv config apply -y --assume-yes"
        return self.ssh.run(command, timeout=180)

    def nvue_revision(self):
        """The applied revision id, which must not move when a job reports `no_change`."""
        result = self.ssh.run("nv config show -o json --rev applied 2>/dev/null | head -c 0; "
                              "nv config history -o json 2>/dev/null | head -c 4000", timeout=60)
        return result.stdout.strip()

    # ----------------------------------------------------------------- outage

    def block_api(self):
        """Makes the leaf unreachable to ONES by dropping traffic to the NVUE port.

        SSH keeps working, so the test can still read the leaf and undo this. Always undo in a
        `finally`.
        """
        return self.ssh.run_sudo(
            "iptables -C INPUT -p tcp --dport {port} -j DROP 2>/dev/null || "
            "iptables -I INPUT -p tcp --dport {port} -j DROP".format(port=NVUE_PORT), timeout=60)

    def unblock_api(self):
        return self.ssh.run_sudo(
            "while iptables -C INPUT -p tcp --dport {port} -j DROP 2>/dev/null; do "
            "iptables -D INPUT -p tcp --dport {port} -j DROP; done".format(port=NVUE_PORT),
            timeout=60)


class Outage:
    """A leaf that is unreachable for the body of a `with` block, and reachable afterwards.

        with Outage(leaf):
            ...                      # ONES cannot talk to this leaf

    The rule is removed even when the test fails, which matters: a leaf left blocked breaks
    every test that follows.
    """

    def __init__(self, leaf):
        self.leaf = leaf

    def __enter__(self):
        self.leaf.block_api().expect_ok()
        return self.leaf

    def __exit__(self, *exception):
        self.leaf.unblock_api()
        return False
