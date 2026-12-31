"""State, SSH plumbing and database operations shared by the two instance deployers."""

import subprocess
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path

from rich.console import Console

from rocketdoo.cli_output import print_checks

from . import backups, preflight
from .db_import import endpoint, parse_filestore
from .db_seed import RESTORE_WARNING
from .secrets_store import ADMIN_LOGIN_PASSWD, load, random_password, save
from .seeding import _RESTORE_TIMEOUT, record_run, run_import, seed, seed_dir
from .ssh_utils import build_rsync_cmd, build_ssh_cmd, resolve_auth

console = Console()

# Written once the admin user's password has been replaced, so a step
# that failed is retried instead of skipped for good.
_ADMIN_PASSWORD_MARK = "rkd.admin_password_set"


class InstanceDeployer(ABC):
    target_type: str
    default_remote_path: str
    _ssh_timeout: int
    _banner: str
    _preflight_text: str
    _before_restore: str = ""

    def __init__(self, env: str, env_config: dict, project_path: Path):
        self.env = env
        self.cfg = env_config
        self.project_path = Path(project_path)

        vps = env_config["vps"]
        self.host = vps["host"]
        self.port = vps.get("port", 22)
        self.user = vps["user"]
        self.auth = resolve_auth(vps, env, project_path)
        self.remote_path = env_config.get("remote_path", self.default_remote_path.format(env=env))

        self.db_user = env_config.get("db_user") or f"odoo_{env}"
        self.db_name = env_config.get("db_name") or self.db_user
        self.seed_database = env_config.get("seed_database", "")
        self.checks: list[dict] = []
        self.step = ""
        self._warnings: list[dict] = []

    # ─── public API ──────────────────────────────────────────────────────────

    def deploy(self, dry_run: bool = False) -> bool:
        """Run full deployment. Returns True on success."""
        if dry_run:
            return self._deploy(dry_run)
        return record_run(self, "instance", self.target_type, lambda: self._deploy(dry_run))

    def import_database(
        self,
        *,
        source_env: str = "",
        source_cfg: dict | None = None,
        file: Path | None = None,
        dry_run: bool = False,
        backup: bool = False,
    ) -> bool:
        """Replace this environment's database with another environment's or a file's."""
        if dry_run:
            return self._import(source_env, source_cfg, file, dry_run, backup)
        return record_run(
            self,
            "import-db",
            self.target_type,
            lambda: self._import(source_env, source_cfg, file, dry_run, backup),
            source=source_env or (file.name if file else ""),
        )

    def create_backup(self, keep: int = 3) -> bool:
        """Back up the database and filestore on the VPS, keeping the newest `keep`."""
        backup_id = backups.new_id()
        return record_run(self, "backup", self.target_type, lambda: self._create_backup(backup_id, keep), source=backup_id)

    def list_backups(self) -> list[dict] | None:
        """The backups on the VPS, newest first; `None` if they could not be read (see `self.checks`)."""
        state = self._backup_facts(measure_filestore=False)
        if state is None:
            return None
        remote = state[2]
        self.checks = backups.home_checks(remote)
        if preflight.blocking(self.checks):
            print_checks(console, preflight.blocking(self.checks))
            return None
        return backups.parse(remote)

    def restore_backup(self, backup_id: str) -> bool:
        """Replace the database and filestore with the ones of a backup, exactly as they were."""
        return record_run(self, "restore", self.target_type, lambda: self._restore_backup(backup_id), source=backup_id)

    # ─── hooks ───────────────────────────────────────────────────────────────

    @abstractmethod
    def _steps(self) -> list[tuple[str, Callable[[], bool]]]:
        """The deployment, in order."""

    @abstractmethod
    def _run(self, dry_run: bool) -> bool: ...

    @abstractmethod
    def _verify_odoo_answers(self) -> bool: ...

    @abstractmethod
    def _restore_script(self, seed_dir: str, **kwargs) -> str: ...

    @abstractmethod
    def _state_script(self) -> str: ...

    def _step_text(self, number: int, name: str) -> tuple[str, str, str]:
        """Progress, done and failure messages of a step."""
        return name, name, f"Failed: {name}"

    # ─── shared flow ─────────────────────────────────────────────────────────

    def _deploy(self, dry_run: bool) -> bool:
        console.print(f"\n[bold cyan]{self._banner.format(env=self.env.upper(), host=self.host)}[/bold cyan]\n")

        self.step = "pre-flight"
        if not self._preflight():
            return False

        try:
            return self._run(dry_run)
        finally:
            self._repeat_warnings()

    def _preflight(self) -> bool:
        cfg = {**self.cfg, "remote_path": self.remote_path, "db_user": self.db_user, "db_name": self.db_name}
        console.print(f"[dim]{self._preflight_text}[/dim]")
        checks = preflight.run(self.project_path, self.auth, cfg, env=self.env)
        print_checks(console, checks)
        self.checks = checks
        self._warnings = [c for c in checks if c["level"] == "warn" and not c["ok"]]
        return not preflight.blocking(checks)

    def _repeat_warnings(self):
        if self._warnings:
            console.print("[yellow]Warnings from the deploy:[/yellow]")
            print_checks(console, self._warnings)

    def _run_steps(self, steps: list[tuple[str, Callable[[], bool]]]) -> bool:
        for number, (name, step) in enumerate(steps, 1):
            self.step = name
            progress, done, failed = self._step_text(number, name)
            console.print(f"[dim]{progress}...[/dim]")
            if not step():
                if failed:
                    console.print(f"[red]✗ {failed}[/red]")
                return False
            console.print(f"[green]✓[/green] {done}")
        return True

    def _resolve_admin_login_password(self) -> str:
        """
        Return the password of Odoo's `admin` user, generating it once.

        Not the master password: this one is the login. Installing `base`
        leaves `admin` with the literal "admin" from
        `base/data/res_users_data.xml`, and the only code that replaces it is
        the web database manager, which `list_db = False` disables. Creating
        the database without setting this would publish an Odoo whose
        credentials are in Odoo's own source.
        """
        stored = load(self.project_path, self.env).get(ADMIN_LOGIN_PASSWD)
        if stored:
            return stored

        generated = random_password()
        path = save(self.project_path, self.env, {ADMIN_LOGIN_PASSWD: generated})
        console.print(f"[green]✔[/green] Generated the password of the admin user, stored in {path}")
        # It is applied by the database step, which only touches a database
        # whose admin password rkd never set. Saying so here is the
        # difference between a stored credential and a stored guess: the
        # secret file is gitignored, so a deploy from another clone lands
        # exactly in that case.
        console.print("[dim]  Applied only to a database rkd initialises; an existing one keeps its own.[/dim]")
        return generated

    # ─── database ────────────────────────────────────────────────────────────

    def _seed_database(self) -> bool:
        directory = seed_dir(self.env)
        ok, warnings = seed(
            project_path=self.project_path,
            env=self.env,
            source_db=self.seed_database,
            db_name=self.db_name,
            state_script=self._state_script(),
            restore_script=lambda has_filestore: self._restore_script(
                directory,
                env=self.env,
                source_db=self.seed_database,
                db_name=self.db_name,
                db_user=self.db_user,
                domain=self.cfg.get("domain", ""),
                odoo_version=self.cfg.get("odoo_version", "17.0"),
                has_filestore=has_filestore,
            ),
            run=self._run_script,
            ssh=self._ssh,
            rsync=self._rsync,
            console=console,
            before_restore=self._before_restore,
        )
        self.checks += warnings
        self._warnings += warnings
        return ok

    def _import(self, source_env: str, source_cfg: dict | None, file: Path | None, dry_run: bool, backup: bool) -> bool:
        backup_warnings: list[dict] = []

        def back_up() -> str:
            backup_id = backups.new_id()
            ok = self._create_backup(backup_id, None)
            if ok:
                backup_warnings.extend(c for c in self.checks if c["level"] == "warn" and not c["ok"])
                console.print("[dim]  Older backups are kept: --backup never removes them.[/dim]")
            else:
                self.step = "backup"
            return backup_id if ok else ""

        def restore_script(seed_dir: str, **kwargs) -> str:
            return backups.lock_script(self.env, self.remote_path) + self._restore_script(seed_dir, **kwargs)

        console.print(f"\n[bold cyan]Importing a database into {self.env.upper()} on {self.host}[/bold cyan]\n")
        ok, checks = run_import(
            env=self.env,
            dest=self._endpoint(),
            source=endpoint(source_env, source_cfg) if source_env else None,
            file=file,
            dry_run=dry_run,
            auth=self.auth,
            vps=self.cfg["vps"],
            domain=self.cfg.get("domain", ""),
            restore_script=restore_script,
            run=self._run_script,
            ssh=self._ssh,
            rsync=self._rsync,
            verify=self._verify_odoo_answers,
            console=console,
            backup=back_up if backup else None,
        )
        self.checks = [*checks, *backup_warnings]
        return ok

    # ─── backups ─────────────────────────────────────────────────────────────

    def _backup_facts(self, *, measure_filestore: bool = True) -> tuple[dict, str, dict] | None:
        """(endpoint, backup directory relative to home, remote facts), or `None` before connecting."""
        unsafe = preflight.blocking(preflight.target_checks([self.db_user, self.db_name], [self.remote_path]))
        if unsafe:
            self.checks = unsafe
            print_checks(console, unsafe)
            return None
        ep = self._endpoint()
        relative = backups.relative_dir(self.env, self.remote_path)
        script = backups.facts_script(ep, relative, measure_filestore=measure_filestore)
        timeout = preflight._MEASURE_TIMEOUT if measure_filestore else preflight._REMOTE_TIMEOUT
        return ep, relative, preflight._probe(self.auth, self.cfg["vps"], script, timeout, agent_forward=False)

    def _report(self, checks: list[dict]) -> bool:
        """Print `checks`, keep them for the history, and say whether the operation can go on."""
        self.checks = checks
        print_checks(console, checks)
        return not preflight.blocking(checks)

    def _still_running_hint(self) -> str:
        return (
            "If the connection was lost or timed out, the remote process may still be running: "
            f"check with rkd instance health --env {self.env} before retrying."
        )

    def _print_output(self, out: str, err: str) -> None:
        for text in (out, err):
            if text:
                console.print(text, markup=False, end="")

    def _create_backup(self, backup_id: str, keep: int | None) -> bool:
        state = self._backup_facts()
        if state is None:
            return False
        ep, relative, remote = state
        if not self._report(backups.create_checks(ep, remote)):
            return False
        root = f"{remote['home']}/{relative}"
        size_kb = int(remote["dest_db_bytes"]) // 1024 + int(remote.get("dest_filestore_kb") or 0)
        console.print(f"[dim]Backing up {self.db_name}...[/dim]")
        script = backups.create_script(ep, root, backup_id, keep, size_kb)
        rc, out, err = self._run_script(script, _RESTORE_TIMEOUT)
        filestore = parse_filestore(out)
        self._print_output("".join(line for line in out.splitlines(True) if parse_filestore(line) is None), err)
        if rc != 0:
            console.print(f"[red]✗ The backup failed. {self._still_running_hint()}[/red]")
            return False
        warnings = []
        if filestore is False:
            warnings.append(
                preflight._check(
                    "backup filestore",
                    "warn",
                    False,
                    "the backup carries no filestore: attachments are not in it",
                    f"Check that {self.db_name} has a filestore on the VPS.",
                )
            )
        if backups.PRUNE_WARNING in err:
            warnings.append(
                preflight._check(
                    "backup prune",
                    "warn",
                    False,
                    "old backups could not be removed",
                    f"Check the permissions and free space under {root}.",
                )
            )
        self.checks.extend(warnings)
        print_checks(console, warnings)
        console.print(f"[green]✓[/green] Backup {backup_id} saved in {root}/{backup_id}")
        return True

    def _restore_backup(self, backup_id: str) -> bool:
        if not backups.ID.fullmatch(backup_id):
            console.print("[red]✗ Not a backup id[/red]")
            return False
        state = self._backup_facts(measure_filestore=False)
        if state is None:
            return False
        ep, relative, remote = state
        backup = next((found for found in backups.parse(remote) if found["id"] == backup_id), None)
        if remote.get("reachable") == "yes" and backup is None:
            console.print(f"[red]✗ No backup {backup_id} on the VPS[/red]")
            return False
        checks = backups.restore_checks(ep, remote, backup) if backup else backups.home_checks(remote)
        if not self._report(checks):
            return False
        script = backups.lock_script(self.env, self.remote_path) + self._restore_script(
            f"{remote['home']}/{relative}/{backup_id}",
            env=self.env,
            source_db=backup["db_name"],
            db_name=self.db_name,
            db_user=self.db_user,
            odoo_version=self.cfg.get("odoo_version", "17.0"),
            has_filestore=backup["filestore"],
            replace=True,
            exact=True,
        )
        origin = f" (database {backup['db_name']})" if backup["db_name"] != self.db_name else ""
        console.print(f"[dim]Restoring {backup_id}{origin} into {self.db_name}...[/dim]")
        rc, out, err = self._run_script(script, _RESTORE_TIMEOUT)
        self._print_output(out, err)
        if rc != 0:
            console.print(
                f"[red]✗ The restore failed. The backup is still on the server: run "
                f"rkd instance backup restore --env {self.env} --backup {backup_id} to try again. "
                f"{self._still_running_hint()}[/red]"
            )
            return False
        answers = self._verify_odoo_answers()
        if RESTORE_WARNING not in err:
            return answers
        incomplete = preflight._check(
            "backup restore",
            "block",
            False,
            "the database was restored, but pg_restore ignored some statements: it may not be complete",
            "Read the output above and compare the instance with what the backup should hold.",
        )
        self.checks.append(incomplete)
        print_checks(console, [incomplete])
        return False

    def _endpoint(self) -> dict:
        return endpoint(self.env, {**self.cfg, "remote_path": self.remote_path, "type": self.target_type})

    # ─── SSH / transfer helpers ──────────────────────────────────────────────

    def _ssh(
        self,
        command: str,
        *,
        timeout: int | None = None,
        input: str | None = None,
        agent_forward: bool = False,
    ) -> bool:
        timeout = timeout or self._ssh_timeout
        cmd, env = build_ssh_cmd(self.auth, self.port, self.user, self.host, command, agent_forward=agent_forward)
        try:
            return subprocess.run(cmd, timeout=timeout, env=env, input=input, text=True).returncode == 0
        except subprocess.TimeoutExpired:
            # A build or a module install can legitimately take half an hour;
            # what must not happen is the deploy ending in a traceback that
            # says nothing about the remote process, which is still running.
            console.print(
                f"[red]Timed out after {timeout}s waiting for the VPS. The remote command may still be running.[/red]"
            )
            return False

    def _ssh_capture(self, command: str, *, input: str, timeout: int) -> tuple[int, str, str]:
        cmd, env = build_ssh_cmd(self.auth, self.port, self.user, self.host, command)
        try:
            result = subprocess.run(cmd, timeout=timeout, env=env, input=input, text=True, capture_output=True)
        except subprocess.TimeoutExpired:
            return 1, "", f"Timed out after {timeout}s waiting for the VPS. The remote command may still be running.\n"
        return result.returncode, result.stdout, result.stderr

    def _run_script(self, script: str, timeout: int) -> tuple[int, str, str]:
        return self._ssh_capture("bash -s", input=script, timeout=timeout)

    def _rsync(self, local: str, remote: str, extra_opts: list[str] | None = None) -> bool:
        cmd, env = build_rsync_cmd(self.auth, self.port, self.user, self.host, local, remote, extra_opts)
        return subprocess.run(cmd, env=env).returncode == 0
