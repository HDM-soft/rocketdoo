"""Seeding an instance with a database taken from the developer's machine.

Pure, like `proxy.py` and `gitman_remote.py`: each function returns the
`bash -s` script a deployer sends, and none of them touches a connection.

The dump and the filestore tarball are expected under `seed_dir` on the
server, under the names DUMP_FILE and FILESTORE_FILE; shipping them is the
caller's job. The scripts are wrapped in braces for the reason documented in
`deployer_docker._ensure_database`: bash reads a compound command whole, so
nothing `docker compose` does with the stdin it inherits can eat the rest.

The idempotence mark lives in the seeded database, never in a local file: a
file under `.rkd/` is lost on a clean clone of the project, and the next
deploy would restore the stale development dump over the customer's
production. In the database, the mark disappears exactly when it should --
when the database does.
"""

import shlex
from collections.abc import Callable
from functools import partial

from .config_manager import invalid_identifiers, major_version

DUMP_FILE = "db.dump"
SQL_FILE = "db.sql"
RESTORE_ERRORS = "restore.err"
FILESTORE_FILE = "filestore.tar.gz"
FILESTORE_ROOT = "/var/lib/odoo/filestore"
SEEDED_MARK = "rkd.seeded_from"
IGNORED_STATEMENTS = "ignored some statements"
DROP_FAILED = "the half restored database could not be dropped: Odoo was left stopped, restore again before starting it"
_DROP_RETRIES = 15
RESTORE_WARNING = f"warning: pg_restore {IGNORED_STATEMENTS}"
PLAIN_RESTORE_WARNING = f"warning: psql {IGNORED_STATEMENTS}"
STATE_PREFIX = "rkd_seed_state="
ODOO_NEUTRALIZE_FROM = 16
NEUTRALIZE_SKIPPED = "warning: odoo neutralize skipped"

_SQL_HEREDOC = "RKD_SQL_EOF"
_ENVIRONMENTS = ("stage", "prod")
_DUMP_FORMATS = ("custom", "plain")
# pg_restore exits 1 both when it skips statements and when it fails for good.
_IGNORED_ERRORS = "errors ignored on restore"
_FATAL_ERRORS = (
    "COPY failed|server closed the connection|no connection to the server|terminating connection|No space left on device"
)

_MAILPIT_NAME = "Mailpit (rkd)"
_MAILPIT_HOST = "mailpit"

_NEW_UUID = "uuid_in(md5(random()::text || clock_timestamp()::text)::cstring)::text"


def runs_odoo_neutralize(env: str, odoo_version: str) -> bool:
    """Whether Odoo's own `neutralize` command runs: towards stage, on a series that has it."""
    return env == "stage" and major_version(odoo_version) >= ODOO_NEUTRALIZE_FROM


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def neutralize_sql(env: str, source_db: str, domain: str = "") -> str:
    """The SQL that makes a restored development database safe to run on `env`.

    The two lists are different on purpose. Towards stage the whole database
    is neutralized: crons, outgoing and incoming mail and payment providers
    are switched off, because stage must not act on the world. Towards prod
    the list is short, because a full neutralize would switch off the crons
    of the instance that is being brought into service. What is kept in both:

    - `database.uuid` is regenerated, or seeding the same database into stage
      and prod would give two instances the same identity;
    - the Mailpit `ir.mail_server` is archived: it points at the host
      `mailpit`, which does not exist on the server, and every outgoing mail
      would fail without a sound;
    - `web.base.url` is set to the domain and `web.base.url.freeze` is
      dropped, so Odoo does not keep building links to localhost.

    Two more steps keep the import repeatable and the assets honest:

    - the idempotence mark is deleted before it is inserted, so a database
      that already carries it (a re-import) is replaced instead of failing;
    - the compiled web assets are deleted, because the database lands on a
      server with other code and Odoo regenerates the bundles on first request.

    Everything runs in one transaction together with the idempotence mark.
    Odoo's own `neutralize` runs after this SQL, never before: it inserts a
    dummy outgoing mail server, and the `UPDATE ir_mail_server` above would
    archive it.
    """
    if env not in _ENVIRONMENTS:
        raise ValueError(f"unknown environment {env!r}: expected one of {_ENVIRONMENTS}")
    if "\n" in domain or _SQL_HEREDOC in domain or _SQL_HEREDOC in source_db or "\n" in source_db:
        raise ValueError("domain and source database must be single-line values")

    statements = [
        f"UPDATE ir_config_parameter SET value = {_NEW_UUID}, write_date = now() WHERE key = 'database.uuid';",
        "UPDATE ir_mail_server SET active = false, write_date = now() "
        f"WHERE name = {_literal(_MAILPIT_NAME)} AND smtp_host = {_literal(_MAILPIT_HOST)};",
        "DELETE FROM ir_config_parameter WHERE key = 'web.base.url.freeze';",
        "DELETE FROM ir_attachment WHERE url LIKE '/web/assets/%';",
    ]
    if domain:
        statements.append(
            f"UPDATE ir_config_parameter SET value = {_literal('https://' + domain)}, write_date = now() "
            "WHERE key = 'web.base.url';"
        )
    if env == "stage":
        statements.append(
            "DO $rkd$ BEGIN\n"
            "  IF to_regclass('ir_cron') IS NOT NULL THEN UPDATE ir_cron SET active = false; END IF;\n"
            "  IF to_regclass('ir_mail_server') IS NOT NULL THEN UPDATE ir_mail_server SET active = false; END IF;\n"
            "  IF to_regclass('fetchmail_server') IS NOT NULL THEN\n"
            "    UPDATE fetchmail_server SET active = false, state = 'draft';\n"
            "  END IF;\n"
            "  IF to_regclass('payment_provider') IS NOT NULL THEN\n"
            "    UPDATE payment_provider SET state = 'disabled' WHERE state <> 'disabled';\n"
            "  END IF;\n"
            "  IF to_regclass('payment_acquirer') IS NOT NULL THEN\n"
            "    UPDATE payment_acquirer SET state = 'disabled' WHERE state <> 'disabled';\n"
            "  END IF;\n"
            "  DELETE FROM ir_config_parameter WHERE key = 'database.enterprise_code';\n"
            "END $rkd$;"
        )
    statements.append(f"DELETE FROM ir_config_parameter WHERE key = {_literal(SEEDED_MARK)};")
    statements.append(
        "INSERT INTO ir_config_parameter (key, value, create_date, write_date) "
        f"VALUES ({_literal(SEEDED_MARK)}, {_literal(source_db)}, now(), now());"
    )
    return "\n".join(statements) + "\n"


def _filestore_snippet(source_db: str, db_name: str) -> str:
    """The `sh -c` body that unpacks the tarball on stdin as `db_name`.

    The tarball holds a directory named after the source database, and
    `ir_attachment.store_fname` is relative to the directory of the database,
    so the directory is renamed to the remote name instead of copied.
    """
    tmp_dir = f"{FILESTORE_ROOT}/.rkd_seed_tmp"
    root, tmp = shlex.quote(FILESTORE_ROOT), shlex.quote(tmp_dir)
    target = shlex.quote(f"{FILESTORE_ROOT}/{db_name}")
    return (
        f"set -e; mkdir -p {root}; rm -rf {tmp}; mkdir {tmp}; tar -xzf - -C {tmp}; "
        f"rm -rf {target}; mv {shlex.quote(f'{tmp_dir}/{source_db}')} {target}; rmdir {tmp}"
    )


def _script(
    *,
    prefix: str,
    auth: str,
    filestore_runner: str,
    prologue: Callable[[list[str]], str],
    restart: str,
    seed_dir: str,
    env: str,
    source_db: str,
    db_name: str,
    db_user: str,
    domain: str,
    has_filestore: bool,
    odoo_neutralize: str,
    odoo_version: str,
    replace: bool = False,
    dump_format: str = "custom",
    mark: str = "",
    exact: bool = False,
) -> str:
    if exact and not replace:
        raise ValueError("an exact restore always replaces the database")
    if dump_format not in _DUMP_FORMATS:
        raise ValueError(f"unknown dump format {dump_format!r}: expected one of {_DUMP_FORMATS}")
    bad = invalid_identifiers(db_name, db_user)
    if bad:
        raise ValueError(f"not valid PostgreSQL identifiers: {', '.join(bad)}")
    sql = neutralize_sql(env, mark or source_db, domain)

    db, user = shlex.quote(db_name), shlex.quote(db_user)
    dump = shlex.quote(f"{seed_dir}/{DUMP_FILE}")
    sql_file = shlex.quote(f"{seed_dir}/{SQL_FILE}")
    errors = shlex.quote(f"{seed_dir}/{RESTORE_ERRORS}")
    tarball = shlex.quote(f"{seed_dir}/{FILESTORE_FILE}")
    psql = f"{prefix} psql{auth}"
    in_db = f"{psql} -d {db} -tAc"
    # Both archives are read in full before anything is stopped or dropped: a
    # truncated dump still has a valid table of contents.
    checks = []
    if replace and dump_format == "custom":
        checks.append(f"{prefix} pg_restore -f /dev/null < {dump}")
    if exact and has_filestore:
        checks.append(f"gzip -t {tarball}")
    marked = f"SELECT 1 FROM ir_config_parameter WHERE key = {_literal(SEEDED_MARK)}"
    initialised = "SELECT 1 FROM ir_module_module WHERE name = 'base' AND state = 'installed'"
    drop = f"{prefix} dropdb{auth} --if-exists {db}"

    lines = [
        "{",
        "set -e",
        # The output waits in a file: a session that dies turns stderr into a
        # broken pipe, and the write that finds out would kill the script.
        "log=$(mktemp)",
        'exec 4>&2 >"$log" 2>&1',
        "stopped=",
        "partial=",
        "finish() {",
        "  rc=$?",
        "  trap '' HUP INT TERM PIPE",
        "  set +e",
        # Odoo never comes back up on a database that was not restored and
        # neutralized to the end. Retried because PostgreSQL may be restarting.
        '  if [ -n "$partial" ]; then',
        f"    for _ in $(seq 1 {_DROP_RETRIES}); do",
        f"      if {drop}; then partial=; break; fi",
        "      sleep 2",
        "    done",
        "  fi",
        '  if [ -n "$partial" ]; then',
        f'    echo "{DROP_FAILED}"',
        '  elif [ -n "$stopped" ]; then',
        f"    {restart}",
        "  fi",
        '  cat "$log" >&4',
        '  rm -f "$log"',
        '  exit "$rc"',
        "}",
        "trap finish EXIT",
        "trap 'exit 129' HUP INT TERM",
        prologue(checks),
    ]
    if replace:
        lines.append(drop)
    else:
        lines += [
            f"exists=$({psql} -d postgres -tAc {shlex.quote(f'SELECT 1 FROM pg_database WHERE datname = {_literal(db_name)}')})",
            'if [ -n "$exists" ]; then',
            f'  if [ -n "$({in_db} {shlex.quote(marked)} 2>/dev/null)" ]; then',
            '    echo "database already seeded: left alone"',
            "    exit 0",
            "  fi",
            f'  if [ -n "$({in_db} {shlex.quote(initialised)} 2>/dev/null)" ]; then',
            '    echo "database exists, is initialised and was not seeded: refusing to overwrite it" >&2',
            "    exit 3",
            "  fi",
            f"  {drop}",
            "fi",
        ]
    if has_filestore:
        lines.append(f"{filestore_runner} {shlex.quote(_filestore_snippet(source_db, db_name))} < {tarball}")
    lines.append("partial=1")
    lines.append(f"{prefix} createdb{auth} -E UTF8 -T template0 --lc-collate=C -O {user} {db}")
    if dump_format == "plain":
        lines += [
            "set +e",
            f"{psql} -d {db} -q -c {shlex.quote(f'SET ROLE {db_user}')} -f - < {sql_file} > /dev/null 2> {errors}",
            "rc=$?",
            "set -e",
            f"cat {errors} >&2",
            'if [ "$rc" -ne 0 ]; then echo "psql failed" >&2; exit "$rc"; fi',
            f"if grep -q 'ERROR:' {errors}; then echo \"{PLAIN_RESTORE_WARNING}\" >&2; fi",
        ]
    else:
        lines += [
            # "Restored, some statements ignored" -- usually the roles and ACLs
            # --no-owner/--no-acl already skip -- is a warning, never silent. Any
            # other failure drops the database so a rerun starts clean.
            "set +e",
            f"messages=$({{ {prefix} env LC_ALL=C pg_restore{auth} -d {db} --no-owner --no-acl --role={user} < {dump}; }} 2>&1)",
            "rc=$?",
            "set -e",
            'if [ -n "$messages" ]; then printf \'%s\\n\' "$messages" >&2; fi',
            'if [ "$rc" -ne 0 ]; then',
            f'  if [ "$rc" -eq 1 ] && grep -q \'{_IGNORED_ERRORS}\' <<<"$messages" && ! grep -qE \'{_FATAL_ERRORS}\' <<<"$messages"; then',
            f'    echo "{RESTORE_WARNING}" >&2',
            "  else",
            '    echo "pg_restore failed" >&2',
            '    exit "$rc"',
            "  fi",
            "fi",
        ]
    if not exact:
        lines += [
            f"{psql} -d {db} -v ON_ERROR_STOP=1 -1 -q -f - <<'{_SQL_HEREDOC}'",
            sql.rstrip("\n"),
            _SQL_HEREDOC,
        ]
        if runs_odoo_neutralize(env, odoo_version):
            lines.append(f"{odoo_neutralize} -d {db} --logfile= < /dev/null")
        elif env == "stage":
            lines.append(f'echo "{NEUTRALIZE_SKIPPED}" >&2')
    lines += ["partial=", "}"]
    return "\n".join(lines) + "\n"


def _state_script(*, prefix: str, auth: str, prologue: str, db_name: str) -> str:
    db = shlex.quote(db_name)
    psql = f"{prefix} psql{auth}"
    in_db = f"{psql} -d {db} -tAc"
    exists_sql = shlex.quote(f"SELECT 1 FROM pg_database WHERE datname = {_literal(db_name)}")
    marked = shlex.quote(f"SELECT 1 FROM ir_config_parameter WHERE key = {_literal(SEEDED_MARK)}")
    initialised = shlex.quote("SELECT 1 FROM ir_module_module WHERE name = 'base' AND state = 'installed'")
    return "\n".join(
        [
            "{",
            "set -e",
            prologue,
            f"exists=$({psql} -d postgres -tAc {exists_sql})",
            "state=absent",
            'if [ -n "$exists" ]; then',
            "  state=empty",
            f'  if [ -n "$({in_db} {marked} 2>/dev/null)" ]; then state=seeded',
            f'  elif [ -n "$({in_db} {initialised} 2>/dev/null)" ]; then state=initialised',
            "  fi",
            "fi",
            f'echo "{STATE_PREFIX}$state"',
            "}",
            "",
        ]
    )


def parse_state(stdout: str) -> str:
    """`absent`, `empty`, `seeded` or `initialised`; `` if the script did not answer."""
    for line in stdout.splitlines():
        if line.startswith(STATE_PREFIX):
            return line[len(STATE_PREFIX) :].strip()
    return ""


def docker_state_script(compose_dir: str, *, db_name: str, db_user: str, ready_retries: int = 60) -> str:
    """Start the `db` service, wait for it, and say what state `db_name` is in.

    Asked before anything is dumped or shipped, so that a redeploy of an
    already seeded instance costs one SSH round trip instead of a transfer.
    """
    wait = (
        f"for _ in $(seq 1 {ready_retries}); do "
        f"if docker compose exec -T db pg_isready -h 127.0.0.1 -U {shlex.quote(db_user)} -q; then break; fi; sleep 2; done"
    )
    return _state_script(
        prefix="docker compose exec -T db",
        auth=f" -U {shlex.quote(db_user)}",
        prologue=f"cd {shlex.quote(compose_dir)}\ndocker compose up -d db\n{wait}",
        db_name=db_name,
    )


def native_state_script(*, db_name: str) -> str:
    return _state_script(prefix="sudo -u postgres", auth="", prologue=":", db_name=db_name)


def _docker_prologue(compose_dir: str, replace: bool, checks: list[str]) -> str:
    cd = f"cd {shlex.quote(compose_dir)}"
    if not replace:
        return cd
    return "\n".join([cd, *checks, "stopped=1", "docker compose stop web </dev/null"])


def _native_prologue(replace: bool, checks: list[str]) -> str:
    if not replace:
        return ":"
    return "\n".join([*checks, "stopped=1", "sudo systemctl stop odoo"])


def docker_restore_script(
    compose_dir: str,
    seed_dir: str,
    *,
    env: str,
    source_db: str,
    db_name: str,
    db_user: str,
    odoo_version: str,
    domain: str = "",
    has_filestore: bool = True,
    replace: bool = False,
    dump_format: str = "custom",
    mark: str = "",
    exact: bool = False,
) -> str:
    """Restore the seed into the `db` service of the compose at `compose_dir`."""
    return _script(
        prefix="docker compose exec -T db",
        auth=f" -U {shlex.quote(db_user)}",
        filestore_runner="docker compose run --rm -T --no-deps -l traefik.enable=false --entrypoint sh web -c",
        odoo_neutralize="docker compose run --rm -T --no-deps -l traefik.enable=false web odoo neutralize",
        odoo_version=odoo_version,
        prologue=partial(_docker_prologue, compose_dir, replace),
        restart="docker compose up -d web </dev/null",
        seed_dir=seed_dir,
        env=env,
        source_db=source_db,
        db_name=db_name,
        db_user=db_user,
        domain=domain,
        has_filestore=has_filestore,
        replace=replace,
        dump_format=dump_format,
        mark=mark,
        exact=exact,
    )


def native_restore_script(
    seed_dir: str,
    *,
    env: str,
    source_db: str,
    db_name: str,
    db_user: str,
    odoo_version: str,
    domain: str = "",
    has_filestore: bool = True,
    replace: bool = False,
    dump_format: str = "custom",
    mark: str = "",
    exact: bool = False,
) -> str:
    """Restore the seed into the system PostgreSQL, as the `postgres` user."""
    return _script(
        prefix="sudo -u postgres",
        auth="",
        filestore_runner="sudo -u odoo sh -c",
        odoo_neutralize="sudo -u odoo odoo neutralize -c /etc/odoo/odoo.conf",
        odoo_version=odoo_version,
        prologue=partial(_native_prologue, replace),
        restart="sudo systemctl start odoo",
        seed_dir=seed_dir,
        env=env,
        source_db=source_db,
        db_name=db_name,
        db_user=db_user,
        domain=domain,
        has_filestore=has_filestore,
        replace=replace,
        dump_format=dump_format,
        mark=mark,
        exact=exact,
    )
