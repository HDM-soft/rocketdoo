"""Format detection, validation and staging of imported databases (#357)."""

import hashlib
import os
import stat
import subprocess
import tarfile
import zipfile

import pytest

from rocketdoo.core.instance import db_import


def make_zip(path, members):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path


GOOD = {
    "dump.sql": "SELECT 1;\n",
    "manifest.json": '{"major_version": "17.0"}',
    "filestore/ab/file1": "aaa",
    "filestore/cd/file2": "bbbb",
}


def test_a_good_odoo_zip_is_recognised(tmp_path):
    info = db_import.inspect_file(make_zip(tmp_path / "b.zip", GOOD))
    assert info["error"] == ""
    assert info["format"] == "odoo_zip"
    assert info["odoo_version"] == "17.0"
    assert info["has_filestore"] is True
    assert info["bytes"] == len("SELECT 1;\n") + 3 + 4


def test_a_zip_without_a_filestore(tmp_path):
    info = db_import.inspect_file(make_zip(tmp_path / "b.zip", {"dump.sql": "x"}))
    assert info["has_filestore"] is False
    assert info["odoo_version"] == ""
    assert info["bytes"] == 1


def test_an_unreadable_manifest_leaves_the_version_empty(tmp_path):
    info = db_import.inspect_file(make_zip(tmp_path / "b.zip", {"dump.sql": "x", "manifest.json": "{nope"}))
    assert info["error"] == ""
    assert info["odoo_version"] == ""


def test_a_custom_dump_is_recognised_by_its_magic(tmp_path):
    path = tmp_path / "any.bin"
    path.write_bytes(b"PGDMP\x01rest")
    info = db_import.inspect_file(path)
    assert (info["format"], info["bytes"], info["error"]) == ("custom", 10, "")


def test_a_plain_sql_file(tmp_path):
    path = tmp_path / "d.sql"
    path.write_text("SELECT 1;")
    assert db_import.inspect_file(path)["format"] == "plain"


@pytest.mark.parametrize("name", ["/etc/x", "../x", "filestore/../../x", "C:\\x", "a\\b"])
def test_one_unsafe_member_rejects_the_whole_zip(tmp_path, name):
    info = db_import.inspect_file(make_zip(tmp_path / "b.zip", {"dump.sql": "x", name: "y"}))
    assert info["error"]
    assert info["format"] == ""


def test_a_zip_without_dump_sql_names_the_expected_format(tmp_path):
    info = db_import.inspect_file(make_zip(tmp_path / "b.zip", {"rkd-shared.json": "{}"}))
    assert "dump.sql" in info["error"]


def test_an_unknown_format_is_rejected(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("hello")
    assert db_import.inspect_file(path)["error"]


def test_a_missing_file_is_an_error_not_an_exception(tmp_path):
    assert db_import.inspect_file(tmp_path / "nope.sql")["error"]


@pytest.mark.parametrize("name", ["a\nb.sql", "xRKD_SQL_EOFx.sql"])
def test_a_file_name_that_cannot_be_a_mark_is_rejected(tmp_path, name):
    path = tmp_path / name
    path.write_text("SELECT 1;")
    assert db_import.inspect_file(path)["error"]


def test_staging_a_zip_extracts_the_sql_and_repacks_the_filestore(tmp_path):
    src = make_zip(tmp_path / "b.zip", GOOD)
    out = tmp_path / "out"
    out.mkdir()

    assert db_import.stage_file(src, out, "odoo_prod") == ("plain", True)
    assert (out / "db.sql").read_text() == "SELECT 1;\n"
    with tarfile.open(out / "filestore.tar.gz") as tar:
        contents = {m.name: tar.extractfile(m).read() for m in tar.getmembers()}
    assert contents == {"odoo_prod/ab/file1": b"aaa", "odoo_prod/cd/file2": b"bbbb"}


def test_staging_a_zip_without_a_filestore_makes_no_tarball(tmp_path):
    src = make_zip(tmp_path / "b.zip", {"dump.sql": "x"})
    out = tmp_path / "out"
    out.mkdir()

    assert db_import.stage_file(src, out, "odoo") == ("plain", False)
    assert not (out / "filestore.tar.gz").exists()


@pytest.mark.parametrize(
    ("name", "data", "fmt", "staged"), [("d.dump", b"PGDMP1", "custom", "db.dump"), ("d.sql", b"SELECT 1;", "plain", "db.sql")]
)
def test_staging_a_dump_links_it_without_copying(tmp_path, name, data, fmt, staged):
    src = tmp_path / name
    src.write_bytes(data)
    out = tmp_path / "out"
    out.mkdir()

    assert db_import.stage_file(src, out, "odoo") == (fmt, False)
    assert (out / staged).is_symlink()
    assert os.path.samefile(out / staged, src)


def test_staging_an_unknown_format_raises(tmp_path):
    src = tmp_path / "notes.txt"
    src.write_text("x")
    with pytest.raises(ValueError):
        db_import.stage_file(src, tmp_path, "odoo")


def test_endpoint_derives_the_defaults_of_a_docker_environment():
    got = db_import.endpoint(
        "stage", {"type": "docker", "vps": {"host": " ERP.Example.com ", "port": 2222}, "odoo_version": 17}
    )
    assert got == {
        "env": "stage",
        "type": "docker",
        "db_user": "odoo_stage",
        "db_name": "odoo_stage",
        "dir": "/opt/odoo-stage/stage",
        "host": ("erp.example.com", 2222),
        "odoo_version": "17",
    }


def test_endpoint_of_a_native_environment_has_no_directory_and_defaults_the_port():
    got = db_import.endpoint("prod", {"type": "native", "db_user": "u", "db_name": "d", "vps": {"host": "H"}})
    assert (got["dir"], got["db_user"], got["db_name"], got["host"], got["odoo_version"]) == ("", "u", "d", ("h", 22), "")


def test_endpoint_honours_a_custom_remote_path():
    got = db_import.endpoint("prod", {"type": "docker", "remote_path": "/srv/x", "vps": {"host": "h"}})
    assert got["dir"] == "/srv/x/prod"


DOCKER_SRC = {"env": "prod", "type": "docker", "db_user": "odoo_prod", "db_name": "odoo_prod", "dir": "/opt/odoo-prod/prod"}
NATIVE_SRC = {"env": "prod", "type": "native", "db_user": "odoo_prod", "db_name": "odoo_prod", "dir": ""}
DOCKER_DEST = {**DOCKER_SRC, "env": "stage", "db_user": "odoo_stage", "db_name": "odoo_stage", "dir": "/opt/odoo-stage/stage"}
NATIVE_DEST = {**NATIVE_SRC, "env": "stage"}


@pytest.mark.parametrize("source", [DOCKER_SRC, NATIVE_SRC])
def test_export_script_is_valid_bash_inside_braces(source):
    script = db_import.export_script(source, "/var/tmp/rkd-seed-stage")
    assert script.startswith("{\n") and script.endswith("}\n")
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)


@pytest.mark.parametrize("dest", [DOCKER_DEST, NATIVE_DEST])
@pytest.mark.parametrize("source", [None, DOCKER_SRC, NATIVE_SRC])
def test_facts_script_is_valid_bash_inside_braces(dest, source):
    script = db_import.facts_script(dest, source)
    assert script.startswith("{\n") and script.endswith("}\n")
    assert script.rstrip().endswith("exit 0\n}")
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)


@pytest.mark.parametrize("dest", [DOCKER_DEST, NATIVE_DEST])
@pytest.mark.parametrize("source", [None, DOCKER_SRC, NATIVE_SRC])
def test_facts_script_only_reads(dest, source):
    script = db_import.facts_script(dest, source)
    for forbidden in ("compose up", "compose run", "compose stop", "systemctl stop", "rm -rf", "dropdb", "createdb"):
        assert forbidden not in script
    assert "echo done=yes" in script


def test_facts_of_mixed_types_are_built_per_endpoint():
    script = db_import.facts_script(DOCKER_DEST, NATIVE_SRC)
    assert "docker compose exec -T db psql -U odoo_stage" in script
    assert "sudo -n -u postgres psql" in script
    assert "sudo -n du -sk" in script
    assert "/var/lib/postgresql" not in script


def test_names_with_quotes_and_spaces_are_quoted():
    source = {**DOCKER_SRC, "db_name": "my db", "dir": "/opt/my dir/prod"}
    export = db_import.export_script(source, "/var/tmp/a b")
    facts = db_import.facts_script(DOCKER_DEST, source)
    assert "'/var/tmp/a b'" in export
    assert "cd '/opt/my dir/prod'" in export
    assert "'my db'" in export
    assert "'/opt/my dir/prod'" in facts


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [("x\nrkd_import_filestore=yes\n", True), ("rkd_import_filestore=no\n", False), ("nothing\n", None)],
)
def test_parse_filestore(stdout, expected):
    assert db_import.parse_filestore(stdout) is expected


class TestExportRunsForReal:
    def _run(self, tmp_path, *, tar_bytes):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        compose = tmp_path / "compose"
        compose.mkdir()
        (bin_dir / "docker").write_text(
            f"#!/bin/sh\ncase \"$*\" in\n  *pg_dump*) printf PGDMPdata;;\n  *--entrypoint*) printf '{tar_bytes}';;\nesac\n"
        )
        (bin_dir / "docker").chmod(0o755)
        seed_dir = tmp_path / "seed"
        source = {**DOCKER_SRC, "dir": str(compose)}
        result = subprocess.run(
            ["bash", "-s"],
            input=db_import.export_script(source, str(seed_dir)),
            text=True,
            capture_output=True,
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        )
        return result, seed_dir

    def test_the_dump_and_the_filestore_land_private_in_the_seed_dir(self, tmp_path):
        result, seed_dir = self._run(tmp_path, tar_bytes="tarbytes")

        assert result.returncode == 0
        assert db_import.parse_filestore(result.stdout) is True
        assert (seed_dir / "db.dump").read_bytes() == b"PGDMPdata"
        assert (seed_dir / "filestore.tar.gz").read_bytes() == b"tarbytes"
        assert stat.S_IMODE((seed_dir / "db.dump").stat().st_mode) == 0o600
        assert stat.S_IMODE((seed_dir / "filestore.tar.gz").stat().st_mode) == 0o600

    def test_without_a_filestore_there_is_no_tarball(self, tmp_path):
        result, seed_dir = self._run(tmp_path, tar_bytes="")

        assert result.returncode == 0
        assert db_import.parse_filestore(result.stdout) is False
        assert (seed_dir / "db.dump").exists()
        assert not (seed_dir / "filestore.tar.gz").exists()


def test_an_uppercase_sql_extension_is_recognised(tmp_path):
    path = tmp_path / "BACKUP.SQL"
    path.write_text("SELECT 1;")
    assert db_import.inspect_file(path)["format"] == "plain"


def test_the_database_name_is_quoted_inside_the_filestore_test_too():
    script = db_import.export_script({**DOCKER_SRC, "db_name": "my db"}, "/var/tmp/s")
    assert "[ -d '/var/lib/odoo/filestore/my db' ]" in script.replace("'\"'\"'", "'")


@pytest.mark.parametrize(
    ("dest", "source", "digest"),
    [
        (DOCKER_DEST, DOCKER_SRC, "a1abcbd5065e716d"),
        (DOCKER_DEST, NATIVE_SRC, "ece1fee00f0c7758"),
        (NATIVE_DEST, DOCKER_SRC, "2b51e2a587ec5386"),
        (DOCKER_DEST, None, "717273a5cb5b203b"),
        (NATIVE_DEST, None, "7ae0ab3e579ecacd"),
    ],
)
def test_the_facts_script_text_is_pinned(dest, source, digest):
    assert hashlib.sha256(db_import.facts_script(dest, source).encode()).hexdigest()[:16] == digest


@pytest.mark.parametrize(("tar_status", "succeeds"), [(0, True), (1, True), (2, False)])
def test_the_export_tolerates_tar_exit_one_and_fails_from_two(tmp_path, tar_status, succeeds):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    filestore = tmp_path / "filestore"
    (filestore / "odoo_prod").mkdir(parents=True)
    stubs = {
        "sudo": '#!/bin/sh\nshift 2\nexec "$@"\n',
        "pg_dump": "#!/bin/sh\nprintf PGDMPdata\n",
        "tar": f"#!/bin/sh\nprintf tarbytes\nexit {tar_status}\n",
    }
    for name, body in stubs.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    script = db_import.export_script(NATIVE_SRC, str(tmp_path / "seed"))

    result = subprocess.run(
        ["bash", "-s"],
        input=script.replace(db_import.FILESTORE_ROOT, str(filestore)),
        text=True,
        capture_output=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
    )

    assert (result.returncode == 0) is succeeds
    assert (db_import.parse_filestore(result.stdout) is True) is succeeds
