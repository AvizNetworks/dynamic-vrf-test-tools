"""A GPU server: pinging through a rail, and the supplicant on it.

Only one ping is meaningful on a rail-optimised fabric: **the host's own gateway, through that
rail's interface**. A ping without `-I` leaves by whichever rail carries the route, and a rail on
one spine plane cannot reach a leaf on the other. Neither failure says anything about 802.1X, so
`ping` here always pins the interface.
"""

import re
import threading

from .ssh import SshRunner

LOSS = re.compile(r"(\d+(?:\.\d+)?)% packet loss")


class Host:
    """One GPU server."""

    def __init__(self, name, address, user, password, rails):
        self.name = name
        self.address = address
        self.rails = rails           # [{leaf, port, dev, gateway}, ...]
        self.ssh = SshRunner(address, user, password)

    def __repr__(self):
        return "Host({} {})".format(self.name, self.address)

    def rail(self, leaf_hostname):
        for rail in self.rails:
            if rail["leaf"] == leaf_hostname:
                return rail
        raise KeyError("{} has no rail on {}".format(self.name, leaf_hostname))

    # ----------------------------------------------------------------- data plane

    def ping_loss(self, target, dev, count=3, deadline=5):
        """Packet loss in percent. 100.0 when the command could not run at all.

        `ping` always prints the words "packet loss" — it is the name of the statistic — so the
        number in front of them is the only thing worth reading.
        """
        result = self.ssh.run(
            "ping -c {} -W 1 -w {} -I {} {}".format(count, deadline, dev, target),
            timeout=deadline + 25)
        match = LOSS.search(result.stdout)
        return float(match.group(1)) if match else 100.0

    def ping(self, target, dev, count=3):
        """True when every packet came back."""
        return self.ping_loss(target, dev, count=count) == 0.0

    def cannot_ping(self, target, dev, count=3):
        """True when nothing came back. A port that is closed loses everything, not some."""
        return self.ping_loss(target, dev, count=count) == 100.0

    def reaches_all_gateways(self):
        return all(self.ping(rail["gateway"], rail["dev"]) for rail in self.rails)

    def reaches_no_gateway(self):
        return all(self.cannot_ping(rail["gateway"], rail["dev"]) for rail in self.rails)

    def ping_background(self, target, dev, seconds=90, interval=0.5):
        """Pings for `seconds` while the caller does something else.

        This is how "no loss on the other tenant during this allocation" is measured: the ping
        has to be running *across* the operation, not before and after it.

            running = host.ping_background(gateway, dev, seconds=120)
            ones.allocate(...)
            assert running.loss() == 0.0
        """
        count = max(1, int(seconds / interval))
        holder = {}

        def measure():
            result = self.ssh.run(
                "ping -c {} -i {} -W 1 -w {} -I {} {}".format(count, interval, seconds, dev,
                                                              target),
                timeout=seconds + 30)
            match = LOSS.search(result.stdout)
            holder["loss"] = float(match.group(1)) if match else 100.0

        thread = threading.Thread(target=measure, daemon=True)
        thread.start()
        return _Ping(thread, holder)

    # ----------------------------------------------------------------- supplicant

    # Beds name the per-rail supplicant unit differently; `dot1x@` is what the hgx bed uses and
    # `wpa_supplicant@` is the stock Debian/Ubuntu name.
    SUPPLICANT_UNITS = ("dot1x@{dev}.service", "wpa_supplicant@{dev}.service")

    def supplicant_unit(self, dev):
        """The systemd unit supervising this rail's supplicant, or None if nothing does.

        Finding the right unit is not cosmetic. These units carry `Restart=always`, so killing
        the process stops 802.1X for about five seconds and then systemd starts it again, the
        port re-authenticates, and a test that asked for the supplicant to be gone never sees
        the session end — it fails on a timeout that looks like a product bug.
        """
        for template in self.SUPPLICANT_UNITS:
            unit = template.format(dev=dev)
            result = self.ssh.run("systemctl is-active {} 2>/dev/null".format(unit), timeout=30)
            if (result.stdout or "").strip() == "active":
                return unit
        return None

    def supplicant_stop(self, dev):
        """Stops 802.1X on one rail, so the port's session ends and is not retried."""
        unit = self.supplicant_unit(dev)
        if unit:
            return self.ssh.run_sudo("systemctl stop {}".format(unit), timeout=60)
        # Nothing supervises it, so killing the process really does keep it down.
        return self.ssh.run_sudo("pkill -f 'wpa_supplicant.*{dev}'".format(dev=dev), timeout=60)

    def _supplicant_action(self, dev, action):
        for template in self.SUPPLICANT_UNITS:
            unit = template.format(dev=dev)
            result = self.ssh.run_sudo("systemctl {} {}".format(action, unit), timeout=60)
            if result.ok:
                return result
        return result

    def supplicant_start(self, dev):
        return self._supplicant_action(dev, "start")

    def supplicant_restart(self, dev):
        return self._supplicant_action(dev, "restart")

    def supplicant_reassociate(self, dev):
        """Asks the supplicant to log in again without restarting it."""
        return self.ssh.run_sudo("wpa_cli -i {dev} reassociate".format(dev=dev), timeout=60)

    def supplicant_running(self, dev):
        return self.ssh.run("pgrep -f 'wpa_supplicant.*{dev}' >/dev/null".format(dev=dev)).ok

    def mac_address(self, dev):
        result = self.ssh.run("cat /sys/class/net/{}/address".format(dev), timeout=30)
        return result.stdout.strip()


class _Ping:
    """A ping that is still running. `loss()` waits for it and reads the statistic."""

    def __init__(self, thread, holder):
        self.thread = thread
        self.holder = holder

    def loss(self, timeout=300):
        self.thread.join(timeout)
        return self.holder.get("loss", 100.0)
