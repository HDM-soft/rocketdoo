"""Scripts that seed an instance with a development database (#301)."""

import subprocess

import pytest

from rocketdoo.core.instance import db_seed

ARGS = {"source_db": "dev-db", "db_name": "odoo", "db_user": "odoo_prod", "domain": "erp.example.com", "odoo_version": "17.0"}


def docker(env="prod", **overrides):
    return db_seed.docker_restore_script("/opt/odoo-prod/prod", "/opt/odoo-prod/seed", env=env, **{**ARGS, **overrides})


def native(env="prod", **overrides):
    return db_seed.native_restore_script("/opt/odoo/seed", env=env, **{**ARGS, **overrides})


@pytest.mark.parametrize("script", [docker(), native(), docker("stage"), native("stage")])
def test_scripts_are_valid_bash_inside_braces(script):
    assert script.startswith("{\n") and script.endswith("}\n")
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)


@pytest.mark.parametrize("script", [docker(), native()])
def test_restore_drops_ownership_and_acl_and_uses_odoo_createdb_parameters(script):
    assert "--no-owner --no-acl --role=odoo_prod" in script
    assert "-E UTF8 -T template0 --lc-collate=C -O odoo_prod odoo" in script


def test_pg_restore_exit_one_is_a_warning_and_higher_is_a_failure():
    script = docker()
    assert 'if [ "$rc" -gt 1 ]' in script
    assert 'if [ "$rc" -eq 1 ]' in script
    assert "warning: pg_restore ignored some statements" in script


def test_docker_runs_inside_the_db_container_and_native_as_postgres():
    assert "cd /opt/odoo-prod/prod" in docker()
    assert "docker compose exec -T db pg_restore -U odoo_prod" in docker()
    assert "sudo -u postgres pg_restore -d odoo" in native()
    assert "-U " not in native()


@pytest.mark.parametrize("script", [docker(), native()])
def test_filestore_is_renamed_to_the_remote_database_name(script):
    assert "tar -xzf -" in script
    assert "mv /var/lib/odoo/filestore/.rkd_seed_tmp/dev-db /var/lib/odoo/filestore/odoo" in script
    assert "filestore.tar.gz" in script


def test_filestore_step_is_skipped_without_a_filestore():
    assert "tar -xzf" not in docker(has_filestore=False)
    assert "tar -xzf" not in native(has_filestore=False)


@pytest.mark.parametrize("script", [docker(), native()])
def test_mark_is_written_in_the_database_and_guarded_on_it(script):
    assert "VALUES ('rkd.seeded_from', 'dev-db'" in script
    assert "rkd.seeded_from" in script.split("already seeded")[0]
    assert script.index("already seeded") < script.index("pg_restore")
    assert "refusing to overwrite" in script


@pytest.mark.parametrize("env", ["stage", "prod"])
def test_both_environments_regenerate_the_uuid_and_archive_mailpit(env):
    sql = db_seed.neutralize_sql(env, "dev", "erp.example.com")
    assert "key = 'database.uuid'" in sql
    assert "name = 'Mailpit (rkd)' AND smtp_host = 'mailpit'" in sql
    assert "key = 'web.base.url.freeze'" in sql
    assert "'https://erp.example.com'" in sql


@pytest.mark.parametrize("env", ["stage", "prod"])
def test_the_mark_is_replaced_not_just_inserted(env):
    sql = db_seed.neutralize_sql(env, "dev", "erp.example.com")
    delete = sql.index("DELETE FROM ir_config_parameter WHERE key = 'rkd.seeded_from';")
    insert = sql.index("INSERT INTO ir_config_parameter")
    assert delete < insert


@pytest.mark.parametrize("env", ["stage", "prod"])
def test_generated_web_assets_are_cleared(env):
    sql = db_seed.neutralize_sql(env, "dev", "erp.example.com")
    assert "DELETE FROM ir_attachment WHERE url LIKE '/web/assets/%';" in sql


def test_prod_is_not_fully_neutralized_and_stage_is():
    prod = db_seed.neutralize_sql("prod", "dev", "erp.example.com")
    stage = db_seed.neutralize_sql("stage", "dev", "erp.example.com")
    assert "ir_cron" not in prod
    assert "fetchmail_server" not in prod
    assert "payment_provider" not in prod
    assert "UPDATE ir_cron SET active = false" in stage
    assert "UPDATE fetchmail_server" in stage
    assert "payment_provider" in stage


def test_base_url_is_left_alone_without_a_domain():
    assert "'web.base.url'" not in db_seed.neutralize_sql("prod", "dev")


def test_literals_are_escaped():
    sql = db_seed.neutralize_sql("prod", "o'brien", "a'b.com")
    assert "'o''brien'" in sql
    assert "https://a''b.com" in sql


@pytest.mark.parametrize("build", [docker, native])
@pytest.mark.parametrize("field", ["db_name", "db_user"])
def test_invalid_identifiers_are_rejected_before_generating(build, field):
    with pytest.raises(ValueError, match="identifiers"):
        build(**{field: 'x"; DROP DATABASE y; --'})


def test_unknown_environment_is_rejected():
    with pytest.raises(ValueError):
        db_seed.neutralize_sql("qa", "dev")


def test_multiline_values_cannot_break_the_heredoc():
    with pytest.raises(ValueError):
        db_seed.neutralize_sql("prod", "dev", "a.com\nRKD_SQL_EOF")


class TestTheGuardRunsForReal:
    """The guard decides whether a client's production gets overwritten, so it
    is exercised by running the script against fake binaries rather than by
    reading it: a `psql` that answers, a `createdb`/`pg_restore`/`dropdb` that
    record whether they were reached.
    """

    def _run(self, tmp_path, *, exists, marked, initialised, env="prod"):
        """Run the native script with a psql whose answers are scripted."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        log = tmp_path / "calls.log"
        answers = {
            "pg_database": "1" if exists else "",
            "ir_config_parameter": "1" if marked else "",
            "ir_module_module": "1" if initialised else "",
        }
        psql = '#!/bin/sh\necho psql >> %s\nfor a in "$@"; do\n' % log
        for needle, answer in answers.items():
            psql += f'  case "$a" in *{needle}*) echo "{answer}"; exit 0;; esac\n'
        psql += "done\nexit 0\n"
        (bin_dir / "psql").write_text(psql)
        for name in ("createdb", "pg_restore", "dropdb", "sudo", "tar", "sh", "odoo"):
            if name == "sudo":
                body = '#!/bin/sh\necho sudo >> %s\nif [ "$1" = -u ]; then shift 2; fi\nexec "$@"\n' % log
            elif name == "sh":
                continue
            else:
                body = f"#!/bin/sh\necho {name} >> {log}\nexit 0\n"
            (bin_dir / name).write_text(body)
        for f in bin_dir.iterdir():
            f.chmod(0o755)

        (tmp_path / "db.dump").write_text("")
        script = db_seed.native_restore_script(str(tmp_path), env=env, has_filestore=False, **ARGS)
        result = subprocess.run(
            ["bash", "-s"],
            input=script,
            text=True,
            capture_output=True,
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        )
        calls = log.read_text().split() if log.exists() else []
        return result, calls

    def test_an_initialised_database_that_was_not_seeded_is_refused(self, tmp_path):
        """Someone else's production: the one case that must never be dropped."""
        result, calls = self._run(tmp_path, exists=True, marked=False, initialised=True)

        assert result.returncode == 3
        assert "refusing to overwrite" in result.stderr
        assert "dropdb" not in calls
        assert "pg_restore" not in calls

    def test_an_already_seeded_database_is_left_alone(self, tmp_path):
        """The second deploy: no transfer, no restore, no neutralization."""
        result, calls = self._run(tmp_path, exists=True, marked=True, initialised=True)

        assert result.returncode == 0
        assert "dropdb" not in calls
        assert "pg_restore" not in calls

    def test_an_empty_leftover_database_is_dropped_and_restored(self, tmp_path):
        """A first attempt that died before installing anything."""
        result, calls = self._run(tmp_path, exists=True, marked=False, initialised=False)

        assert result.returncode == 0
        assert "dropdb" in calls
        assert "pg_restore" in calls

    def test_a_fresh_server_restores_without_dropping_anything(self, tmp_path):
        result, calls = self._run(tmp_path, exists=False, marked=False, initialised=False)

        assert result.returncode == 0
        assert "createdb" in calls
        assert "pg_restore" in calls

    def test_an_already_seeded_stage_is_not_neutralized_again(self, tmp_path):
        result, calls = self._run(tmp_path, exists=True, marked=True, initialised=True, env="stage")

        assert result.returncode == 0
        assert "odoo" not in calls

    def test_a_fresh_stage_is_neutralized_by_odoo_last(self, tmp_path):
        result, calls = self._run(tmp_path, exists=False, marked=False, initialised=False, env="stage")

        assert result.returncode == 0
        assert calls[-1] == "odoo"
        assert len(calls) - 1 - calls[::-1].index("psql") < calls.index("odoo")


@pytest.mark.parametrize("builder", [docker, native])
@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("dump_format", ["custom", "plain"])
@pytest.mark.parametrize("env", ["stage", "prod"])
def test_every_variant_is_valid_bash_inside_braces(builder, replace, dump_format, env):
    script = builder(env, replace=replace, dump_format=dump_format, mark="x.zip")
    assert script.startswith("{\n") and script.endswith("}\n")
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)


ODOO_NEUTRALIZE = {
    docker: "docker compose run --rm -T --no-deps -l traefik.enable=false web odoo neutralize -d odoo --logfile= < /dev/null || fail 1",
    native: "sudo -u odoo odoo neutralize -c /etc/odoo/odoo.conf -d odoo --logfile= < /dev/null || fail 1",
}


@pytest.mark.parametrize("builder", [docker, native])
@pytest.mark.parametrize("replace", [False, True])
def test_stage_runs_odoo_neutralize_after_the_rkd_sql(builder, replace):
    script = builder("stage", replace=replace)
    command = ODOO_NEUTRALIZE[builder]

    assert command in script
    assert script.index("VALUES ('rkd.seeded_from'") < script.index(f"\n{db_seed._SQL_HEREDOC}\n")
    assert script.index(f"\n{db_seed._SQL_HEREDOC}\n") < script.index("odoo neutralize") < script.rindex("}")
    assert db_seed.NEUTRALIZE_SKIPPED not in script


@pytest.mark.parametrize("builder", [docker, native])
@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("dump_format", ["custom", "plain"])
@pytest.mark.parametrize("version", ["15.0", "18.0"])
def test_prod_never_runs_odoo_neutralize(builder, replace, dump_format, version):
    script = builder("prod", replace=replace, dump_format=dump_format, odoo_version=version)

    assert "odoo neutralize" not in script
    assert db_seed.NEUTRALIZE_SKIPPED not in script


@pytest.mark.parametrize("builder", [docker, native])
@pytest.mark.parametrize("version", ["15.0", ""])
def test_stage_without_the_command_warns_instead(builder, version):
    script = builder("stage", odoo_version=version)

    assert "odoo neutralize -" not in script
    assert f'echo "{db_seed.NEUTRALIZE_SKIPPED}" >&2' in script


@pytest.mark.parametrize("version", ["19", "17.0-20240101", "16.0"])
def test_runs_odoo_neutralize_from_sixteen(version):
    assert db_seed.runs_odoo_neutralize("stage", version)
    assert not db_seed.runs_odoo_neutralize("prod", version)


@pytest.mark.parametrize("version", ["15.0", "", "latest"])
def test_odoo_neutralize_does_not_run_before_sixteen_or_unreadable(version):
    assert not db_seed.runs_odoo_neutralize("stage", version)


def test_an_unknown_dump_format_is_rejected():
    with pytest.raises(ValueError):
        native(dump_format="tar")


def test_docker_replace_stops_web_inside_the_braces_and_restarts_it_on_exit():
    script = docker(replace=True)
    assert script.index("trap 'docker compose up -d web </dev/null >/dev/null 2>&1' EXIT") < script.index(
        "docker compose stop web </dev/null"
    )
    assert script.index("docker compose stop web </dev/null") < script.index("dropdb")
    assert "already seeded" not in script
    assert "docker compose stop" not in docker()


class TestReplaceAndPlainRunForReal:
    def _run(
        self,
        tmp_path,
        *,
        replace=False,
        dump_format="custom",
        restore_rc=0,
        psql_stderr="",
        env="prod",
        odoo_rc=0,
        **overrides,
    ):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        log = tmp_path / "calls.log"
        psql = '#!/bin/sh\necho "psql $*" >> %s\n' % log
        psql += 'for a in "$@"; do\n'
        psql += '  case "$a" in *pg_database*|*ir_config_parameter*|*ir_module_module*) echo 1; exit 0;; esac\n'
        psql += "done\n"
        if psql_stderr:
            psql += f"echo '{psql_stderr}' >&2\n"
        psql += "cat > /dev/null\nexit 0\n"
        bodies = {
            "psql": psql,
            "createdb": f"#!/bin/sh\necho createdb >> {log}\n",
            "dropdb": f"#!/bin/sh\necho dropdb >> {log}\n",
            "pg_restore": f"#!/bin/sh\necho pg_restore >> {log}\nexit {restore_rc}\n",
            "systemctl": f'#!/bin/sh\necho "systemctl $*" >> {log}\n',
            "sudo": '#!/bin/sh\nif [ "$1" = -u ]; then shift 2; fi\nexec "$@"\n',
            "odoo": f'#!/bin/sh\necho "odoo $*" >> {log}\nexit {odoo_rc}\n',
            "tar": f"#!/bin/sh\necho 'tar '\"$*\" >> {log}\ncat > /dev/null\n",
            "sh": f"#!/bin/sh\necho 'sh '\"$*\" >> {log}\ncat > /dev/null\n",
        }
        for name, body in bodies.items():
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        (tmp_path / "db.dump").write_text("")
        (tmp_path / "db.sql").write_text("")
        script = db_seed.native_restore_script(
            str(tmp_path),
            env=env,
            has_filestore=bool(overrides.pop("has_filestore", False)),
            replace=replace,
            dump_format=dump_format,
            **{**ARGS, **overrides},
        )
        result = subprocess.run(
            ["bash", "-s"],
            input=script,
            text=True,
            capture_output=True,
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        )
        return result, log.read_text().splitlines() if log.exists() else []

    def test_replace_overwrites_a_marked_and_initialised_database(self, tmp_path):
        result, calls = self._run(tmp_path, replace=True)

        assert result.returncode == 0
        assert "dropdb" in calls
        assert "pg_restore" in calls

    def test_a_failed_restore_still_starts_odoo_again(self, tmp_path):
        result, calls = self._run(tmp_path, replace=True, restore_rc=2)

        assert result.returncode != 0
        assert calls.index("systemctl stop odoo") < calls.index("dropdb")
        assert calls[-1] == "systemctl start odoo"
        assert calls.count("dropdb") == 2

    def test_a_failed_odoo_neutralize_drops_the_database_and_starts_odoo(self, tmp_path):
        result, calls = self._run(tmp_path, replace=True, env="stage", odoo_rc=1)

        assert result.returncode != 0
        assert calls.count("dropdb") == 2
        assert calls[-1] == "systemctl start odoo"

    def test_odoo_neutralize_gets_the_conf_and_the_database(self, tmp_path):
        result, calls = self._run(tmp_path, replace=True, env="stage")

        assert result.returncode == 0
        assert "odoo neutralize -c /etc/odoo/odoo.conf -d odoo --logfile=" in calls

    def test_plain_dump_runs_psql_as_the_role_and_not_pg_restore(self, tmp_path):
        result, calls = self._run(tmp_path, replace=True, dump_format="plain")

        assert result.returncode == 0
        assert "pg_restore" not in calls
        assert any("SET ROLE odoo_prod" in c and "-f -" in c for c in calls)

    def test_an_error_in_a_plain_dump_is_a_warning_not_a_failure(self, tmp_path):
        result, _ = self._run(tmp_path, replace=True, dump_format="plain", psql_stderr="ERROR:  boom")

        assert result.returncode == 0
        assert db_seed.PLAIN_RESTORE_WARNING in result.stderr


def test_the_mark_and_the_tar_directory_are_independent():
    script = native(replace=True, mark="x.zip")
    assert "VALUES ('rkd.seeded_from', 'x.zip'" in script
    assert "/.rkd_seed_tmp/dev-db" in script


def test_the_plain_restore_discards_the_query_output_and_keeps_the_errors():
    script = native(dump_format="plain")
    assert "-f - < /opt/odoo/seed/db.sql > /dev/null 2> /opt/odoo/seed/restore.err" in script


def test_the_restart_traps_write_to_nowhere():
    assert "trap 'sudo systemctl start odoo >/dev/null 2>&1' EXIT" in native(replace=True)
    assert "up -d web </dev/null >/dev/null 2>&1' EXIT" in docker(replace=True)


def test_odoo_starts_again_even_when_the_session_output_is_a_broken_pipe(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    bodies = {
        "psql": "#!/bin/sh\ncat > /dev/null\n",
        "createdb": "#!/bin/sh\n",
        "dropdb": "#!/bin/sh\n",
        "pg_restore": "#!/bin/sh\nsleep 0.3\nexit 2\n",
        "systemctl": f'#!/bin/sh\necho noise >&2\necho "systemctl $*" >> {log}\n',
        "sudo": '#!/bin/sh\nwhile [ "${1#-}" != "$1" ] || [ "$1" = postgres ] || [ "$1" = odoo ]; do shift; done\nexec "$@"\n',
    }
    for name, body in bodies.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "db.dump").write_text("")
    script = db_seed.native_restore_script(str(tmp_path), env="prod", has_filestore=False, replace=True, **ARGS)

    subprocess.run(
        ["bash", "-c", "bash -s 2>&1 | true"],
        input=script,
        text=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
    )

    assert "systemctl start odoo" in log.read_text()
