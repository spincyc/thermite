"""Thermite's install transactions: install (and install --clean),
upgrade, uninstall (and --purge), rollback to an earlier site commit, and
revert to the version kept before the last one.

Each first prepares everything it can while Thermite keeps running: the
configuration, packages, the boot test, the pinned images, and the room the
install engine (lib/oh_install/engine.py, run as root) needs to set the
installed version aside. Then the engine begins the transaction, guards the
boot (thermite.target stays disabled), and once Thermite is stopped collects
the installed version. The new version is switched in by the ordinary
install steps (an uninstall switches in nothing; a revert has the engine
put the kept version back) and verified by its health; only then does the
engine commit it. A failure from begin on rolls the transaction back in the
same run and the version that ran before runs again: the rollback is the
only undo.

The operator keeps its own record of each transaction in the site's
var/transaction/<id>/: record.json, the inputs it handed the engine, the
operator files it set aside (F3) and the gateway's attempt record.
var/transaction/open names a transaction that has not finished; the next
owner command that runs a transaction finishes or rolls it back first, then
stops and says so, and thermite status names it.

All of it runs inside the site's transaction scope (scoped, and
lib/oh_install/scope.py): one lock from before an earlier transaction is
looked for until this one has committed or rolled back, so that a second
run reports the first as in progress instead of rolling it back under its
owner; SIGHUP and SIGTERM as an interrupt that rolls back in the same run;
and sudo's credentials kept fresh from begin on.
"""
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import time
from typing import Callable

import oh_cli
import oh_music as music
import oh_units
from oh_install import access, engine, manifest, runner, scope, steps
from oh_install.ingress import NativeIngress, NativeIngressPrerequisites
from oh_install.model import Check, Command, Step, Task
from oh_install.system import System

#: The exit statuses of a transaction's outcomes, for every owner command
#: that runs one.
COMMITTED, REFUSED, ROLLED_BACK, UNHEALTHY, STUCK, INTERRUPTED = 0, 1, 3, 4, 5, 130
#: The interpreter that runs the engine as root: the system's, isolated.
PYTHON = "/usr/bin/python3"
#: The file naming the transaction that has not finished, in var/transaction.
OPEN = "open"
#: How long the reinstated version's health waits for initializing Things.
SETTLE = 120
#: The engine verbs that only read. Every other one changes the host, and
#: its command exists only inside the transaction scope (Transaction.argv).
READING = ("plan", "status")


def transactions(var: Path) -> Path:
    return Path(var) / "transaction"


def open_transaction(var: Path) -> str | None:
    """The id of the install transaction that has not finished, if any."""
    try:
        value = (transactions(var) / OPEN).read_text().strip()
    except FileNotFoundError:
        return None
    return value or None


#: The owner commands that run an install transaction, as their records
#: name them, and what they are doing.
DOING = {"install": "installing", "upgrade": "upgrading", "uninstall": "uninstalling",
         "rollback": "rolling back", "revert": "reverting"}
#: What the messages call a transaction of these kinds.
NAMES = {"clean": "Clean install", "purge": "Purge", "revert": "Revert"}


SPELLED = scope.SPELLED


def command(site: Path, verb: str = "upgrade") -> str:
    """The owner command, for this site; each resolves an unfinished
    transaction before anything else."""
    return f"thermite {SPELLED.get(verb, verb)} --config {shlex.quote(str(site))}"


def scoped(site: Path, system: System, verb: str, body: Callable[[], int | None], *, dry_run: bool = False):
    """What `body()` returns, run inside the site's transaction scope:
    whatever looks for, begins, resolves or rolls back a transaction goes
    through here (resolve, run and roll_back refuse to work outside it).
    When another run holds the scope, say who and return REFUSED: nothing
    is changed. A dry run only reads, and takes no scope."""
    if dry_run:
        return body()
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(scope.Scope(Path(site) / "var", system, verb))
        except scope.InProgress as busy:
            system.say(f"Nothing was changed: {busy.holder} is in progress for this site. Run "
                       f"{command(site, verb)} again once it has ended; thermite status says whether it has.")
            return REFUSED
        return body()


def in_progress(site: Path) -> scope.Holder | None:
    """The run that holds the site's transaction scope now, if any."""
    return scope.running(Path(site) / "var")


def upgrade_command(site: Path) -> str:
    return command(site, "upgrade")


def escaped(site: Path, verb: str, exc) -> str:
    """What to say of a failed command no step handled (a
    CalledProcessError): never that nothing changed, since an install
    transaction may have begun."""
    program = Path(str(exc.cmd[0] if isinstance(exc.cmd, (list, tuple)) and exc.cmd else exc.cmd)).name
    id = open_transaction(Path(site) / "var")
    if id:
        return (f"a step failed ({program} exited {exc.returncode}); install transaction {id} has not finished: "
                f"run {pending_command(site)} to finish or roll it back")
    return f"a step failed ({program} exited {exc.returncode}); no install transaction is open: run " \
           f"{command(site, verb)} again to go on"


def pending_command(site: Path) -> str:
    """The owner command that resolves the open transaction: the one that
    began it."""
    var = Path(site) / "var"
    try:
        verb = Transaction.load(var, open_transaction(var) or "").record.get("verb")
    except (OSError, ValueError):
        verb = None
    return command(site, verb if verb in DOING else "upgrade")


def _write(path: Path, data: bytes) -> None:
    """An operator file, private, replaced whole."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name("." + path.name + ".partial")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _json(path: Path, value) -> None:
    _write(path, (json.dumps(value, indent=2, sort_keys=True) + "\n").encode())


def _here(record: dict, site: Path) -> dict:
    """`record` as it reads where the site is now.

    A record names its site, and the operator's files it set aside, by the
    absolute paths they had when it was written. Every release reads them
    so, and an earlier one reads this one's: the launcher's release resolves
    a transaction the new one left open. Read after the site directory was
    moved, they are the same files below the site the command was given, so
    nothing is put back where the site used to be. A path that was not below
    the site stays as recorded, for put_back to refuse."""
    written = record.get("site")
    if not isinstance(written, str) or Path(written) == site:
        return record
    asides = record.get("asides")
    if isinstance(asides, dict):
        record["asides"] = {(str(site / Path(path).relative_to(written)) if Path(path).is_relative_to(written)
                             else path): aside for path, aside in asides.items()}
    record["site"] = str(site)
    return record


def _allocated(path: Path) -> int:
    """Bytes allocated below `path`: what a copy of it may need."""
    total = 0
    for directory, _, names in os.walk(path):
        for name in names:
            try:
                total += os.lstat(os.path.join(directory, name)).st_blocks * 512
            except OSError:
                pass
    return total


@dataclasses.dataclass
class Transaction:
    """One install transaction, as the operator records it."""

    var: Path
    id: str
    record: dict

    @property
    def directory(self) -> Path:
        return transactions(self.var) / self.id

    @property
    def site(self) -> Path:
        return Path(self.record["site"])

    @property
    def root(self) -> Path:
        return Path(self.record["root"])

    @property
    def engine(self) -> Path:
        """The copy of the engine this transaction began with; any copy
        hands a begun transaction to the one root pinned."""
        copy = self.directory / "engine.py"
        return copy if copy.is_file() else Path(engine.__file__)

    @property
    def pinned(self) -> Path:
        return self.root / ".transaction" / self.id / "engine.py"

    def file(self, name: str) -> Path:
        return self.directory / name

    @property
    def verb(self) -> str:
        return self.record.get("verb", "upgrade")

    @property
    def name(self) -> str:
        """What the messages call it: Upgrade, Install, Clean install..."""
        return NAMES.get(self.record.get("kind"), self.verb.capitalize())

    @property
    def rerun(self) -> str:
        return command(self.site, self.verb)

    def argv(self, verb: str, *args) -> tuple[str, ...]:
        if verb not in READING:
            scope.held(self.var)
        named = ("--id", self.id) if verb not in READING else ()
        return (PYTHON, "-I", "-S", str(self.engine), verb, "--root", str(self.root), *named, *map(str, args))

    def command(self, verb: str, *args) -> Command:
        # A stage keeps the engine behind its spinner: its result line goes,
        # its warnings (a target that would not start) show.
        return Command(self.argv(verb, *args), root=True, show_output="stderr")

    def save(self, **changes) -> None:
        self.record.update(changes)
        _json(self.file("record.json"), self.record)

    @classmethod
    def create(cls, context: steps.Context, id: str, *, kind: str, verb: str, before: str | None,
               after: str | None, previous: str | None, gid: int, installed: bool, history: bool,
               pinned: bool = True, then: dict | None = None) -> Transaction:
        """`before`/`after`: the site commits of the version that runs and of
        the one installed. `installed`: whether a version of Thermite runs
        before it, to come back if it rolls back. `history`: whether it
        deploys a site commit, so that a rollback is recorded in thermite
        history. `pinned`: whether the site was moved to `after` for it (a
        pin commit made for it, or a revert's reset back), to undo if it
        does not commit. `then`: the operator's side of its commit
        (committed())."""
        transaction = cls(context.var, id, {
            "version": 1, "id": id, "kind": kind, "verb": verb, "site": str(context.area),
            "root": str(context.installation.root), "state": str(context.layout.root), "gid": gid,
            "head_before": before, "head_after": after, "installed": installed, "history": history,
            "pinned": pinned,
            "application": {"current": (context.application or {}).get("digest"), "previous": previous},
            "then": dict(then or {}), "asides": {}, "phase": "preparing"})
        transaction.directory.mkdir(mode=0o700, parents=True)
        _write(transaction.directory / "engine.py", Path(engine.__file__).read_bytes())
        transaction.save()
        return transaction

    @classmethod
    def load(cls, var: Path, id: str) -> Transaction:
        record = json.loads((transactions(var) / id / "record.json").read_text())
        if not isinstance(record, dict) or record.get("id") != id:
            raise ValueError(f"{transactions(var) / id / 'record.json'} is not transaction {id}'s record")
        # The site as the command names it (oh_paths.select_args): made
        # absolute, never normalized, as the record was written.
        return cls(Path(var), id, _here(record, Path(var).parent.absolute()))

    # The open pointer ----------------------------------------------------

    def open(self) -> None:
        _write(transactions(self.var) / OPEN, (self.id + "\n").encode())

    def close(self, phase: str) -> None:
        self.save(phase=phase)
        if open_transaction(self.var) == self.id:
            (transactions(self.var) / OPEN).unlink()

    # Operator files (F3) -------------------------------------------------

    def set_aside(self, paths) -> None:
        """Copy the operator's own files the switch may rewrite: the runtime
        token, the Grafana password, runtime credentials and the gateway
        profile. A rollback puts them back as they were, or removes them."""
        asides = {}
        for number, path in enumerate(paths):
            path = self._own(path)
            if path.is_file() and not path.is_symlink():
                aside = self.file("operator") / str(number)
                _write(aside, path.read_bytes())
                asides[str(path)] = aside.name
            elif not path.exists() and not path.is_symlink():
                asides[str(path)] = None
        self.save(asides=asides)

    def _own(self, path) -> Path:
        """A file of the operator's that a record may name: one in the site.
        Nothing else is ever copied aside, written or removed for a record."""
        path = Path(path)
        if self.site not in path.parents or ".." in path.relative_to(self.site).parts:
            raise ValueError(f"{path} is not in the site {self.site}, and transaction {self.id} sets aside and "
                             "puts back only the operator's files there: none of them was touched. If "
                             f"{self.file('record.json')} names it, remove that entry from its asides, then run "
                             f"{self.rerun} again")
        return path

    def put_back(self) -> None:
        asides = [(self._own(path), aside) for path, aside in self.record.get("asides", {}).items()]
        for path, aside in asides:
            if aside is None:
                path.unlink(missing_ok=True)
            else:
                _write(path, (self.file("operator") / aside).read_bytes())

    # The site pin (F7) ---------------------------------------------------

    def unpin(self, system: System) -> None:
        """Undo the pin commit made for this transaction, so the site pins
        the version that runs; say how when that cannot be done safely.
        Rerunning it finishes a reset that stopped partway."""
        before, after = self.record.get("head_before"), self.record.get("head_after")
        site = shlex.quote(str(self.site))
        if not self.record.get("pinned", True):
            return
        if before is None:
            system.say("   The site may still pin the new release: its revision before the transaction is not known. "
                       f"Review `git -C {site} log -2` and revert the pin commit if it is there.")
            return
        if before == after:
            return
        # A revert's pin reset went back to an ancestor; undoing it goes forward.
        back = (f"git -C {site} merge --ff-only {before[:12]}" if self.record.get("kind") == "revert"
                else f"git -C {site} revert --no-edit {after[:12]}")
        reset_site(system, self.site, expected=after, previous=before, back=back, indent="   ")

    # What root's engine says ---------------------------------------------

    def journal(self, system: System) -> dict | None:
        """This transaction as engine status reports it; None when begin
        never wrote its journal. ValueError when status cannot run."""
        code = runner.perform(Command(("-v",), root=True, terminal=True), system, self.site, root_confirmed=True)
        if code:
            raise ValueError("sudo authentication is needed to read the install engine's journal")
        code, out = system.capture(("sudo", "-n", *self.argv("status", "--json")), diagnostics=True)
        try:
            found = json.loads(out) if code == 0 else None
        except ValueError:
            found = None
        if not isinstance(found, list):
            raise ValueError(f"the install engine's status failed (exit status {code})")
        return next((each for each in found if each.get("id") == self.id and each.get("phase")), None)


def _operator(record: dict, system: System, argv: tuple[str, ...]) -> Command:
    """An owner command with the thermite group, as steps.operator_command."""
    if record["gid"] in system.process_groups():
        return Command(argv)
    if system.which("sg"):
        return Command(("sg", steps.NAME, "-c", shlex.join(argv)))
    return Command(("-u", system.login(), *argv), root=True)


# Steps of the transaction ---------------------------------------------------

class Prefetch(Step):
    """Every pinned image, pulled before anything stops."""

    title = "Container images"
    always = True

    def __init__(self, context: steps.Context):
        self.context = context
        self.pulled: list[str] = []

    def check(self, system: System) -> Check:
        return Check(False, f"the {len(manifest.images(self.context))} pinned images, pulled while Thermite runs")

    def actions(self, system: System) -> list:
        return [Task("pull each pinned image that is not here yet", self.fetch)]

    def fetch(self, system: System) -> int | None:
        code, pulled = steps.pull_missing(self.context, system, manifest.images(self.context))
        self.pulled += pulled
        return code


class Room(Step):
    """The inputs the engine reads, and the room it needs, before anything
    stops; too little refuses the transaction with the table (9-Q15)."""

    title = "Room to set the installed version aside"
    always = True

    def __init__(self, transaction: Transaction, inputs):
        self.transaction = transaction
        self.inputs = inputs

    def check(self, system: System) -> Check:
        return Check(False, "what the install engine copies aside, and the free space for it")

    def actions(self, system: System) -> list:
        return [Task("write the transaction's inputs and ask the install engine for the room it needs", self.measure)]

    def measure(self, system: System) -> int | None:
        self.inputs(system)
        transaction = self.transaction
        code = runner.perform(Command(("-v",), root=True, terminal=True), system, transaction.site)
        if code:
            return code
        code, out = system.capture(("sudo", "-n", *transaction.argv("plan", "--desired",
                                                                     transaction.file("desired.json"))), diagnostics=True)
        try:
            space = json.loads(out)
        except ValueError:
            space = None
        # The table explains a refusal; when the room is there, only
        # --verbose asks for it.
        if space is not None and (code == engine.SHORT or code == 0 and oh_cli.switches.verbose):
            for line in engine.describe_space(space, transaction.root).splitlines():
                system.say("   " + line)
        return code or (0 if space is not None else 1)


class Begin(Step):
    """Record the transaction: the operator's record and open pointer, then
    the engine's journal, as root, with the engine pinned beside it."""

    title = "Begin the install transaction"
    always = True

    def __init__(self, transaction: Transaction, paths):
        self.transaction = transaction
        self.paths = paths

    def check(self, system: System) -> Check:
        return Check(False, f"transaction {self.transaction.id}")

    def actions(self, system: System) -> list:
        transaction = self.transaction
        release = (("--release", transaction.file("release.json")) if transaction.file("release.json").exists()
                   else ())
        return [Task("set aside the operator's own files and mark the transaction open", self.opened),
                transaction.command("begin", "--desired", transaction.file("desired.json"),
                                    "--operator", transaction.file("operator.json"), *release)]

    def opened(self, system: System) -> int:
        self.transaction.set_aside(self.paths)
        self.transaction.save(phase="open")
        self.transaction.open()
        return 0


class Engine(Step):
    """One engine verb, as root, with the engine root pinned at begin."""

    always = True

    def __init__(self, transaction: Transaction, verb: str, title: str, detail: str, *args):
        self.transaction = transaction
        self.verb = verb
        self.title = title
        self.detail = detail
        self.args = args

    def check(self, system: System) -> Check:
        return Check(False, self.detail)

    def actions(self, system: System) -> list:
        return [self.transaction.command(self.verb, *self.args)]


class Authorize(Step):
    """sudo -v, so the commit or rollback after a long verification does
    not wait at a password prompt (9-Q9)."""

    title = "Authorize the commit or rollback"
    always = True

    def check(self, system: System) -> Check:
        return Check(False, "sudo credentials fresh")

    def actions(self, system: System) -> list:
        return [Command(("-v",), root=True, terminal=True)]


class Confirm(Step):
    """Typing a path, for a transaction whose commit deletes what is under
    it: nothing has stopped yet, and declining refuses it."""

    always = True

    def __init__(self, title: str, path: Path, warning: str | Callable[[System], str]):
        self.title = title
        self.path = Path(path)
        #: What it deletes; a function of the host when that depends on it.
        self.warning = warning

    def check(self, system: System) -> Check:
        return Check(False, f"type {self.path} to confirm")

    def actions(self, system: System) -> list:
        return [Task(f"type {self.path} to confirm", self.confirm, interactive=True)]

    def confirm(self, system: System) -> int:
        system.say("   " + (self.warning(system) if callable(self.warning) else self.warning))
        typed = system.ask(f"   Type {self.path} to go on: ").strip()
        if typed != str(self.path):
            system.say(f"   That is not {self.path}; nothing was changed.")
            return 1
        return 0


class ClearState(Step):
    """A clean install's fresh start, inside the transaction: the deploy's
    records and the operator's credential copies, which collect copied
    aside and Begin set aside, go; the state trees already moved aside
    whole. A rollback puts all of it back."""

    title = "Clear the state the clean install replaces"
    always = True

    def __init__(self, context: steps.Context, files):
        self.context = context
        self.files = list(files)

    def check(self, system: System) -> Check:
        return Check(False, "the deploy records and local credential copies, set aside first")

    def actions(self, system: System) -> list:
        records = [str(path) for path in self.files]
        return [*([Command(("rm", "-f", "--", *records), root=True)] if records else []),
                Command(("rm", "-f", "--", *map(str, operator_files(self.context)[:3])))]


# What each transaction does -------------------------------------------------

@dataclasses.dataclass
class Work:
    """One transaction's own part: its engine kind, the owner command that
    runs it, what it prepares while Thermite runs, what it switches in and
    how it verifies, and what commit records (None: the installed release
    carries over)."""

    kind: str
    verb: str
    preparation: list[Step]
    switching: list[Step]
    verification: list[Step]
    release: dict | None
    #: The desired items, when not those the switching steps declare.
    items: Callable[[System], list[manifest.Item]] | None = None
    pull: bool = True
    confirm: Step | None = None
    #: Whether the engine puts the kept version back (a revert).
    reinstate: bool = False
    #: The operator's own side of the commit, as data the record keeps, so
    #: that whichever run finishes the commit does it (committed()):
    #: {"select": the owner command ~/.local/bin/thermite selects then}.
    then: dict = dataclasses.field(default_factory=dict)
    #: The step whose deferred callback relay needs one more install.
    gateway: Step | None = None
    #: Units to stop during a scoped upgrade (None stops all of thermite.slice).
    stop_units: list[str] | None = None
    #: Paths whose existing trees/files are untouched by a scoped upgrade.
    untouched: list[str] = dataclasses.field(default_factory=list)
    #: Component summary for scoped upgrades: {"restarted": [...], "unchanged": [...]}.
    scope: dict[str, list[str]] | None = None


def release(context: steps.Context) -> dict:
    """What commit records about this version."""
    return {"release": {"site": context.head, "configuration": context.conf_digest,
                        "hostname": context.hostname, "address": context.address},
            "pins": {**manifest.pins(context), **steps.addon_pins(context)},
            "images": manifest.images(context),
            "application": (context.application or {}).get("digest")}


def preparation(context: steps.Context) -> list[Step]:
    """What the transaction needs that is the host's, never an item: done
    while Thermite runs. It ends with the installation root, which the
    transaction plans and begins inside."""
    return [*steps.configuration_steps(context), steps.ShareLogins(context), steps.Packages(context),
            NativeIngressPrerequisites(context),
            steps.AppArmorService(), steps.AddonFiles(context), steps.GatewayWheels(context),
            *([steps.AtvWheels(context)] if context.needs_atv else []),
            steps.BootTest(context), steps.Account(context),
            steps.InstallationRoot(context)]


def switching(context: steps.Context, transaction: str | None, how: str = "upgrade") -> list[Step]:
    """The new version, installed over the collected one, and started."""
    native = steps.NativeDeadline.of(context)
    deployment = steps.Deploy(context)
    deployment.how = how
    # Music Assistant's steps only for a host that runs it.
    playing = music.enabled(context.host)
    return [steps.StateDirectories(context), steps.MetricsDirectories(context),
            *([steps.MusicDirectories(context)] if playing else []),
            *([steps.ClimateDirectories(context)] if context.needs_climate else []),
            *([steps.AppliancesDirectories(context)] if context.needs_appliances else []),
            *([steps.PowerDirectories(context)] if context.needs_power else []),
            steps.Units(context), steps.ShareCredentials(context), steps.NodeConfinement(context),
            steps.NativePreparation(context), steps.AddonRepository(context),
            NativeIngress(context), deployment,
            *([steps.AtvEnvironment(context)] if context.needs_atv else []),
            steps.Services(context, restart_runtime=context.restart_runtime, prefetched=True),
            *([steps.MusicServices(context, prefetched=True)] if playing else []), steps.Answers(context, native),
            steps.Token(context, native), *steps.gateway_steps(context, native, transaction=transaction),
            steps.MetricsToken(context), steps.GrafanaPassword(context), steps.MetricsServices(context, prefetched=True),
            steps.StartTarget(context), steps.NativeReady(context, native)]


def verification(context: steps.Context) -> list[Step]:
    # The binding repairs' own check only for a house that runs one.
    try:
        repaired = bool(steps.binding_repairs(context))
    except steps.oh_addons.AddonError:
        repaired = False
    return [Authorize(), steps.MetricsAnswer(context),
            *([steps.MusicAnswer(context)] if music.enabled(context.host) else []), steps.RuleSwitches(context),
            *([steps.BindingRepairs(context)] if repaired else []), steps.Health(context)]


def operator_files(context: steps.Context) -> list[Path]:
    return [context.area / context.token_file, context.area / context.grafana_password_file,
            context.area / context.runtime_credentials_file, context.var / "gateway/current.json"]


def install_work(context: steps.Context, id: str | None, *, kind: str = "install", verb: str | None = None) -> Work:
    """Install, upgrade, a clean install or a rollback to an earlier
    commit: the version `context` describes, installed over the one that
    runs. A clean install moves the runtime state trees aside whole and
    clears the deploy's records and local credential copies; the commit
    deletes what was moved aside."""
    verb = verb or ("upgrade" if kind == "upgrade" else "install")
    changes = switching(context, id, "upgrade" if kind == "upgrade" else "rollback" if verb == "rollback"
                        else "install")
    gateway = next((step for step in changes if hasattr(step, "deferred")), None)
    proof = [access.GatewayInputs(gateway)] if gateway is not None else []
    work = Work(kind, verb, [*preparation(context), *proof], changes, verification(context), release(context),
                gateway=gateway)
    if kind == "clean":
        root = context.installation.root
        layout = context.layout

        def items(system: System) -> list[manifest.Item]:
            # Music Assistant's state goes too, shared once the host has no
            # music:.
            declared = manifest.desired(changes, system, root)
            return [manifest.Item(item.path, "tree-move") if (item.cls in ("tree", "shared-pinned")
                                                              or item.path == layout.music)
                    and engine.below(item.path, layout.root) else item for item in declared]

        files = [item.path for step in changes if isinstance(step, steps.Deploy)
                 for item in step.desired(None) if item.cls == "file"]
        work.items = items
        work.switching = [ClearState(context, files), *changes]
        work.confirm = Confirm(
            "Confirm the clean install", layout.root,
            lambda system: f"This clean install deletes the state under {layout.root} once it commits: accounts, "
            "pairings, credentials, the deploy's records"
            + (", Music Assistant's settings and library" if steps.music_state(context, system) else "")
            + " and monitoring data; it "
            f"also clears {context.token_file}, {context.grafana_password_file} and "
            f"{context.runtime_credentials_file}. Logs, the deploy history and old backups stay; so do the "
            "site's configuration and the gateway's identity and TLS state. Until the commit a rollback puts "
            "all of it back.")
    return work


def uninstall_work(context: steps.Context, id: str | None, *, purge: bool = False) -> Work:
    """Uninstall: Thermite stopped and its root files, units, filter and
    confinement set aside; its state stays and is recorded, so a later
    install finds it. --purge also moves runtime/ and access/ aside whole
    and, at the commit, removes them with the installed manifest, the
    images and every transaction."""
    root = context.installation.root
    work = Work("purge" if purge else "uninstall", "uninstall", [], [], [Authorize()], None,
                items=lambda system: [], pull=False)
    if purge:
        work.items = lambda system: [manifest.Item(root / "access", "tree-move"),
                                     manifest.Item(root / "runtime", "tree-move")]
        work.confirm = Confirm(
            "Confirm the purge", root,
            f"This purge deletes {root}/runtime and {root}/access once it commits: accounts, pairings, credentials, "
            "history, monitoring data, backups, and the gateway's identity, TLS state and releases; also Thermite's "
            "images and the installed manifest. Nothing brings them back but a copy you made.")
    return work


def _wanted_hashes(context: steps.Context) -> dict[str, dict[str, str]]:
    """Desired per-tree file SHA-256 maps, matching oh_deploy.install()'s record."""
    import oh_deploy as deploy
    import oh_metrics as metrics
    if context.prepared is not None:
        files = context.prepared
        conf = {p[len("conf/"):]: b for p, b in files.items() if p.startswith("conf/")}
        tree = {p[len("metrics/"):]: b for p, b in files.items() if p.startswith("metrics/")}
        atv_app = {p: files[p] for p in deploy.ATV_APP if p in files}
        climate_app = {p: files[p] for p in deploy.CLIMATE_APP if p in files}
        appliances_app = {p: files[p] for p in deploy.APPLIANCES_APP if p in files}
        power_app = {p: files[p] for p in deploy.POWER_APP if p in files}
        exporter = {p: files[p] for p in metrics.EXPORTER_APP if p in files}
    else:
        conf = deploy.read_tree(context.area / "conf") if (context.area / "conf").is_dir() else {}
        tree = deploy.read_tree(context.area / "metrics") if (context.area / "metrics").is_dir() else {}
        atv_app = {p: deploy.Blob((context.area / p).read_bytes()) for p in deploy.ATV_APP if (context.area / p).is_file()}
        climate_app = {p: deploy.Blob((context.area / p).read_bytes()) for p in deploy.CLIMATE_APP if (context.area / p).is_file()}
        appliances_app = {p: deploy.Blob((context.area / p).read_bytes()) for p in deploy.APPLIANCES_APP if (context.area / p).is_file()}
        power_app = {p: deploy.Blob((context.area / p).read_bytes()) for p in deploy.POWER_APP if (context.area / p).is_file()}
        exporter = {p: deploy.Blob((context.area / p).read_bytes()) for p in metrics.EXPORTER_APP if (context.area / p).is_file()}
    trust = deploy.gateway_trust(context.host) if tree else None
    if trust is not None:
        tree = {**tree, metrics.GATEWAY_TRUST: trust}
    return {
        "conf": {p: deploy.sha256(b.data) for p, b in conf.items()},
        "atv_app": {p: deploy.sha256(b.data) for p, b in atv_app.items()},
        "climate_app": {p: deploy.sha256(b.data) for p, b in climate_app.items()},
        "appliances_app": {p: deploy.sha256(b.data) for p, b in appliances_app.items()},
        "power_app": {p: deploy.sha256(b.data) for p, b in power_app.items()},
        "metrics": {p: deploy.sha256(b.data) for p, b in tree.items()},
        "exporter_app": {p: deploy.sha256(b.data) for p, b in exporter.items()},
    }


def _scope_decision(context: steps.Context, system: System, installed: dict | None,
                    full_changes: list[Step]) -> tuple[set[str], list[str], dict[str, dict[str, str]]] | None:
    """Detect whether an upgrade can keep openHAB running and stop only changed
    components. Returns (changed_components, active_components, wanted_hashes)
    or None when a full transaction is required (fail-closed)."""
    import oh_deploy as deploy
    import oh_metrics as metrics
    import oh_ports
    if installed is None or not installed.get("installed", True) or context.restart_runtime:
        return None
    wanted_release = release(context)
    if (installed["release"].get("hostname") != context.hostname
            or installed["release"].get("address") != context.address):
        return None
    if system.unit(oh_units.RUNTIME).active != "active" or system.unit(oh_units.TARGET).active != "active":
        return None
    if (not steps.service_receipt(context, system) or steps.StateDirectories(context).wrong(system)
            or steps.Account(context).missing(system) or not NativeIngress(context).current(system)
            or steps.ShareCredentials(context).stale(system)
            or not steps.PairingLogging(context).check(system).done
            or not steps.NativeListeners(context).check(system).done
            or system.stat(oh_ports.CONSOLE_PASSWORD) is None):
        return None
    try:
        if not steps.Token(context).saved(system):
            return None
    except ValueError:
        return None
    # Item set must match exactly: adding/removing helpers, shares, or relay runs a full transaction.
    try:
        desired_items = manifest.desired(full_changes, system, context.installation.root)
    except manifest.ManifestError:
        return None
    if {(item["path"], item["class"]) for item in installed["items"]} != {(str(item.path), item.cls) for item in desired_items}:
        return None
    # Read deployed.json to diff per-tree file hashes accurately.
    raw_deployed = system.read_bytes(context.layout.record)
    if not raw_deployed:
        return None
    try:
        deployed = json.loads(raw_deployed)
    except ValueError:
        return None
    if not isinstance(deployed, dict) or not isinstance(deployed.get("conf"), dict):
        return None
    try:
        wanted = _wanted_hashes(context)
    except OSError:
        return None
    # Check openHAB pins, add-ons, units, mounts, and non-web-UI conf files.
    installed_pins = installed.get("pins", {})
    wanted_pins = wanted_release["pins"]
    if installed_pins.get("openhab") != wanted_pins.get("openhab"):
        return None
    image_keys = set(manifest.pins(context))
    if {k: v for k, v in installed_pins.items() if k not in image_keys} != {
            k: v for k, v in wanted_pins.items() if k not in image_keys}:
        return None
    stale_units = set(steps.Units(context).stale(system))
    openhab_units = {*steps.RUNTIME_FILES, deploy.TARGET, deploy.SLICE, deploy.SHARE_GATE}
    if (stale_units & openhab_units) or any(name.endswith(".mount") for name in stale_units):
        return None
    oh_wanted = {p: h for p, h in wanted["conf"].items() if not p.startswith(deploy.BOOT_EXCLUDED_PREFIXES)}
    oh_deployed = {p: h for p, h in deployed["conf"].items() if not p.startswith(deploy.BOOT_EXCLUDED_PREFIXES)}
    if oh_wanted != oh_deployed:
        return None

    # openHAB itself is unchanged; classify each remaining component.
    active = ["openhab", "gateway", "metrics"]
    if context.needs_climate:
        active.append("climate")
    if context.needs_appliances:
        active.append("appliances")
    if context.needs_power:
        active.append("power")
    if context.needs_atv:
        active.append("atv")
    if music.enabled(context.host):
        active.append("music")
    changed: set[str] = set()

    # Gateway: changed if application release, site commit, web UI, python image,
    # or any installed gateway unit is inactive.
    gateway_step = next((step for step in full_changes if isinstance(step, access.Gateway)), None)
    gw_units = list(oh_units.ACCESS_UNITS[:2]) + (
        [oh_units.ACCESS_UNITS[2]] if gateway_step is not None and gateway_step.relays(system) else [])
    web_wanted = {p: h for p, h in wanted["conf"].items() if p.startswith(deploy.BOOT_EXCLUDED_PREFIXES)}
    web_deployed = {p: h for p, h in deployed["conf"].items() if p.startswith(deploy.BOOT_EXCLUDED_PREFIXES)}
    if (installed["application"].get("current") != wanted_release["application"]
            or installed["release"].get("site") != context.head
            or installed_pins.get("atv_helper") != wanted_pins.get("atv_helper")
            or web_wanted != web_deployed
            or any(system.unit(unit).active != "active" for unit in gw_units)):
        changed.add("gateway")

    # Climate helper
    if context.needs_climate:
        if (installed_pins.get("atv_helper") != wanted_pins.get("atv_helper")
                or bool(stale_units & set(deploy.CLIMATE_UNITS))
                or system.unit(oh_units.CLIMATE).active != "active"
                or bool(steps.ClimateDirectories(context).wrong(system))
                or wanted["climate_app"] != deployed.get("climate_app", {})):
            changed.add("climate")

    # Appliances helper
    if context.needs_appliances:
        if (installed_pins.get("atv_helper") != wanted_pins.get("atv_helper")
                or bool(stale_units & set(deploy.APPLIANCES_UNITS))
                or system.unit(oh_units.APPLIANCES).active != "active"
                or bool(steps.AppliancesDirectories(context).wrong(system))
                or wanted["appliances_app"] != deployed.get("appliances_app", {})):
            changed.add("appliances")

    # Power helper
    if context.needs_power:
        if (installed_pins.get("atv_helper") != wanted_pins.get("atv_helper")
                or bool(stale_units & set(deploy.POWER_UNITS))
                or system.unit(oh_units.POWER).active != "active"
                or bool(steps.PowerDirectories(context).wrong(system))
                or wanted["power_app"] != deployed.get("power_app", {})):
            changed.add("power")

    # Apple TV helper
    if context.needs_atv:
        if (installed_pins.get("atv_helper") != wanted_pins.get("atv_helper")
                or bool(stale_units & set(deploy.ATV_UNITS))
                or system.unit(oh_units.ATV).active != "active"
                or not steps.AtvEnvironment(context).check(system).done
                or wanted["atv_app"] != deployed.get("atv_app", {})):
            changed.add("atv")

    # Metrics
    metrics_units = {
        *deploy.METRICS_QUADLETS.values(),
        *(deploy.CONTAINER_DROPINS[u] for u in deploy.METRICS_QUADLETS if u in deploy.CONTAINER_DROPINS),
    }
    metrics_token = steps.MetricsToken(context)
    grafana_pw = steps.GrafanaPassword(context)
    metrics_secret_changed = (
        (not steps._unseen(system, context, metrics_token.target) and not metrics_token.check(system).done)
        or (not steps._unseen(system, context, grafana_pw.target) and not grafana_pw.check(system).done)
    )
    if (any(installed_pins.get(svc.image) != wanted_pins.get(svc.image) for svc in metrics.services(context.host))
            or bool(stale_units & metrics_units)
            or not steps.NodeConfinement(context).check(system).done
            or bool(steps.MetricsDirectories(context).wrong(system))
            or any(system.unit(svc.unit).active != "active" for svc in metrics.services(context.host))
            or wanted["metrics"] != deployed.get("metrics", {})
            or wanted["exporter_app"] != deployed.get("exporter_app", {})
            or metrics_secret_changed):
        changed.add("metrics")

    # Music Assistant
    if music.enabled(context.host):
        if (installed_pins.get("music_assistant") != wanted_pins.get("music_assistant")
                or bool(stale_units & set(deploy.MUSIC_UNITS))
                or bool(steps.MusicDirectories(context).wrong(system))
                or system.unit(oh_units.MUSIC).active != "active"):
            changed.add("music")

    return changed, active, wanted


def scope_work(context: steps.Context, system: System, work: Work, installed: dict | None) -> Work:
    """Narrow an upgrade's Work to only the changed components when openHAB is
    untouched, keeping desired items complete and leaving running state trees
    untouched."""
    import oh_metrics as metrics
    if work.kind != "upgrade" or work.verb != "upgrade" or work.items is not None or work.stop_units is not None:
        return work
    decision = _scope_decision(context, system, installed, work.switching)
    if decision is None:
        return work
    changed, active, wanted = decision
    full_changes = list(work.switching)
    root = context.installation.root
    layout = context.layout
    installed_paths = {item["path"] for item in (installed or {}).get("items", [])}
    gateway_step = next((step for step in full_changes if isinstance(step, access.Gateway)), None)

    stop_units: list[str] = []
    if "gateway" in changed:
        stop_units.extend(oh_units.ACCESS_UNITS[:2])
        if gateway_step is not None and gateway_step.relays(system):
            stop_units.append(oh_units.ACCESS_UNITS[2])
    if "climate" in changed:
        stop_units.append(oh_units.CLIMATE)
    if "appliances" in changed:
        stop_units.append(oh_units.APPLIANCES)
    if "power" in changed:
        stop_units.append(oh_units.POWER)
    if "atv" in changed:
        stop_units.append(oh_units.ATV)
    if "metrics" in changed:
        stop_units.extend(svc.unit for svc in metrics.services(context.host))
    if "music" in changed:
        stop_units.append(oh_units.MUSIC)

    # Mark untouched live state trees so collect() neither pauses nor copies them.
    raw_deployed = system.read_bytes(layout.record) or b"{}"
    try:
        deployed = json.loads(raw_deployed)
    except ValueError:
        deployed = {}
    untouched_candidates: list[Path] = [layout.userdata, layout.addons]
    if wanted["conf"] == deployed.get("conf"):
        untouched_candidates.append(layout.conf)
    if "climate" not in changed:
        untouched_candidates.extend((layout.climate_secrets, layout.climate_app))
    if "appliances" not in changed:
        untouched_candidates.extend((layout.appliances_secrets, layout.appliances_app))
    if "power" not in changed:
        untouched_candidates.extend((layout.power_secrets, layout.power_app))
    if "atv" not in changed:
        untouched_candidates.extend((layout.atv_venv, layout.atv_secrets, layout.atv_app))
    if "metrics" not in changed:
        untouched_candidates.extend((layout.grafana_data, layout.monitoring_secrets, layout.metrics, layout.exporter_app))
    if "music" not in changed:
        untouched_candidates.append(layout.music)
    if "gateway" not in changed:
        access_root = context.installation.access
        untouched_candidates.extend((access_root / "releases", access_root / "state",
                                     access_root / "inputs", access_root / "tls-cert.pem"))
    untouched = [str(path) for path in dict.fromkeys(untouched_candidates)
                 if str(path) in installed_paths and system.lexists(path)]

    # Build the minimal switching step list while preserving full desired items.
    skip_types: set[type] = {
        steps.StateDirectories, steps.NativePreparation, steps.AddonRepository,
        NativeIngress, steps.ShareCredentials, steps.Answers, steps.Token,
        steps.NativeSettle, steps.NativeReady,
    }
    if "gateway" not in changed:
        skip_types.add(access.Gateway)
    if "atv" not in changed:
        skip_types.add(steps.AtvEnvironment)
    if "climate" not in changed:
        skip_types.add(steps.ClimateDirectories)
    if "appliances" not in changed:
        skip_types.add(steps.AppliancesDirectories)
    if "power" not in changed:
        skip_types.add(steps.PowerDirectories)
    if "metrics" not in changed:
        skip_types.update((steps.MetricsDirectories, steps.NodeConfinement,
                           steps.MetricsToken, steps.GrafanaPassword, steps.MetricsServices))
    if "music" not in changed:
        skip_types.update((steps.MusicDirectories, steps.MusicServices))
    scoped_switching = [step for step in full_changes if type(step) not in skip_types]
    scoped_verification = [step for step in work.verification
                           if not isinstance(step, steps.BindingRepairs)]
    scoped_prep = [step for step in work.preparation
                   if "gateway" in changed or not isinstance(step, access.GatewayInputs)]
    restarted = [name for name in active if name in changed]
    unchanged_parts = [name for name in active if name not in changed]
    return dataclasses.replace(
        work,
        preparation=scoped_prep,
        switching=scoped_switching,
        verification=scoped_verification,
        items=lambda sys: manifest.desired(full_changes, sys, root),
        gateway=work.gateway if "gateway" in changed else None,
        stop_units=stop_units,
        untouched=untouched,
        scope={"restarted": restarted, "unchanged": unchanged_parts},
    )


def unchanged(context: steps.Context, system: System, installed: dict | None) -> bool:
    """Whether the installed version is this one, as recorded and as found:
    then the owner command only verifies it."""
    if installed is None or not installed.get("installed", True):
        return False
    wanted = release(context)
    if (installed["release"] != wanted["release"] or installed["pins"] != wanted["pins"]
            or installed["application"]["current"] != wanted["application"]):
        return False
    items = manifest.desired(switching(context, None), system, context.installation.root)
    if {(item["path"], item["class"]) for item in installed["items"]} != {(str(item.path), item.cls) for item in items}:
        return False
    if (steps.Units(context).stale(system) or steps.ShareCredentials(context).stale(system)
            or not NativeIngress(context).current(system)
            or not steps.NodeConfinement(context).check(system).done or not steps.Deploy(context).check(system).done):
        return False
    target = system.unit(oh_units.TARGET)
    if target.active != "active" or target.enabled != "enabled":
        return False
    return not any(any(step.plan(system)) for step in (steps.Services(context), steps.MetricsServices(context),
                                                       *([steps.MusicServices(context)]
                                                         if music.enabled(context.host) else [])))


def previous_application(installed: dict | None) -> str | None:
    return installed["application"]["current"] if installed is not None else None


def outline(work: Work) -> str:
    """What a dry run says the transaction itself would do."""
    titles = ", ".join(step.title for step in work.switching)
    pull = "pull the pinned images, " if work.pull else ""
    confirm = f"ask you to type {work.confirm.path}, " if work.confirm else ""
    switch = (f"install and start the new version ({titles}); verify its health" if work.switching and not
              work.reinstate else "put the kept version back, move the site back to it and start it; verify its health "
              "with its own application" if work.reinstate
              else "nothing new is installed")
    if work.stop_units is not None:
        stopped = (f"stop {', '.join(work.stop_units)}" if work.stop_units else "keep all services running")
        kept_up = (f" (keeping {', '.join(work.scope['unchanged'])} running)"
                   if work.scope and work.scope.get("unchanged") else "")
        return (f"Then, as one scoped install transaction: {pull}check the room to set changed paths aside, "
                f"{confirm}begin, guard the boot, {stopped}{kept_up} and set changed paths aside; {switch}; "
                "and commit. Any failure from begin on rolls back in the same run and restores the previous version.")
    return (f"Then, as one install transaction: {pull}check the room to set the installed version aside, "
            f"{confirm}begin, guard the boot, stop Thermite and set it aside; {switch}; and commit. Any failure "
            "from begin on rolls back in the same run and starts the installed version again.")


def _maybe_scope(context: steps.Context | None, system: System, work: Work) -> Work:
    if context is None or work.kind != "upgrade" or work.verb != "upgrade" or work.items is not None:
        return work
    try:
        installed = manifest.installed(system, context.installation.root)
    except (manifest.ManifestError, OSError, TypeError, ValueError):
        return work
    return scope_work(context, system, work, installed)


def preview(context: steps.Context, system: System, work: Work, *, first: int) -> int:
    """What a dry run shows: the preparation's checks, then the transaction."""
    work = _maybe_scope(context, system, work)
    code = runner.run(work.preparation, system, context.area, dry_run=True, first=first)
    system.say(outline(work))
    return code


def plan(system: System, work: Work, *, first: int, context: steps.Context | None = None) -> tuple[int, list[dict], dict]:
    """preview() as data, for --json: its status, the preparation's steps
    (runner.plan) and the transaction."""
    work = _maybe_scope(context, system, work)
    code, found = runner.plan(work.preparation, system, first=first)
    return code, found, {
        "kind": work.kind, "pull": work.pull, "reinstate": work.reinstate,
        "confirm": str(work.confirm.path) if work.confirm else None,
        "switching": [step.title for step in work.switching],
        "verification": [step.title for step in work.verification],
        **({"scope": work.scope} if work.scope is not None else {}),
        "summary": outline(work)}


def reported(report: dict | None, body: Callable[[], int]) -> int:
    """What `body()` returns. Given `report`, a --json dry run's, what it
    says is kept in the report instead of printed, and the report is
    printed as one JSON object once it returns."""
    if report is None:
        return body()
    said = io.StringIO()
    try:
        with contextlib.redirect_stdout(said):
            code = body()
    except BaseException:
        sys.stderr.write(said.getvalue())
        raise
    oh_cli.emit({"steps": [], "transaction": None, **report, "status": code, "said": said.getvalue().splitlines()})
    return code


# Running one -------------------------------------------------------------------

def run(context: steps.Context, system: System, build: Callable[[str], Work], *, installed: dict | None,
        before: str | None, first: int, after: str | None = None, pinned: bool = True) -> int:
    """Prepare, begin, switch, verify and commit; roll back on failure.

    `build` makes the transaction's Work for its id. `before`/`after` are
    the site commits of the version that runs and of the one installed;
    `pinned` says `after` is a pin commit made for this transaction, undone
    when it does not commit."""
    held = scope.held(context.var)
    started = time.monotonic()
    id = manifest.transaction_id()
    work = scope_work(context, system, build(id), installed)
    after = after or context.head
    if before is None and not pinned:
        before = after
    present = bool(installed and installed.get("installed", True))
    transaction = Transaction.create(
        context, id, kind=work.kind, verb=work.verb, before=before, after=after,
        previous=previous_application(installed), gid=context.host["gid"], installed=present,
        history=work.release is not None and work.kind != "revert", pinned=pinned, then=work.then)
    if work.scope is not None:
        transaction.save(scope=work.scope)
    prefetch = Prefetch(context)
    root = context.installation.root

    def inputs(system: System) -> None:
        tools = manifest.tools(system)
        items = work.items(system) if work.items is not None else manifest.desired(work.switching, system, root)
        payload = {
            "kind": work.kind, "tools": tools, "items": [item.to_json() for item in items],
            # The preparation pulls the one image it needs itself (steps.GatewayWheels).
            "pulled": [*(ref for step in work.preparation for ref in getattr(step, "pulled", ())), *prefetch.pulled],
            "extra": _allocated(context.program) if work.release is not None else 0,
        }
        if work.stop_units is not None:
            payload["stop_units"] = work.stop_units
        if work.untouched:
            payload["untouched"] = work.untouched
        _json(transaction.file("desired.json"), payload)
        _json(transaction.file("operator.json"), {
            "uid": os.getuid(), "site": str(context.area), "record": str(transaction.file("record.json")),
            "head_before": transaction.record["head_before"], "head_after": transaction.record["head_after"]})
        if work.release is not None:
            _json(transaction.file("release.json"), work.release)

    opening = [*work.preparation, *([prefetch] if work.pull else []), Room(transaction, inputs),
               *([work.confirm] if work.confirm else []), Begin(transaction, operator_files(context))]
    rerun = f"Nothing of Thermite was stopped or changed. Fix that, then run {transaction.rerun} again."
    try:
        code = runner.run(opening, system, context.area, first=first, rerun=rerun, root_confirmed=True)
    except KeyboardInterrupt as stop:
        return _interrupted(system, transaction, stop)
    except (OSError, ValueError) as exc:
        system.say(f"Stopped: {exc}. {rerun}")
        code = REFUSED
    if code:
        return refused(system, transaction)
    # From here on every wait ends in a root command, the commit or the
    # rollback last, and the owner may not be watching any more.
    held.keep_fresh()
    reinstate = [Engine(transaction, "reinstate", "Put the kept version back",
                        "its files, state and live rules, from the last transaction's asides")] if work.reinstate else []
    rest = [Engine(transaction, "guard", "Guard the boot", f"{oh_units.TARGET} stays disabled until the commit"),
            steps.Halt(context, units=work.stop_units),
            Engine(transaction, "collect", "Set the installed version aside", "copies and moves, as the plan says"),
            *reinstate, *work.switching, *work.verification]
    failed = f"The {transaction.verb} rolls back transaction {transaction.id} now."
    try:
        code = runner.run(rest, system, context.area, first=first + len(opening), rerun=failed,
                          root_confirmed=True)
        if code == 0:
            # The commit is this function's own, never one of the steps: it
            # is issued only once every step, the health check last, has
            # passed, whatever the lists above hold.
            code = runner.run([Engine(transaction, "commit", "Commit", "record what is installed now")], system,
                              context.area, first=runner.upcoming(), rerun=failed, root_confirmed=True)
    except KeyboardInterrupt as stop:
        return _interrupted(system, transaction, stop)
    except Exception as exc:  # Every failure rolls back; none leaves a half-installed version.
        system.say(f"   {type(exc).__name__}: {exc}")
        code = REFUSED
    code = (committed(system, transaction, elapsed=time.monotonic() - started)
            if code == 0 else roll_back(system, transaction, "a step failed"))
    if code == COMMITTED and work.gateway is not None and getattr(work.gateway, "deferred", False):
        return relay(context, system, transaction, first=runner.upcoming())
    return code


def retain(system: System, transaction: Transaction) -> None:
    """Retention after a commit (Q13 aside): the gateway releases the
    installed manifest names as current and previous stay; the engine
    prunes older recorded ones, and this removes those no manifest records
    (an install after a missing manifest finds the earlier ones so). Old
    runtime/backups tars stay untouched."""
    import oh_deploy
    try:
        installed = manifest.installed(system, transaction.root)
    except manifest.ManifestError:
        return
    releases = oh_deploy.Installation(transaction.root).access / "releases"
    item = next((item for item in (installed or {}).get("items", []) if item["path"] == str(releases)), None)
    if item is None or not system.safe_directory(releases) or system.readlink(releases) is not None:
        return
    names = system.directory_entries(releases)
    if not names:
        return
    keep = {item.get("current"), item.get("previous")}
    older = [releases / name for name in names
             if name not in keep and engine.ID.fullmatch(name) and system.readlink(releases / name) is None]
    if not older:
        return
    code = runner.staged(system, "Remove older gateway releases",
                         Command(("rm", "-rf", "--one-file-system", "--", *map(str, older)), root=True),
                         transaction.site)
    if code == 0:
        system.say(f"   Removed {len(older)} older gateway release(s) from {releases}.")
    else:
        system.say(f"   Could not remove the older gateway releases in {releases}; they stay until the next commit.")


def relay(context: steps.Context, system: System, transaction: Transaction, *, first: int) -> int:
    """Commissioning found Sonos event callbacks the committed version did
    not declare a relay for: one more install transaction of the same
    version activates it. The commit stands whatever that one does."""
    system.say("Sonos event callbacks were found: one more install transaction activates their relay.")
    code = run(context, system, lambda id: install_work(context, id, verb=transaction.verb),
               installed=manifest.installed(system, context.installation.root),
               before=None, after=context.head, first=first, pinned=False)
    if code in (ROLLED_BACK, UNHEALTHY, REFUSED):
        system.say(f"The relay was not activated, but transaction {transaction.id} stays committed: run "
                   f"{command(context.area, 'install')} to activate it.")
        return COMMITTED
    return code


def refused(system: System, transaction: Transaction) -> int:
    """Nothing began: the site goes back to pinning the version that runs."""
    transaction.unpin(system)
    transaction.close("refused")
    system.say(f"{transaction.name} refused: nothing of Thermite was stopped or changed.")
    return REFUSED


def _interrupted(system: System, transaction: Transaction, stop: BaseException | None = None) -> int:
    """Ctrl-C (or a question nobody answered) leaves an open transaction to
    the owner's next command. SIGHUP or SIGTERM (`stop`, scope.Terminated)
    rolls it back now: the terminal may be gone, and nobody may come to run
    that command while Thermite is stopped. The scope raises that once, so
    this happens once."""
    if open_transaction(transaction.var) == transaction.id:
        if isinstance(stop, scope.Terminated):
            return roll_back(system, transaction, f"the run was sent {stop}")
        system.say(f"\nInterrupted. Transaction {transaction.id} is open: Thermite may be stopped, with "
                   f"{oh_units.TARGET} kept from booting. Run {transaction.rerun} to roll it back.")
    else:
        system.say(f"\nInterrupted before the transaction began: nothing of Thermite was stopped or changed. "
                   f"Run {transaction.rerun} again.")
        transaction.unpin(system)
        transaction.close("refused")
    return INTERRUPTED


def committed(system: System, transaction: Transaction, *, elapsed: float | None = None) -> int:
    """The operator's side of a commit, whichever run reached it (straight
    through, a rollback that found it committed, or a later run resolving
    it): say so, prune the older gateway releases, select the owner command
    the record names, then close it. Rerunning it after a crash is
    harmless. A purge removes the site's transaction records instead."""
    kind = transaction.record.get("kind")
    say_committed(system, transaction, elapsed=elapsed)
    if kind not in engine.UNINSTALLING:
        retain(system, transaction)
    command = transaction.record.get("then", {}).get("select")
    if command:
        select(system, Path(command))
    if kind == "purge":
        # Its records go too; the gateway's authority stays with the site,
        # as its configuration does.
        shutil.rmtree(transactions(transaction.var), ignore_errors=True)
        return COMMITTED
    transaction.close("committed")
    # Earlier transactions' operator records are finished; the engine
    # removed their root side at this commit.
    for found in transactions(transaction.var).iterdir():
        if found.name != transaction.id and engine.ID.fullmatch(found.name) and found.is_dir():
            try:
                phase = json.loads((found / "record.json").read_text()).get("phase")
            except (OSError, ValueError, AttributeError):
                continue
            if phase in ("committed", "rolled-back", "refused"):
                shutil.rmtree(found, ignore_errors=True)
    return COMMITTED


def select(system: System, command: Path) -> None:
    """Point ~/.local/bin/thermite at `command` (a revert's previous
    application)."""
    import oh_application_update
    try:
        launcher = oh_application_update.select(Path.home(), command)
    except (OSError, ValueError) as exc:
        system.say(f"   {Path.home() / '.local/bin/thermite'} still selects the application before ({exc}); "
                   f"use {command} directly.")
        return
    system.say(f"   {launcher} selects {command.parent.parent.name} again.")


def _format_elapsed(seconds: float) -> str:
    whole = max(0, int(round(seconds)))
    minutes, secs = divmod(whole, 60)
    return f"{minutes}m {secs:02d}s" if minutes else f"{secs}s"


def say_committed(system: System, transaction: Transaction, *, elapsed: float | None = None) -> None:
    kind, aside = transaction.record.get("kind"), f"{transaction.root}/.transaction/{transaction.id}"
    if kind == "purge":
        system.say(f"Purge committed: Thermite's files, its state under {transaction.root}, its images, the "
                   "installed manifest and every transaction are removed from this host.")
    elif kind == "uninstall":
        system.say(f"Uninstall committed: transaction {transaction.id}. Thermite's units, filter and confinement "
                   f"are removed; its state stays under {transaction.root}, and the removed version stays set "
                   f"aside under {aside} until the next transaction commits.")
    elif transaction.record.get("installed", True):
        system.say(f"{transaction.name} committed: transaction {transaction.id}. The version that ran before "
                   f"stays set aside under {aside} until the next transaction commits.")
    else:
        system.say(f"{transaction.name} committed: transaction {transaction.id}.")
    summary: list[str] = []
    if elapsed is not None:
        summary.append(_format_elapsed(elapsed))
    before, after = transaction.record.get("head_before"), transaction.record.get("head_after")
    if isinstance(after, str) and kind not in engine.UNINSTALLING:
        if isinstance(before, str) and before != after:
            summary.append(f"commit {before[:12]} -> {after[:12]}")
        else:
            summary.append(f"commit {after[:12]}")
    scoped = transaction.record.get("scope")
    if isinstance(scoped, dict):
        restarted = scoped.get("restarted") or []
        unchanged_parts = scoped.get("unchanged") or []
        summary.append("restarted: " + (", ".join(restarted) if restarted else "none"))
        if unchanged_parts:
            summary.append("unchanged: " + ", ".join(unchanged_parts))
    if summary:
        system.say("   Summary: " + "  ".join(summary))


def roll_back(system: System, transaction: Transaction, reason: str) -> int:
    """Put the version that ran before back, in this run, and say how it is."""
    scope.held(transaction.var)
    system.say(f"Rolling back transaction {transaction.id} ({reason}): "
               + ("the installed version is put back and started again." if transaction.record.get("installed", True)
                  else "what it installed is set aside."))
    site = transaction.site
    try:
        code = runner.staged(system, "Authorize the rollback", Command(("-v",), root=True, terminal=True), site)
        if code is None:
            return _interrupted(system, transaction)
        if code:
            return _unauthorized(system, transaction)
        code = runner.staged(system, f"Roll back transaction {transaction.id}", transaction.command("rollback"),
                             site, done=(0, engine.ROLLED_BACK))
    except KeyboardInterrupt as stop:
        return _interrupted(system, transaction, stop)
    if code is None:
        return _interrupted(system, transaction)
    if code not in (0, engine.ROLLED_BACK):
        return _stuck(system, transaction, stopped=code == engine.STUCK)
    if code == 0:
        found = transaction.journal(system)
        if found is not None and found["phase"] in ("committed", "kept"):
            system.say("   The transaction had already committed: the new version stays installed.")
            return committed(system, transaction)
    return rolled_back(system, transaction)


def _unauthorized(system: System, transaction: Transaction) -> int:
    """sudo -v failed (an unanswered password prompt times out): the
    rollback never began, and the next run resolves the transaction."""
    system.say(f"   sudo did not authenticate, so nothing was rolled back. Transaction {transaction.id} stays "
               f"open: Thermite is as the failed step left it, perhaps running the new version, and "
               f"{oh_units.TARGET} is kept from booting. Run {transaction.rerun} to roll it back.")
    return INTERRUPTED


def _stuck(system: System, transaction: Transaction, stopped: bool = True) -> int:
    """The engine's rollback did not finish: stuck (Thermite stopped), or
    the engine did not run to the end."""
    state = "Thermite stays stopped" if stopped else "Thermite may be stopped"
    system.say(f"The rollback of transaction {transaction.id} did not finish: {state} and "
               f"{oh_units.TARGET} is kept from booting. Run {transaction.rerun} to try again. "
               f"To roll back by hand instead, print the commands with: sudo {PYTHON} -I -S {transaction.pinned} "
               f"rollback --root {transaction.root} --id {transaction.id} --print, run them, then run "
               f"{transaction.rerun} so the engine checks and finishes it (docs/installation.md#a-stuck-rollback)")
    return STUCK


def rolled_back(system: System, transaction: Transaction) -> int:
    """The operator's side of a finished rollback: its own files, the site
    pin, the history; then the reinstated version's own health (9-Q10)."""
    transaction.put_back()
    transaction.unpin(system)
    record = transaction.record
    if record.get("head_after") and record.get("history", True):
        event = {"transaction": transaction.id, "commit": record["head_after"], "restored": record.get("head_before")}
        # This application's own, whichever release began the transaction.
        argv = (sys.executable, str(Path(__file__).with_name("writes.py")), "rolled-back", record["state"],
                json.dumps(event, sort_keys=True))
        if runner.staged(system, "Record the rollback in thermite history", _operator(record, system, argv),
                         transaction.site) != 0:
            system.say("   The rollback was not added to thermite history.")
    transaction.close("rolled-back")
    if not record.get("installed", True):
        system.say(f"Rolled back: transaction {transaction.id} is undone. Nothing of Thermite was installed "
                   "before it, and nothing is now.")
        return ROLLED_BACK
    healthy = health(system, transaction)
    if healthy:
        system.say(f"Rolled back: transaction {transaction.id} is undone and the version that ran before runs "
                   "again, healthy.")
    else:
        system.say(f"Rolled back: transaction {transaction.id} is undone and the version that ran before is back, "
                   "but its health check does not pass (above); the engine says so above when it did not even "
                   f"start. It is left as it is: fix what health reports (systemctl start {oh_units.TARGET} if it "
                   # The owner command is the version before now, which may predate status --installation.
                   "did not start), then run thermite health --production --installation to check again.")
    return ROLLED_BACK if healthy else UNHEALTHY


def health(system: System, transaction: Transaction) -> bool:
    """The reinstated version's own health, through the owner command it
    kept: the owner command is swapped only after a commit."""
    launcher = Path.home() / ".local/bin/thermite"
    if not os.access(launcher, os.X_OK):
        system.say(f"   Cannot check the reinstated version's health: {launcher} is not its owner command.")
        return False
    before = transaction.record.get("head_before")
    argv = (str(launcher), "--config", str(transaction.site), "health", "--production", "--installation",
            "--settle", str(SETTLE), *(("--revision", before) if before else ()))
    return runner.staged(system, "Health of the version that runs", Command(argv, show_output=True),
                         transaction.site) == 0


def resolve(site: Path, system: System, verb: str = "upgrade") -> int | None:
    """Finish an earlier transaction that has not finished, then stop
    (9-F8b): a committed one is finished, one that never began is closed
    and its pin commit undone, any other rolled back; a rollback finished
    by hand from rollback --print is checked by the engine and completed.
    None when there is none."""
    var = Path(site) / "var"
    held = scope.held(var)
    id = open_transaction(var)
    if id is None:
        return None
    system.say(f"Transaction {id} of an earlier run did not finish; resolving it first.")
    try:
        transaction = Transaction.load(var, id)
        with runner.stage(system, f"Read how transaction {id} stands") as display:
            found = transaction.journal(system)
            display.passed("")
    except (OSError, ValueError) as exc:
        system.say(f"Cannot resolve it: {exc}. As root, {PYTHON} -I -S <engine.py> status --root <root> "
                   "lists the transactions (docs/installation.md#a-stuck-rollback).")
        return STUCK
    held.keep_fresh()
    if found is None:
        system.say("   It never began: nothing of Thermite was changed.")
        code = refused(system, transaction)
    elif found["phase"] in ("committed", "kept"):
        if runner.staged(system, f"Finish transaction {id}", transaction.command("rollback"), transaction.site) != 0:
            return _stuck(system, transaction, stopped=False)
        code = committed(system, transaction)
    elif found["phase"] == "rolled-back":
        code = rolled_back(system, transaction)
    else:
        code = roll_back(system, transaction, f"its {transaction.verb} did not finish")
    if code in (COMMITTED, REFUSED, ROLLED_BACK, UNHEALTHY):
        system.say(f"Stopped there, without {DOING.get(verb, verb)}; run {command(site, verb)} again to go on.")
    return code


def pinned(system: System, site: Path, before: str | None, dry_run: bool,
           body: Callable[[str | None], int]) -> int:
    """A host phase the application workflow approved after committing a
    pin (HEAD, from `before`). When it ends before its install transaction
    began, that pin commit is undone: the site pins the version that runs.
    A transaction undoes it itself when it rolls back. An earlier open
    transaction is resolved first and this run stops, so the pin commit is
    undone first, unless it is that transaction's own: a rerun that made no
    new pin commit leaves it to the resolution, which keeps it if that
    transaction commits. `body` runs the phase from `before`."""
    import oh_source_upgrade
    if not dry_run:
        scope.held(Path(site) / "var")
    head = oh_source_upgrade.git(site, "rev-parse", "HEAD") if before else None
    found = open_transaction(Path(site) / "var") if head and not dry_run else None
    if found is not None:
        try:
            own = Transaction.load(Path(site) / "var", found).record.get("head_after")
        except (OSError, ValueError):
            own = None
        if head != own:
            _unpin(system, site, head, before)
        head = None
    code = 2
    try:
        code = body(before)
    except KeyboardInterrupt:
        code = INTERRUPTED
        raise
    finally:
        if head and code in (1, 2, INTERRUPTED) and open_transaction(Path(site) / "var") is None:
            _unpin(system, site, head, before)
    return code


def _unpin(system: System, site: Path, head: str, before: str) -> None:
    reset_site(system, site, expected=head, previous=before,
               back=f"git -C {shlex.quote(str(site))} revert --no-edit {head[:12]}")


def reset_site(system: System, site: Path, *, expected: str, previous: str, back: str, indent: str = "") -> bool:
    """Move the site from the pin commit `expected` back to `previous` and
    say so; when that cannot be done safely, say how to finish (`back`:
    the git command that pins the version that runs instead). Whether the
    site pins `previous` now."""
    import subprocess
    import oh_source_upgrade
    try:
        moved = oh_source_upgrade.reset_pin(site, expected=expected, previous=previous)
    except oh_source_upgrade.PinUnfinished as exc:
        system.say(f"{indent}The site's branch is back at {previous[:12]}, but {exc}; once nothing else uses its "
                   f"Git repository, finish with: {exc.command}")
        return False
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        system.say(f"{indent}The site does not pin the version that runs ({exc}). To pin it: {back}")
        return False
    if moved:
        system.say(f"{indent}Site: back at {previous[:12]}, which pins the version that runs.")
    return True
