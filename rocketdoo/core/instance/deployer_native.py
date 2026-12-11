"""
RocketDoo Instance - Native deployer
Installs Odoo via nightly packages on a bare VPS (no Docker).

Install flow:
  1. Install system dependencies + PostgreSQL
  2. Add Odoo nightly apt repository
  3. apt install odoo
  4. Create the PostgreSQL role Odoo authenticates as
  5. Configure /etc/odoo/odoo.conf
  6. rsync extra-addons to remote addons path, and sync Enterprise
  7. Install the gitman repositories, when used
  8. Create and initialise the database Odoo serves, and set the admin password
  9. Enable + start odoo systemd service
  10. Verify Odoo answers
"""

import subprocess
from collections.abc import Callable
from pathlib import Path

from rich.console import Console

from rocketdoo.cli_output import print_checks
from rocketdoo.core import addons_path as local_addons
from rocketdoo.core.gitman_config import gitman_module_paths, gitman_ssh_hosts

from . import preflight
from .config_manager import (
    DEBIAN_PG_MAX_CONNECTIONS,
    LOG_LEVEL_BY_ENV,
    NATIVE_ADDONS_PATH,
    REQUIREMENTS_FILE,
    REQUIREMENTS_TARGET,
    db_maxconn,
    resources_for,
)
from .db_import import endpoint
from .db_seed import SEEDED_MARK, native_restore_script, native_state_script
from .enterprise import branch, clone_script
from .gitman_remote import GITMAN_DIR, install_script
from .secrets_store import ADMIN_LOGIN_PASSWD, ADMIN_PASSWD, PG_PASS, load, random_password, save
from .seeding import record_run, run_import, seed, seed_dir
from .ssh_utils import build_rsync_cmd, build_ssh_cmd, ensure_dirs_command, resolve_auth

console = Console()

# Odoo nightly repository base URL
_NIGHTLY_KEY_URL = "https://nightly.odoo.com/odoo.key"
_NIGHTLY_DEB_URL = "https://nightly.odoo.com/{version}/nightly/deb/"

# Odoo's default HTTP port, which neither conf sets explicitly, and how
# many two-second rounds to give it to answer after a restart.
_HTTP_PORT = 8069
_HTTP_RETRIES = 45

# Written once the admin user's password has been replaced, so a step
# that failed is retried instead of skipped for good.
_ADMIN_PASSWORD_MARK = "rkd.admin_password_set"


class NativeInstanceDeployer:
    """
    Deploys Odoo natively (systemd service) on a Debian/Ubuntu VPS.

    Remote structure:
        /etc/odoo/odoo.conf
        /opt/odoo/extra-addons/     ← rsync'd from local
        /opt/odoo/enterprise/       ← if use_enterprise
        /opt/odoo/gitman/           ← if use_gitman
    """

    def __init__(self, env: str, env_config: dict, project_path: Path):
        self.env = env
        self.cfg = env_config
        self.project_path = Path(project_path)

        vps = env_config["vps"]
        self.host = vps["host"]
        self.port = vps.get("port", 22)
        self.user = vps["user"]
        self.auth = resolve_auth(vps, env, project_path)

        self.odoo_version = env_config.get("odoo_version", "17.0")
        self.remote_addons = env_config.get("remote_path", NATIVE_ADDONS_PATH)
        self.enterprise_path = "/opt/odoo/enterprise"
        self.odoo_conf_path = "/etc/odoo/odoo.conf"
        self.service_name = "odoo"

        self.db_user = env_config.get("db_user") or f"odoo_{env}"
        self.db_name = env_config.get("db_name") or self.db_user
        self.seed_database = env_config.get("seed_database", "")
        self.checks: list[dict] = []
        self.step = ""
        self._warnings: list[dict] = []

    # ─── public API ──────────────────────────────────────────────────────────

    def deploy(self, dry_run: bool = False) -> bool:
        """Run full native deployment. Returns True on success."""
        if dry_run:
            return self._deploy(dry_run)
        return record_run(self, "instance", "native", lambda: self._deploy(dry_run))

    def _deploy(self, dry_run: bool) -> bool:
        console.print(f"\n[bold cyan]Native deploy {self.env.upper()} → {self.host}[/bold cyan]\n")

        self.step = "pre-flight"
        if not self._preflight():
            return False

        try:
            return self._run(dry_run)
        finally:
            self._repeat_warnings()

    def _run(self, dry_run: bool) -> bool:
        if dry_run:
            self._show_plan()
            return True

        for label, fn in self._steps():
            self.step = label
            console.print(f"[dim]{label}...[/dim]")
            if not fn():
                console.print(f"[red]✗ Failed: {label}[/red]")
                return False
            console.print(f"[green]✓[/green] {label}")

        return True

    def _preflight(self) -> bool:
        cfg = {**self.cfg, "remote_path": self.remote_addons, "db_user": self.db_user, "db_name": self.db_name}
        console.print("[dim]Pre-flight checks...[/dim]")
        checks = preflight.run(self.project_path, self.auth, cfg, env=self.env)
        print_checks(console, checks)
        self.checks = checks
        self._warnings = [c for c in checks if c["level"] == "warn" and not c["ok"]]
        return not preflight.blocking(checks)

    def _repeat_warnings(self):
        if self._warnings:
            console.print("[yellow]Warnings from the deploy:[/yellow]")
            print_checks(console, self._warnings)

    def _steps(self) -> list[tuple[str, Callable[[], bool]]]:
        """The deployment, in order.

        `deploy()` runs this list and `_show_plan()` prints it, so a dry run
        cannot describe a sequence other than the one that would execute.
        """
        enterprise = (
            [(f"Syncing Enterprise → {self.enterprise_path}", self._sync_enterprise)]
            if self.cfg.get("use_enterprise", False)
            else []
        )
        gitman = (
            [(f"Installing gitman repositories → {GITMAN_DIR}", self._install_gitman)]
            if self.cfg.get("use_gitman", False)
            else []
        )
        # Independent of gitman: install_dependencies.sh only ever sees each
        # source's own requirements, never the project's (#336).
        requirements = (
            [(f"Installing {REQUIREMENTS_FILE} from the project", self._install_requirements)]
            if (self.project_path / REQUIREMENTS_FILE).is_file()
            else []
        )
        return [
            ("Installing system dependencies + PostgreSQL", self._install_system_deps),
            (f"Adding Odoo {self.odoo_version} nightly repository", self._add_odoo_repo),
            ("Installing Odoo", self._install_odoo),
            (f"Ensuring PostgreSQL role {self.db_user}", self._ensure_db_role),
            (f"Writing {self.odoo_conf_path}", self._configure_odoo),
            (f"Syncing extra-addons → {self.remote_addons}", self._sync_addons),
            *enterprise,
            *gitman,
            *requirements,
            (
                f"Seeding database {self.db_name} from the local {self.seed_database}"
                if self.seed_database
                else f"Ensuring database {self.db_name}",
                self._ensure_database,
            ),
            (f"Enabling Odoo service ({self.service_name})", self._enable_service),
            ("Verifying Odoo answers", self._verify_odoo_answers),
        ]

    # ─── install steps ────────────────────────────────────────────────────────

    def _install_system_deps(self) -> bool:
        packages = "curl wget gnupg2 apt-transport-https postgresql postgresql-client"
        if self.cfg.get("use_gitman", False):
            packages += " git python3-venv python3-pip"
        if (self.project_path / REQUIREMENTS_FILE).is_file():
            # The Odoo nightly deb depends on neither pip nor a toolchain, and
            # python3-pip only came in with gitman: without this the
            # requirements step fails on every project that does not use
            # third-party repos. python3-dev and build-essential because a
            # dependency with no wheel (python-ldap, M2Crypto, any sdist) has
            # nothing to compile with otherwise -- the two Dockerfiles install
            # them, the VPS did not (#336).
            packages += " python3-pip python3-dev build-essential"
        cmd = f"apt-get update -qq && apt-get install -y --no-install-recommends {packages}"
        return self._ssh(f'sudo bash -c "{cmd}"')

    def _add_odoo_repo(self) -> bool:
        key_cmd = f"wget -q -O - {_NIGHTLY_KEY_URL} | gpg --dearmor -o /usr/share/keyrings/odoo-archive-keyring.gpg"
        repo_url = _NIGHTLY_DEB_URL.format(version=self.odoo_version)
        repo_cmd = (
            f'echo "deb [signed-by=/usr/share/keyrings/odoo-archive-keyring.gpg] '
            f'{repo_url} ./" | tee /etc/apt/sources.list.d/odoo.list'
        )
        return self._ssh(f"sudo bash -c '{key_cmd}'") and self._ssh(f"sudo bash -c '{repo_cmd}'")

    def _install_odoo(self) -> bool:
        return self._ssh("sudo apt-get update -qq && sudo apt-get install -y odoo")

    def _resolve_admin_passwd(self) -> str:
        """
        Return the Odoo master password, generating one only on first deploy.

        Reused from the local secret store so it stays stable across deploys
        and remains recoverable (it used to default to the literal 'admin').
        """
        configured = self.cfg.get("admin_passwd")
        if configured:
            return configured

        stored = load(self.project_path, self.env).get(ADMIN_PASSWD)
        if stored:
            return stored

        generated = random_password()
        path = save(self.project_path, self.env, {ADMIN_PASSWD: generated})
        console.print(f"[green]✔[/green] Generated admin_passwd, stored in {path}")
        return generated

    def _resolve_db_password(self) -> str:
        """
        Return the PostgreSQL password of this environment's role.

        Generated once and kept in the local secret store, like the master
        password: the role is created with it and odoo.conf declares it, so a
        redeploy that invented a new one would leave Odoo unable to
        authenticate against its own database.
        """
        stored = load(self.project_path, self.env).get(PG_PASS)
        if stored:
            return stored

        generated = random_password()
        path = save(self.project_path, self.env, {PG_PASS: generated})
        console.print(f"[green]✔[/green] Generated database password, stored in {path}")
        return generated

    def _install_requirements(self) -> bool:
        """Install the project's requirements.txt into the interpreter Odoo runs.

        The system Python here, same as the gitman `scripts:` do -- a virtualenv
        would be invisible to the Odoo the Debian package starts.

        No --break-system-packages: the flag arrived in pip 23 and odoo nightly
        on an older base may predate it. Removing EXTERNALLY-MANAGED is a no-op
        where it does not exist, which is the mechanism both Dockerfiles use.
        --ignore-installed for the same reason as there: pip otherwise refuses
        to uninstall what apt put in place.
        """
        # By stdin and not rsync: this is the only transfer of the native
        # deployer whose destination lives under a root-owned directory that
        # nothing else creates. rsync does not make the directory and does not
        # use sudo, so with the wizard's default user (`ubuntu`) it fails with
        # "change_dir failed" or "Permission denied". `_configure_odoo` already
        # writes a root-owned file this way (#336).
        written = self._ssh(
            f"sudo mkdir -p {Path(REQUIREMENTS_TARGET).parent} && sudo tee {REQUIREMENTS_TARGET} > /dev/null",
            input=(self.project_path / REQUIREMENTS_FILE).read_text(),
        )
        if not written:
            console.print(f"[red]✗ Failed to write {REQUIREMENTS_TARGET}[/red]")
            return False
        if not self._ssh(
            "{ sudo rm -f /usr/lib/python*/EXTERNALLY-MANAGED; "
            f"sudo python3 -m pip install --ignore-installed -r {REQUIREMENTS_TARGET}; }}"
        ):
            return False
        # Measured on a real build: a project declaring authlib gets cryptography
        # bumped and apt's pyOpenSSL stops working, so Odoo does not import at
        # all. Without this, the step reports success and `_verify_odoo_answers`
        # fails thirty lines later with no idea why -- after the restart has
        # already taken the running Odoo down with it (#336).
        #
        # `odoo.addons.base` and not `odoo`: from 19.0 the `odoo` package has no
        # __init__.py (PEP 420 namespace package, startup moved to init.py), so
        # `import odoo` runs no Odoo code and exits 0 on a broken interpreter --
        # measured on odoo:19.0 and 20.0, which is the series the nightly deb
        # installs too. `odoo.addons.base` is what load_server_wide_modules()
        # imports, and it exits 1 on all six series.
        #
        # Under sudo, same as the install: sudo resets PATH to secure_path, so
        # without it the check would run whatever python3 the SSH user's profile
        # puts first -- a pyenv or an activated venv would report Odoo missing
        # and block a perfectly healthy deploy with a hint about pyopenssl.
        if not self._ssh('sudo python3 -c "import odoo.addons.base"'):
            console.print(
                "[red]✗ Odoo stopped importing after installing the requirements[/red]\n"
                "  A dependency upgraded a package Odoo relies on. If the error above\n"
                "  names OpenSSL/GEN_EMAIL, add `pyopenssl` to the project's requirements.txt."
            )
            return False
        return True

    def _ensure_db_role(self) -> bool:
        """
        Create the role odoo.conf authenticates as, or realign its password.

        The Debian package creates a role named `odoo`, while the wizard's
        default user is `odoo_{env}`, which nothing else ever created: the
        deploy reported success and left an Odoo that could not connect.
        Realigning an existing role is what makes a redeploy work after the
        secret file was regenerated.
        """
        quoted = self._resolve_db_password().replace("'", "''")
        sql = (
            "DO $rkd$\n"
            "BEGIN\n"
            f"  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{self.db_user}') THEN\n"
            f"    RAISE NOTICE 'role % already existed: realigning its password', '{self.db_user}';\n"
            f"    ALTER ROLE \"{self.db_user}\" WITH LOGIN CREATEDB PASSWORD '{quoted}';\n"
            "  ELSE\n"
            f"    RAISE NOTICE 'creating role %', '{self.db_user}';\n"
            f"    CREATE ROLE \"{self.db_user}\" WITH LOGIN CREATEDB PASSWORD '{quoted}';\n"
            "  END IF;\n"
            "END\n"
            "$rkd$;\n"
        )
        # The password travels by stdin for the same reason the conf body does:
        # it never becomes an argv element, on either end of the connection.
        return self._ssh("sudo -u postgres psql -v ON_ERROR_STOP=1 -q -f -", input=sql)

    def _configure_odoo(self) -> bool:
        admin_passwd = self._resolve_admin_passwd()
        db_password = self._resolve_db_password()
        tuning = resources_for(self.env, self.cfg)
        workers = tuning["workers"]
        log_level = LOG_LEVEL_BY_ENV.get(self.env, "info")
        # Nothing stands in front of a native deploy today (Traefik for this
        # path is #211), and with proxy_mode on Odoo trusts the X-Forwarded-*
        # headers of whoever reaches it directly.
        proxy_mode = bool(self.cfg.get("proxy_mode", False))

        addons_path = self._addons_path()

        conf = (
            "[options]\n"
            f"addons_path = {addons_path}\n"
            "data_dir = /var/lib/odoo\n"
            f"admin_passwd = {admin_passwd}\n"
            "db_host = localhost\n"
            "db_port = 5432\n"
            f"db_user = {self.db_user}\n"
            f"db_password = {db_password}\n"
            f"db_name = {self.db_name}\n"
            f"db_maxconn = {db_maxconn(DEBIAN_PG_MAX_CONNECTIONS, workers)}\n"
            f"log_level = {log_level}\n"
            "logfile = /var/log/odoo/odoo-server.log\n"
            f"workers = {workers}\n"
            f"max_cron_threads = {tuning['max_cron_threads']}\n"
            "gevent_port = 8072\n"
            f"limit_memory_hard = {tuning['limit_memory_hard']}\n"
            f"limit_memory_soft = {tuning['limit_memory_soft']}\n"
            # The native conf did not declare these at all, so it fell back to
            # Odoo's defaults while the Docker template fixed its own: two
            # answers to one question (#332).
            f"limit_time_cpu = {tuning['limit_time_cpu']}\n"
            f"limit_time_real = {tuning['limit_time_real']}\n"
            f"limit_request = {tuning['limit_request']}\n"
            f"proxy_mode = {proxy_mode}\n"
            "list_db = False\n"
        )

        # The conf body (including admin_passwd) travels through stdin rather
        # than being embedded in the command string: it never touches argv,
        # so it cannot appear in `ps aux` and cannot be affected by shell
        # quoting rules regardless of what a value contains. It now also
        # carries the database password, so the file is restricted to the
        # service user instead of keeping tee's world-readable default.
        command = (
            f"sudo tee {self.odoo_conf_path} > /dev/null"
            f" && sudo chown odoo: {self.odoo_conf_path}"
            f" && sudo chmod 640 {self.odoo_conf_path}"
        )
        return self._ssh(command, input=conf)

    def _addons_path(self) -> str:
        """Enterprise, extra-addons and its nested directories, then gitman: the order of the local conf."""
        entries = [self.enterprise_path] if self.cfg.get("use_enterprise", False) else []
        entries += local_addons.discover(self.project_path, self.remote_addons)
        if self.cfg.get("use_gitman", False):
            entries += gitman_module_paths(self.project_path / preflight.gitman_file(self.cfg), GITMAN_DIR)
        return ",".join(entries)

    def _sync_addons(self) -> bool:
        addons_dir = self.project_path / "addons"
        if not addons_dir.exists():
            console.print("[yellow]  No local addons/ directory found — skipping sync[/yellow]")
            return True

        if not self._ssh(ensure_dirs_command([self.remote_addons], self.remote_addons, self.user)):
            console.print(f"[red]✗ Could not create {self.remote_addons} on the VPS[/red]")
            return False
        return self._rsync(f"{addons_dir}/", f"{self.remote_addons}/")

    def _sync_enterprise(self) -> bool:
        if not self.cfg.get("use_enterprise", False):
            return True

        dest = self.enterprise_path
        if not self._ssh(ensure_dirs_command([dest], dest, self.user)):
            console.print(f"[red]✗ Could not create {dest} on the VPS[/red]")
            return False

        if self.cfg.get("enterprise_source", "rsync") == "clone":
            try:
                script = clone_script(dest, branch(self.odoo_version))
            except ValueError as error:
                console.print(f"[red]✗ {error}[/red]")
                return False
            if not self._ssh("bash -s", agent_forward=True, timeout=1800, input=script):
                console.print(
                    "[red]✗ The odoo/enterprise clone failed; see the remote output above. If it is access, the SSH agent must hold a key with access to the repository (ssh-add -l).[/red]"
                )
                return False
            return True

        local = self.project_path / "enterprise"
        console.print("[dim]  The first run transfers hundreds of MB.[/dim]")
        return self._rsync(f"{local}/", f"{dest}/", ["--exclude", ".git/"])

    def _install_gitman(self) -> bool:
        config = self.project_path / preflight.gitman_file(self.cfg)
        if not config.is_file():
            console.print(f"[red]✗ {config.name} is missing from the project[/red]")
            return False
        dependencies = self.project_path / preflight.INSTALL_SCRIPT
        script = install_script(
            self.env,
            config.read_text(),
            gitman_ssh_hosts(config),
            dependencies.read_text() if dependencies.is_file() else "",
        )
        if not self._ssh("bash -s", timeout=1800, input=script, agent_forward=True):
            console.print(
                "[red]✗ gitman install failed; see the remote output above. For a private repository the "
                "SSH agent must hold a key with access to it (ssh-add -l).[/red]"
            )
            return False
        return True

    def _resolve_admin_login_password(self) -> str:
        """
        Return the password of Odoo's `admin` user, generating it once.

        Not the master password: this one is the login. Installing `base`
        leaves `admin` with the literal "admin" from
        `base/data/res_users_data.xml`, and the only code that replaces it is
        the web database manager, which `list_db = False` disables. Creating
        the database without setting this would publish an Odoo on port
        8069 whose credentials are in Odoo's own source.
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

    def _ensure_database(self) -> bool:
        """
        Create the database Odoo will serve, install `base`, and set the
        password of its `admin` user.

        With `list_db = False` there is no web database manager, so nothing
        else would ever create it: the deploy used to finish with Odoo running
        and no database to serve. Both halves are guarded separately, so a
        redeploy neither recreates the database nor reinstalls base, and a
        database left empty by an interrupted first attempt gets initialised
        on the next run instead of being skipped as already existing.

        The database is created with Odoo's own parameters rather than the
        cluster's defaults: `template1` is mutable and its encoding follows
        the cluster, so a VPS whose cluster came up `SQL_ASCII` would get a
        database that corrupts every non-ASCII translation `base` loads.

        The service is stopped before initialising because the Debian package
        starts it on install: its cron thread opens a registry on every
        database it can see, including this one while the schema is still
        being written. It stops only on the run that initialises, so a
        redeploy leaves a live instance alone until the restart in the next
        step.

        The script travels by stdin rather than as one `bash -c` argument:
        quoting an SQL literal inside a shell command inside an SSH command
        is three levels of escaping to get right, and getting it wrong here
        means an unrunnable deploy. The heredoc that carries the password
        keeps it out of argv on the far end, the way the conf body is kept
        out of it, and `< /dev/null` keeps the install from reading the
        script bash is being fed -- today the guard happens to protect it,
        because bash reads a whole `if` block before running any of it, but
        that is an accident of where the line sits.
        """
        # Every piece is built inside this one expression, including the
        # password: a secret routed through an intermediate variable is
        # exactly the shape tests/test_secrets_hardening.py watches for,
        # because that is how it would reach an argv by accident.
        if self.seed_database and not self._seed_database():
            return False
        script = (
            "set -e\n"
            f"if ! sudo -u postgres psql -tAc \"SELECT 1 FROM pg_database WHERE datname = '{self.db_name}'\""
            " | grep -q 1; then\n"
            f'  sudo -u postgres createdb -E UTF8 -T template0 --lc-collate=C -O "{self.db_user}" "{self.db_name}"\n'
            "fi\n"
            # `base` installed, not merely the table existing: Odoo commits
            # ir_module_module seconds into the install and finishes minutes
            # later, so an interrupted first attempt would otherwise look done
            # forever. psql's own error on a database without the table is
            # stderr, and an empty answer here means "install it" either way.
            f'if [ -z "$(sudo -u postgres psql -d "{self.db_name}" -tAc'
            " \"SELECT 1 FROM ir_module_module WHERE name = 'base' AND state = 'installed'\" 2>/dev/null)\" ]; then\n"
            f"  sudo systemctl stop {self.service_name}\n"
            f'  sudo -u odoo odoo -c {self.odoo_conf_path} -d "{self.db_name}" -i base'
            " --workers=0 --max-cron-threads=0 --stop-after-init --logfile= < /dev/null\n"
            "fi\n"
            # Its own guard, and a mark of its own: an install that succeeded
            # while this step failed must be retried, or the admin user keeps
            # the password `base` ships with.
            f'if [ -z "$(sudo -u postgres psql -d "{self.db_name}" -tAc'
            # A seeded database never carries rkd.admin_password_set, so
            # without the second key this step would replace the password of
            # the customer's admin user with a generated one.
            f" \"SELECT 1 FROM ir_config_parameter WHERE key IN ('{_ADMIN_PASSWORD_MARK}', '{SEEDED_MARK}')\""
            ' 2>/dev/null)" ]; then\n'
            f'  sudo -u odoo odoo shell -c {self.odoo_conf_path} -d "{self.db_name}"'
            " --logfile= <<'RKD_PY'\n"
            f"env.ref('base.user_admin').write({{'password': '{self._resolve_admin_login_password()}'}})\n"
            f"env['ir.config_parameter'].sudo().set_param('{_ADMIN_PASSWORD_MARK}', '1')\n"
            "env.cr.commit()\n"
            "RKD_PY\n"
            "fi\n"
        )
        # Installing base on a fresh database is minutes, not seconds.
        return self._ssh("bash -s", timeout=1800, input=script)

    def _enable_service(self) -> bool:
        return self._ssh(f"sudo systemctl enable {self.service_name} && sudo systemctl restart {self.service_name}")

    def _verify_odoo_answers(self) -> bool:
        """
        Confirm the deploy delivered something that works.

        `systemctl restart` on a Type=simple unit returns as soon as the
        process forks, so it reports success for an Odoo that dies seconds
        later on a database it cannot authenticate against -- which is the
        exact failure #248 is about, and the one path a redeploy would
        otherwise never exercise, because both halves of the database step
        are skipped once the database exists. An answer on /web/login proves
        the conf, the role, the password and the database at once.
        """
        script = (
            f"for _ in $(seq 1 {_HTTP_RETRIES}); do\n"
            f"  if curl -sf -o /dev/null http://127.0.0.1:{_HTTP_PORT}/web/login; then exit 0; fi\n"
            "  sleep 2\n"
            "done\n"
            "echo 'Odoo did not answer; last lines of its log:' >&2\n"
            "sudo tail -n 30 /var/log/odoo/odoo-server.log >&2 || true\n"
            "exit 1\n"
        )
        return self._ssh("bash -s", timeout=180, input=script)

    # ─── helpers ─────────────────────────────────────────────────────────────

    def _ssh_capture(self, command: str, *, input: str, timeout: int) -> tuple[int, str, str]:
        cmd, env = build_ssh_cmd(self.auth, self.port, self.user, self.host, command)
        try:
            result = subprocess.run(cmd, timeout=timeout, env=env, input=input, text=True, capture_output=True)
        except subprocess.TimeoutExpired:
            return 1, "", f"Timed out after {timeout}s waiting for the VPS. The remote command may still be running.\n"
        return result.returncode, result.stdout, result.stderr

    def _seed_database(self) -> bool:
        directory = seed_dir(self.env)
        ok, warnings = seed(
            project_path=self.project_path,
            env=self.env,
            source_db=self.seed_database,
            db_name=self.db_name,
            state_script=native_state_script(db_name=self.db_name),
            restore_script=lambda has_filestore: native_restore_script(
                directory,
                env=self.env,
                source_db=self.seed_database,
                db_name=self.db_name,
                db_user=self.db_user,
                domain=self.cfg.get("domain", ""),
                odoo_version=self.odoo_version,
                has_filestore=has_filestore,
            ),
            run=lambda script, timeout: self._ssh_capture("bash -s", input=script, timeout=timeout),
            ssh=self._ssh,
            rsync=self._rsync,
            console=console,
            before_restore=f"sudo systemctl stop {self.service_name}\n",
        )
        self.checks += warnings
        self._warnings += warnings
        return ok

    def import_database(
        self,
        *,
        source_env: str = "",
        source_cfg: dict | None = None,
        file: Path | None = None,
        dry_run: bool = False,
    ) -> bool:
        """Replace this environment's database with another environment's or a file's."""
        if dry_run:
            return self._import(source_env, source_cfg, file, dry_run)
        return record_run(
            self,
            "import-db",
            "native",
            lambda: self._import(source_env, source_cfg, file, dry_run),
            source=source_env or (file.name if file else ""),
        )

    def _import(self, source_env: str, source_cfg: dict | None, file: Path | None, dry_run: bool) -> bool:
        console.print(f"\n[bold cyan]Importing a database into {self.env.upper()} on {self.host}[/bold cyan]\n")
        ok, self.checks = run_import(
            env=self.env,
            dest=endpoint(self.env, self.cfg),
            source=endpoint(source_env, source_cfg) if source_env else None,
            file=file,
            dry_run=dry_run,
            auth=self.auth,
            vps=self.cfg["vps"],
            domain=self.cfg.get("domain", ""),
            restore_script=native_restore_script,
            run=lambda script, timeout: self._ssh_capture("bash -s", input=script, timeout=timeout),
            ssh=self._ssh,
            rsync=self._rsync,
            verify=self._verify_odoo_answers,
            console=console,
        )
        return ok

    def _rsync(self, local: str, remote: str, extra_opts: list[str] | None = None) -> bool:
        cmd, env = build_rsync_cmd(self.auth, self.port, self.user, self.host, local, remote, extra_opts)
        return subprocess.run(cmd, env=env).returncode == 0

    def _ssh(self, command: str, timeout: int = 300, input: str | None = None, agent_forward: bool = False) -> bool:
        cmd, env = build_ssh_cmd(self.auth, self.port, self.user, self.host, command, agent_forward=agent_forward)
        try:
            return subprocess.run(cmd, timeout=timeout, env=env, input=input, text=True).returncode == 0
        except subprocess.TimeoutExpired:
            # A step that installs a module can legitimately take half an
            # hour; what must not happen is the whole deploy ending in a
            # traceback that says nothing about the remote process, which is
            # still running.
            console.print(
                f"[red]Timed out after {timeout}s waiting for the VPS. The remote command may still be running.[/red]"
            )
            return False

    def _show_plan(self):
        console.print("\n[bold]DRY-RUN — Steps that would be executed:[/bold]")
        for i, (label, _fn) in enumerate(self._steps(), 1):
            console.print(f"  [cyan]{i}.[/cyan] {label}")
        console.print()

    def health_check(self) -> bool:
        domain = self.cfg.get("domain", "")
        if not domain:
            return False
        return self._ssh(f"curl -sf --max-time 10 https://{domain}/web/health -o /dev/null")
