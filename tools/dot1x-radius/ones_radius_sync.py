#!/usr/bin/env python3
"""Keep a FreeRADIUS server in step with the 802.1X allocations of one ONES fabric.

ONES decides which tenant each leaf port belongs to but does not configure RADIUS. This script
reads the fabric's RADIUS export (GET /fabrics/<fabric>/dot1x/radius-export) and writes three
files for FreeRADIUS: the NVIDIA dictionary, the leaves as clients, and one rule per allocated
port that returns the tenant's VRF. It runs --restart-command only when a file changed.

Generated files alone authorize nothing. FreeRADIUS reads them only through `$INCLUDE` lines in
`dictionary`, `clients.conf` and `mods-config/files/authorize`, and those have quirks that cost
real time when written by hand — the authorize include must be the FIRST line, and must be an
absolute path, while the other two are relative to the raddb root. Give --raddb-dir and this
script writes and maintains all three itself.

FreeRADIUS must be RESTARTED, not reloaded: a reload (SIGHUP) re-reads the configuration but not
the `files` module's rules, so a release or a re-allocation would keep being answered with the
previous tenant's VRF, with nothing in the log to say so.

The shared secret and the supplicant identity and password are never in the export. They are
given to this script locally (see --help) and are never sent to ONES or written to the log.

Three modes:

  (default)  sync   — read the export, write the files, wire the includes, restart, verify
  --status          — report the wiring on disk and the problems in it; change nothing
  --clean           — remove every fabric's generated files and includes, keep the dictionary

Python 3.8 or later, standard library only. Run it once (cron, systemd timer) or with --interval.
"""

import argparse
import ipaddress
import json
import logging
import os
import re
import shlex
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

log = logging.getLogger("ones-radius-sync")

# Names are written into FreeRADIUS files. Anything outside this set is refused rather than
# escaped: a strange name is more likely a mistake or an attack than a real hostname.
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
# FreeRADIUS expands ${...} in configuration files and %{...} in quoted strings.
EXPANSION = re.compile(r"[$%]\{")
HTTP_TIMEOUT_SECONDS = 30
FILE_MODE = 0o640  # the files hold the shared secret and the supplicant password

# Vendor 5703 is the same for every fabric and for every release. It is kept here so --clean can
# leave a working dictionary behind without an export — the server cannot answer with a VRF at
# all until FreeRADIUS knows this attribute.
DEFAULT_VENDOR = {"name": "Nvidia", "id": 5703,
                  "attribute": "Nvidia-VRF-Name", "attributeId": 2, "type": "string"}


class SyncError(Exception):
    """The run cannot continue. The files on disk are left as they were."""


@dataclass(frozen=True)
class Credentials:
    """What only the RADIUS administrator knows."""

    shared_secret: str
    identity: str
    password: str


@dataclass(frozen=True)
class Fetched:
    """Answer of ONES. `export` is None when ONES said the content has not changed (304)."""

    etag: Optional[str]
    export: Optional[dict]


# ----------------------------------------------------------------------------- ONES


def fetch_export(base_url: str, fabric: str, token: str, etag: Optional[str],
                 tls: Optional[ssl.SSLContext]) -> Fetched:
    """Reads the export, sending the last ETag so an unchanged export costs no body."""
    url = "{}/fabrics/{}/dot1x/radius-export".format(
        base_url.rstrip("/"), urllib.parse.quote(fabric, safe=""))
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    if token:
        request.add_header("Authorization", "Bearer " + token)
    if etag:
        request.add_header("If-None-Match", etag)
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS, context=tls) as reply:
            body = json.loads(reply.read().decode("utf-8"))
            return Fetched(reply.headers.get("ETag"), body.get("data"))
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return Fetched(etag, None)
        raise SyncError("ONES answered HTTP {} for {}: {}".format(e.code, url, _error_text(e)))
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise SyncError("ONES could not be read at {}: {}".format(url, e))


def _error_text(error: urllib.error.HTTPError) -> str:
    try:
        body = json.loads(error.read().decode("utf-8"))
        return str(body.get("message") or body.get("error") or body)[:300]
    except (ValueError, OSError):
        return error.reason


# ----------------------------------------------------------------------------- validation


def validate_export(export: dict) -> None:
    """Refuses an export this script cannot render safely. One bad entry refuses all of it:
    a partly written mapping would silently reject or misplace hosts."""
    problems: List[str] = []

    def name(value, what):
        if not isinstance(value, str) or not SAFE_NAME.match(value):
            problems.append("{} {!r} is not a valid name".format(what, value))

    if not isinstance(export, dict):
        raise SyncError("The export is not a JSON object.")
    vendor = export.get("vendor") or {}
    name(vendor.get("name"), "vendor.name")
    name(vendor.get("attribute"), "vendor.attribute")
    name(vendor.get("type"), "vendor.type")
    for field in ("id", "attributeId"):
        if not isinstance(vendor.get(field), int) or isinstance(vendor.get(field), bool):
            problems.append("vendor.{} {!r} is not an integer".format(field, vendor.get(field)))

    clients = export.get("clients")
    mappings = export.get("portMappings")
    if not isinstance(clients, list) or not isinstance(mappings, list):
        raise SyncError("The export has no 'clients' or no 'portMappings' list.")
    for client in clients:
        name(client.get("hostname"), "client hostname")
        try:
            ipaddress.ip_address(client.get("nasIpAddress") or "")
        except ValueError:
            problems.append("client {!r} has no valid nasIpAddress: {!r}".format(
                client.get("hostname"), client.get("nasIpAddress")))
    seen = set()
    for mapping in mappings:
        name(mapping.get("nasIdentifier"), "portMapping nasIdentifier")
        name(mapping.get("nasPortId"), "portMapping nasPortId")
        name(mapping.get("vrfName"), "portMapping vrfName")
        key = (mapping.get("nasIdentifier"), mapping.get("nasPortId"))
        if key in seen:
            # FreeRADIUS would use the first rule and ignore the second without a word.
            problems.append("port {} {} is mapped twice".format(*key))
        seen.add(key)
    if problems:
        raise SyncError("The export was refused: " + "; ".join(problems))


def validate_credentials(credentials: Credentials) -> None:
    if not SAFE_NAME.match(credentials.identity):
        raise SyncError("The identity may hold only letters, digits and . _ : / -")
    for label, value in (("shared secret", credentials.shared_secret),
                         ("password", credentials.password)):
        if not value:
            raise SyncError("The {} is empty.".format(label))
        if any(ord(c) < 32 or ord(c) == 127 for c in value) or EXPANSION.search(value):
            raise SyncError(
                "The {} holds a control character, '${{' or '%{{', which FreeRADIUS would "
                "interpret.".format(label))


# ----------------------------------------------------------------------------- rendering


def _quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _comment(value) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(value))


def render_dictionary(export: dict) -> str:
    vendor = export["vendor"]
    return (
        "# Generated by ones_radius_sync.py. Do not edit.\n"
        "VENDOR {name} {id}\n"
        "BEGIN-VENDOR {name}\n"
        "ATTRIBUTE {attribute} {attributeId} {type}\n"
        "END-VENDOR {name}\n"
    ).format(**vendor)


def render_clients(export: dict, fabric: str, credentials: Credentials) -> str:
    lines = ["# Generated by ones_radius_sync.py for fabric {}. Do not edit.".format(
        _comment(fabric))]
    for client in export["clients"]:
        lines += [
            "client {} {{".format(client["hostname"]),
            "    ipaddr = {}".format(client["nasIpAddress"]),
            "    secret = {}".format(_quoted(credentials.shared_secret)),
            "    shortname = {}".format(client["hostname"]),
            "}",
        ]
    return "\n".join(lines) + "\n"


def render_authorize(export: dict, fabric: str, credentials: Credentials) -> str:
    """One rule per allocated port. FreeRADIUS takes the first rule whose check items match, so
    a request from a port without a rule finds no password and is rejected."""
    attribute = export["vendor"]["attribute"]
    lines = ["# Generated by ones_radius_sync.py for fabric {}. Do not edit.".format(
        _comment(fabric))]
    for mapping in export["portMappings"]:
        lines += [
            "# tenant {}, server {}".format(
                _comment(mapping.get("tenantName")), _comment(mapping.get("serverName"))),
            "{} NAS-Identifier == {}, NAS-Port-Id == {}, Cleartext-Password := {}".format(
                credentials.identity, _quoted(mapping["nasIdentifier"]),
                _quoted(mapping["nasPortId"]), _quoted(credentials.password)),
            "        {} := {}".format(attribute, _quoted(mapping["vrfName"])),
            "",
        ]
    return "\n".join(lines) + "\n"


def render_files(export: dict, fabric: str, credentials: Credentials) -> Dict[str, str]:
    """File name -> content. The dictionary is the same for every fabric; the others are not."""
    return {
        "dictionary.nvidia": render_dictionary(export),
        "clients-{}.conf".format(fabric): render_clients(export, fabric, credentials),
        "authorize-{}".format(fabric): render_authorize(export, fabric, credentials),
    }


# ----------------------------------------------------------------------------- disk


def changed_files(directory: Path, files: Dict[str, str]) -> List[str]:
    changed = []
    for file_name, content in files.items():
        path = directory / file_name
        try:
            if path.read_text(encoding="utf-8") != content:
                changed.append(file_name)
        except FileNotFoundError:
            changed.append(file_name)
    return changed


def write_atomically(path: Path, content: str, mode: int = FILE_MODE) -> None:
    """FreeRADIUS may read the file at any moment, so it must never see half of it."""
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".")
    try:
        os.fchmod(handle, mode)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, str(path))
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


class Journal:
    """What every file looked like before this run touched it.

    A wrong file or a dangling `$INCLUDE` does not make FreeRADIUS answer badly — it makes it
    refuse to start, and `--restart unless-stopped` then turns that into a crash loop with the
    real error buried in the container log. So --check-command runs before the restart, and if it
    fails every file goes back exactly as it was.
    """

    def __init__(self):
        self.saved: List[tuple] = []

    def record(self, path: Path) -> None:
        try:
            self.saved.append((path, path.read_bytes(), path.stat().st_mode & 0o7777))
        except FileNotFoundError:
            self.saved.append((path, None, None))

    def restore(self) -> None:
        for path, content, mode in reversed(self.saved):
            try:
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(content)
                    os.chmod(str(path), mode)
            except OSError as e:
                log.error("Could not restore %s: %s", path, e)


# ----------------------------------------------------------------------------- the includes


@dataclass(frozen=True)
class Wiring:
    """The three `$INCLUDE` lines that make FreeRADIUS read the generated files.

    They are not symmetrical, and the difference is a FreeRADIUS property, not a style choice:

      dictionary, clients.conf          relative to the raddb root
      mods-config/files/authorize       absolute, and resolved inside the CONTAINER, because the
                                        file's own directory is three levels down; it must also be
                                        the first line, since FreeRADIUS takes the first rule that
                                        matches and the stock file ends with a catch-all DEFAULT
    """

    raddb: Path
    include_dir: str      # directory of the generated files, relative to the raddb root
    container_raddb: str  # where that root is mounted in the FreeRADIUS container

    @classmethod
    def build(cls, raddb_dir: str, output_dir: Path, container_raddb: str) -> "Wiring":
        raddb = Path(raddb_dir).resolve()
        try:
            relative = output_dir.resolve().relative_to(raddb)
        except ValueError:
            raise SyncError(
                "--output-dir {} is not inside --raddb-dir {}, so the $INCLUDE lines cannot be "
                "written. Put the generated files under the raddb tree, or drop --raddb-dir and "
                "manage the includes by hand.".format(output_dir, raddb))
        wiring = cls(raddb, relative.as_posix(), container_raddb.rstrip("/"))
        for path in (wiring.dictionary, wiring.clients, wiring.authorize):
            if not path.is_file():
                raise SyncError("{} does not exist — {} is not a FreeRADIUS 3 tree.".format(
                    path, raddb))
        return wiring

    @property
    def dictionary(self) -> Path:
        return self.raddb / "dictionary"

    @property
    def clients(self) -> Path:
        return self.raddb / "clients.conf"

    @property
    def authorize(self) -> Path:
        return self.raddb / "mods-config" / "files" / "authorize"

    def targets(self, fabric: str) -> Dict[str, tuple]:
        """include file -> (the line it must hold, the prefix that marks a line as ours)."""
        return {
            "dictionary": (
                "$INCLUDE {}/dictionary.nvidia".format(self.include_dir),
                "$INCLUDE {}/dictionary.nvidia".format(self.include_dir)),
            "clients": (
                "$INCLUDE {}/clients-{}.conf".format(self.include_dir, fabric),
                "$INCLUDE {}/clients-".format(self.include_dir)),
            "authorize": (
                "$INCLUDE {}/{}/authorize-{}".format(
                    self.container_raddb, self.include_dir, fabric),
                "$INCLUDE {}/{}/authorize-".format(self.container_raddb, self.include_dir)),
        }

    def path_of(self, kind: str) -> Path:
        return {"dictionary": self.dictionary, "clients": self.clients,
                "authorize": self.authorize}[kind]


def _lines(path: Path) -> List[str]:
    return path.read_text(encoding="utf-8").splitlines()


def _write_lines(path: Path, lines: List[str]) -> None:
    """Keeps the file's own permissions — clients.conf is not one of ours to make 0640."""
    mode = path.stat().st_mode & 0o7777
    write_atomically(path, "\n".join(lines) + "\n", mode=mode)


def ensure_include(path: Path, line: str, first: bool, journal: Journal,
                   dry_run: bool) -> Optional[str]:
    """Puts `line` in `path` exactly once, in the right place. Returns what it changed, or None.

    Other fabrics' includes are left alone: one RADIUS server can serve several fabrics, and
    only this fabric's own line is this run's business.
    """
    lines = _lines(path)
    present = [i for i, text in enumerate(lines) if text.strip() == line]
    if present == [0] or (present and not first and len(present) == 1):
        return None
    without = [text for i, text in enumerate(lines) if i not in present]
    lines = [line] + without if first else without + [line]
    what = "{}: {}{}".format(path.name, "moved to line 1, " if present else "", line)
    if not dry_run:
        journal.record(path)
        _write_lines(path, lines)
    return what


def drop_includes(path: Path, prefix: str, journal: Journal, dry_run: bool) -> List[str]:
    """Removes every include that points into the generated directory with this prefix."""
    lines = _lines(path)
    keep = [text for text in lines if not text.strip().startswith(prefix)]
    dropped = [text.strip() for text in lines if text.strip().startswith(prefix)]
    if dropped and not dry_run:
        journal.record(path)
        _write_lines(path, keep)
    return ["{}: removed {}".format(path.name, text) for text in dropped]


def apply_wiring(wiring: Wiring, fabric: str, journal: Journal, dry_run: bool) -> List[str]:
    """All three includes, idempotently. Returns the changes made."""
    changes = []
    for kind, (line, _prefix) in wiring.targets(fabric).items():
        change = ensure_include(wiring.path_of(kind), line, kind == "authorize", journal, dry_run)
        if change:
            changes.append(change)
    return changes


class State:
    """What the last run learned, so an unchanged export (304) can still be compared with the
    files on disk. It holds the export and its ETag, never a secret."""

    def __init__(self, path: Path):
        self.path = path
        self.etag: Optional[str] = None
        self.export: Optional[dict] = None
        self.restart_pending = False
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
            self.etag = stored.get("etag")
            self.export = stored.get("export")
            self.restart_pending = bool(stored.get("restartPending"))
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as e:
            log.warning("State file %s is unreadable (%s); reading the full export.", path, e)

    def save(self) -> None:
        write_atomically(self.path, json.dumps(
            {"etag": self.etag, "export": self.export, "restartPending": self.restart_pending}))


# ----------------------------------------------------------------------------- one run


def restart_radius(command: str) -> None:
    """Runs the administrator's restart command without a shell.

    This must restart FreeRADIUS. A reload (SIGHUP) leaves the previous rules in place.
    """
    try:
        done = subprocess.run(shlex.split(command), capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SyncError("The restart command could not be run: {}".format(e))
    if done.returncode != 0:
        raise SyncError("The restart command exited with {}: {}".format(
            done.returncode, (done.stderr or done.stdout).strip()[:500]))


def run_command(command: str, label: str, stdin: Optional[str] = None,
                timeout: int = 120) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(shlex.split(command), input=stdin, capture_output=True,
                              text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SyncError("The {} could not be run: {}".format(label, e))


def check_configuration(command: str) -> None:
    """Asks FreeRADIUS whether it would start. Raises when it would not."""
    done = run_command(command, "check command")
    if done.returncode != 0:
        tail = "\n".join((done.stdout + done.stderr).strip().splitlines()[-5:])
        raise SyncError("FreeRADIUS refused the configuration:\n{}".format(tail))
    log.info("FreeRADIUS configuration check passed.")


def verify_with_radclient(args, credentials: Credentials, export: dict,
                          output_dir: Path, wiring: Optional[Wiring]) -> bool:
    """Asks the running server the same question a leaf will ask, and checks the VRF it answers.

    This separates "the rules are wrong" from "the switch or the supplicant is wrong" — the two
    look identical from the fabric, and only one of them is fixed here.
    """
    mappings = export.get("portMappings") or []
    if not mappings:
        log.info("Nothing to verify: the export holds no allocated port.")
        return True
    mapping = mappings[0]
    if args.verify_port:
        wanted = [m for m in mappings
                  if "{}:{}".format(m["nasIdentifier"], m["nasPortId"]) == args.verify_port]
        if not wanted:
            raise SyncError("--verify-port {} is not in the export.".format(args.verify_port))
        mapping = wanted[0]

    # radclient reads the secret from a file (-S) so it never reaches a command line. The file
    # lives in the generated directory because that is the one path the container also sees.
    secret_file = output_dir / ".radclient-secret"
    if args.verify_prefix and not wiring:
        raise SyncError("--verify through a command prefix needs --raddb-dir, so the secret file "
                        "can be named by the path the container sees.")
    secret_path = ("{}/{}/.radclient-secret".format(wiring.container_raddb, wiring.include_dir)
                   if args.verify_prefix else str(secret_file))
    request = ('User-Name = "{}"\nUser-Password = "{}"\n'
               'NAS-Identifier = "{}"\nNAS-Port-Id = "{}"\n').format(
        credentials.identity, credentials.password,
        mapping["nasIdentifier"], mapping["nasPortId"])
    command = "{} radclient -x -S {} {} auth".format(
        args.verify_prefix, shlex.quote(secret_path), args.radius_address).strip()
    try:
        write_atomically(secret_file, credentials.shared_secret, mode=0o644)
        done = run_command(command, "verify command", stdin=request, timeout=60)
    finally:
        try:
            secret_file.unlink()
        except OSError:
            pass

    answer = done.stdout + done.stderr
    port = "{} {}".format(mapping["nasIdentifier"], mapping["nasPortId"])
    if "Access-Accept" not in answer:
        log.error("RADIUS did not accept %s — the rules are wrong, the switch is not:\n%s",
                  port, "\n".join(answer.strip().splitlines()[-6:]))
        return False
    attribute = export["vendor"]["attribute"]
    found = re.search(re.escape(attribute) + r'\s*=\s*"([^"]*)"', answer)
    if not found:
        log.error("RADIUS accepted %s but sent no %s. The dictionary include is missing, and the "
                  "leaf will reject the session.", port, attribute)
        return False
    if found.group(1) != mapping["vrfName"]:
        log.error("RADIUS answered %s for %s; the export says %s. The server was reloaded instead "
                  "of restarted, or an older rule matches first.",
                  found.group(1), port, mapping["vrfName"])
        return False
    log.info("Verified: %s -> Access-Accept, %s = %s.", port, attribute, found.group(1))
    return True


# ----------------------------------------------------------------------------- status and clean


def _generated(output_dir: Path) -> List[Path]:
    return sorted(p for p in output_dir.glob("*")
                  if p.name.startswith(("clients-", "authorize-")) and p.is_file())


def report_status(args) -> int:
    """Prints the wiring and the faults in it. Nothing is changed. 0 when it is coherent."""
    output_dir = Path(args.output_dir)
    faults: List[str] = []
    print("generated files  {}".format(output_dir))
    if not output_dir.is_dir():
        print("  (the directory does not exist)")
        faults.append("the output directory does not exist")
    else:
        files = _generated(output_dir)
        dictionary = output_dir / "dictionary.nvidia"
        print("  {:<28} {}".format(
            "dictionary.nvidia", "present" if dictionary.is_file() else "MISSING"))
        if not dictionary.is_file():
            faults.append("dictionary.nvidia is missing — no VRF can be sent")
        for path in files:
            detail = ""
            if path.name.startswith("authorize-"):
                detail = "{} rule(s)".format(
                    sum(1 for line in _lines(path) if "NAS-Identifier ==" in line))
            elif path.name.startswith("clients-"):
                detail = "{} client(s)".format(
                    sum(1 for line in _lines(path) if line.strip().startswith("client ")))
            print("  {:<28} {:>5} B  {:<14} mode {:o}".format(
                path.name, path.stat().st_size, detail, path.stat().st_mode & 0o777))
        if not files:
            print("  (no clients or authorize file — no port can authenticate)")

    if not args.raddb_dir:
        print("\nincludes         (give --raddb-dir to check them)")
        return 1 if faults else 0

    wiring = Wiring.build(args.raddb_dir, output_dir, args.container_raddb)
    print("\nincludes         {}".format(wiring.raddb))
    included: List[str] = []
    for kind in ("dictionary", "clients", "authorize"):
        path = wiring.path_of(kind)
        prefix = "$INCLUDE {}/".format(
            wiring.include_dir if kind != "authorize"
            else "{}/{}".format(wiring.container_raddb, wiring.include_dir))
        hits = [(n, text.strip()) for n, text in enumerate(_lines(path), 1)
                if text.strip().startswith(prefix)]
        if not hits:
            print("  {:<28} none".format(path.name))
            continue
        for number, text in hits:
            target = output_dir / text.split("/")[-1]
            state = "ok" if target.is_file() else "TARGET MISSING"
            if not target.is_file():
                faults.append("{} includes {}, which does not exist — FreeRADIUS will not "
                              "start".format(path.name, target.name))
            if kind == "authorize" and number != 1:
                state += ", NOT LINE 1"
                faults.append("the authorize include is on line {}; the stock DEFAULT entry above "
                              "it will match first".format(number))
            included.append(target.name)
            print("  {:<28} line {:<4} {:<52} {}".format(path.name, number, text, state))

    if output_dir.is_dir():
        for path in _generated(output_dir):
            if path.name not in included:
                faults.append("{} exists but nothing includes it — it authorizes nothing".format(
                    path.name))
        if args.fabric:
            for name in ("clients-{}.conf".format(args.fabric), "authorize-{}".format(args.fabric)):
                if name not in included:
                    faults.append("fabric {} is not wired in: {} is not included".format(
                        args.fabric, name))
            stale = {n for n in included if n not in
                     ("dictionary.nvidia", "clients-{}.conf".format(args.fabric),
                      "authorize-{}".format(args.fabric))}
            for name in sorted(stale):
                print("\n  note: {} belongs to another fabric. That is supported — see "
                      "--clean to remove it.".format(name))

    print("\n{}".format("problems" if faults else "no problems found"))
    for fault in faults:
        print("  ! {}".format(fault))
    return 1 if faults else 0


def clean(args) -> int:
    """Takes the server back to the state before any fabric was wired in.

    Everything ONES generated goes, for every fabric, except the dictionary — it is identical for
    all of them and FreeRADIUS cannot send a VRF without it. The includes go BEFORE the files:
    an `$INCLUDE` pointing at a file that is gone is fatal at startup, and the container restarts
    on its own.
    """
    output_dir = Path(args.output_dir)
    journal, actions = Journal(), []
    wiring = Wiring.build(args.raddb_dir, output_dir, args.container_raddb) if args.raddb_dir \
        else None

    if wiring:
        for kind in ("clients", "authorize"):
            _line, prefix = wiring.targets("any")[kind]
            actions += drop_includes(wiring.path_of(kind), prefix, journal, args.dry_run)

    if output_dir.is_dir():
        for path in _generated(output_dir) + sorted(output_dir.glob(".state-*.json")):
            actions.append("removed {}".format(path.name))
            if not args.dry_run:
                journal.record(path)
                path.unlink()
    elif not args.dry_run:
        output_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(str(output_dir), 0o755)
        actions.append("created {}".format(output_dir))

    dictionary = output_dir / "dictionary.nvidia"
    content = render_dictionary({"vendor": DEFAULT_VENDOR})
    if not dictionary.is_file() or dictionary.read_text(encoding="utf-8") != content:
        actions.append("wrote dictionary.nvidia")
        if not args.dry_run:
            journal.record(dictionary)
            write_atomically(dictionary, content, mode=args.file_mode)
    if wiring:
        change = ensure_include(wiring.dictionary, wiring.targets(args.fabric or "any")
                                ["dictionary"][0], False, journal, args.dry_run)
        if change:
            actions.append(change)

    for action in actions:
        log.info("%s%s", "would " if args.dry_run else "", action)
    if not actions:
        log.info("Already clean: the dictionary and its include, nothing else.")
    if args.dry_run:
        return 0

    try:
        if args.check_command:
            check_configuration(args.check_command)
        if args.restart_command:
            restart_radius(args.restart_command)
            log.info("FreeRADIUS restarted — it now trusts no leaf and holds no rule.")
    except SyncError as e:
        journal.restore()
        log.error("%s", e)
        log.error("Nothing was changed: every file is back as it was.")
        return 1
    return 0


def sync_once(args, credentials: Credentials, tls: Optional[ssl.SSLContext]) -> bool:
    """Brings the files in line with ONES. Returns True when a file was (or would be) changed.

    Order matters: validate everything, then write, then restart. A failure before the write
    leaves FreeRADIUS on its previous, working files."""
    directory = Path(args.output_dir)
    wiring = Wiring.build(args.raddb_dir, directory, args.container_raddb) \
        if args.raddb_dir else None
    state = State(directory / ".state-{}.json".format(args.fabric))

    fetched = fetch_export(args.ones_url, args.fabric, args.token,
                           state.etag if state.export is not None else None, tls)
    export = fetched.export if fetched.export is not None else state.export
    validate_export(export)

    files = render_files(export, args.fabric, credentials)
    changed = changed_files(directory, files)
    log.info("Fabric %s: %d client(s), %d port mapping(s), %s.", args.fabric,
             len(export["clients"]), len(export["portMappings"]),
             "changed: " + ", ".join(changed) if changed else "no change")
    if args.dry_run:
        for change in apply_wiring(wiring, args.fabric, Journal(), True) if wiring else []:
            log.info("would wire %s", change)
        return bool(changed)

    journal = Journal()
    state.etag, state.export = fetched.etag, export
    if changed:
        # Recorded before the write: if the restart then fails, the next run retries it even
        # though the files no longer differ.
        state.restart_pending = True
        state.save()
        for file_name in changed:
            journal.record(directory / file_name)
            write_atomically(directory / file_name, files[file_name], mode=args.file_mode)
    wired = apply_wiring(wiring, args.fabric, journal, False) if wiring else []
    for change in wired:
        log.info("wired %s", change)
    if wired:
        # A new include is as good as a changed file: until the server reads it, nothing is
        # authorized, and the files on disk already look finished.
        state.restart_pending = True

    try:
        if (changed or wired) and args.check_command:
            check_configuration(args.check_command)
    except SyncError:
        journal.restore()
        log.error("Nothing was changed: every file is back as it was.")
        raise

    if state.restart_pending and args.restart_command:
        restart_radius(args.restart_command)
        log.info("FreeRADIUS restarted.")
    state.restart_pending = False
    state.save()

    if args.verify and not verify_with_radclient(args, credentials, export, directory, wiring):
        raise SyncError("The server does not answer as the export says it should.")
    return bool(changed or wired)


# ----------------------------------------------------------------------------- command line


def _secret(file_path: Optional[str], env_name: str, label: str, required: bool = True) -> str:
    """A secret comes from a file or the environment, never from the command line, where every
    user of the machine could read it with `ps`."""
    if file_path:
        try:
            return Path(file_path).read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as e:
            raise SyncError("The {} file cannot be read: {}".format(label, e))
    value = os.environ.get(env_name, "")
    if not value and required:
        raise SyncError("No {}: give its file option or set {}.".format(label, env_name))
    return value


def parse_args(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Write FreeRADIUS files from the 802.1X RADIUS export of an ONES fabric, "
                    "wire them in, restart the server and prove it answers.")
    parser.add_argument("--ones-url", help="base URL of the ONES fabric manager")
    parser.add_argument("--fabric", help="fabric name in ONES")
    parser.add_argument("--output-dir",
                        help="directory for the generated files; defaults to "
                             "<raddb-dir>/ones-dot1x")
    parser.add_argument("--raddb-dir", metavar="PATH",
                        help="root of the FreeRADIUS tree. Given it, the script also writes and "
                             "maintains the three $INCLUDE lines that make the server read the "
                             "generated files")
    parser.add_argument("--container-raddb", default="/etc/raddb", metavar="PATH",
                        help="where --raddb-dir is mounted inside the FreeRADIUS container; the "
                             "authorize include must name that path (default: /etc/raddb)")
    parser.add_argument("--file-mode", default="0640", metavar="MODE",
                        help="mode of the generated files (default: 0640). They hold the shared "
                             "secret, so widen it only where the FreeRADIUS user is not in the "
                             "owning group — a container lab usually needs 0644")
    parser.add_argument("--check-command", metavar="CMD",
                        help="run before the restart, e.g. 'docker exec dot1x-radius "
                             "/usr/sbin/freeradius -XC'. If it fails, every file this run touched "
                             "is put back and the server is not restarted")
    parser.add_argument("--verify", action="store_true",
                        help="after the restart, ask the server with radclient for the first "
                             "allocated port and check the VRF it answers")
    parser.add_argument("--verify-prefix", default="", metavar="CMD",
                        help="how to reach radclient, e.g. 'docker exec -i dot1x-radius'. The -i "
                             "matters: radclient reads the request from stdin")
    parser.add_argument("--verify-port", metavar="LEAF:PORT",
                        help="verify this port instead of the first one in the export")
    parser.add_argument("--radius-address", default="127.0.0.1:1812", metavar="HOST:PORT",
                        help="where --verify sends its request (default: 127.0.0.1:1812)")
    parser.add_argument("--status", action="store_true",
                        help="report the files and includes on disk, and what is wrong with "
                             "them; contact nothing and change nothing")
    parser.add_argument("--clean", action="store_true",
                        help="remove every fabric's generated files and includes, keep and "
                             "repair the dictionary, then restart. The pre-demo reset, and the "
                             "cure for a server still wired to a fabric that no longer exists")
    parser.add_argument("--identity", default=os.environ.get("DOT1X_IDENTITY"),
                        help="the fabric's one supplicant user name (or DOT1X_IDENTITY)")
    parser.add_argument("--token-file", help="file with the ONES bearer token (or ONES_TOKEN)")
    parser.add_argument("--secret-file",
                        help="file with the RADIUS shared secret (or DOT1X_SHARED_SECRET)")
    parser.add_argument("--password-file",
                        help="file with the supplicant password (or DOT1X_PASSWORD)")
    parser.add_argument("--restart-command", "--reload-command", dest="restart_command",
                        help="run after a change; must RESTART FreeRADIUS, e.g. "
                             "'systemctl restart freeradius'. A reload (SIGHUP) does not apply "
                             "rule changes")
    parser.add_argument("--interval", type=int, default=0, metavar="SECONDS",
                        help="keep running and check this often; 0 (default) runs once")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would change; write nothing and restart nothing")
    parser.add_argument("--ca-file", help="CA certificate that signed the ONES certificate")
    parser.add_argument("--insecure", action="store_true",
                        help="do not verify the ONES certificate (lab use)")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    if args.status and args.clean:
        parser.error("--status and --clean are different jobs; run one, then the other")
    if args.fabric and (not SAFE_NAME.match(args.fabric) or "/" in args.fabric):
        parser.error("--fabric may hold only letters, digits and . _ : -")
    if not args.output_dir:
        if not args.raddb_dir:
            parser.error("--output-dir is required, or --raddb-dir to default it to "
                         "<raddb-dir>/ones-dot1x")
        args.output_dir = str(Path(args.raddb_dir) / "ones-dot1x")
    try:
        args.file_mode = int(args.file_mode, 8)
    except ValueError:
        parser.error("--file-mode must be octal, e.g. 0640")
    # --status and --clean never contact ONES and never render a rule, so they ask for neither
    # a fabric nor a credential. Everything else does.
    if not (args.status or args.clean):
        for option in ("ones_url", "fabric"):
            if not getattr(args, option):
                parser.error("--{} is required".format(option.replace("_", "-")))
        if not args.identity:
            parser.error("--identity (or DOT1X_IDENTITY) is required")
    if args.verify and not (args.status or args.clean) and not args.restart_command:
        log.warning("--verify without --restart-command checks a server that may still be "
                    "running the previous rules.")
    if args.interval < 0:
        parser.error("--interval cannot be negative")
    return args


def tls_context(args) -> Optional[ssl.SSLContext]:
    if not args.ones_url.lower().startswith("https"):
        return None
    if args.insecure:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    return ssl.create_default_context(cafile=args.ca_file)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.status:
            return report_status(args)
        if args.clean:
            return clean(args)
        if not Path(args.output_dir).is_dir():
            raise SyncError("Output directory {} does not exist.".format(args.output_dir))
        args.token = _secret(args.token_file, "ONES_TOKEN", "ONES token", required=False)
        credentials = Credentials(
            _secret(args.secret_file, "DOT1X_SHARED_SECRET", "shared secret"),
            args.identity,
            _secret(args.password_file, "DOT1X_PASSWORD", "supplicant password"))
        validate_credentials(credentials)
        tls = tls_context(args)
    except SyncError as e:
        log.error("%s", e)
        return 2

    while True:
        try:
            sync_once(args, credentials, tls)
            failed = False
        except SyncError as e:
            # The files were not touched or are complete; FreeRADIUS keeps answering.
            log.error("%s", e)
            failed = True
        if args.interval == 0:
            return 1 if failed else 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
