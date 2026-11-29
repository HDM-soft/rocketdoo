"""Tests for core/gitman_config.py: the gitman file readers and the addons_path sync.

sync_odoo_conf_with_gitman() makes the addons_path entries under the gitman
file's `location` match the file: it adds, prunes, and leaves every other entry
where it was. `rkd gitman init` and the GUI run it over a project's live
config/odoo.conf, so the option it edits may be a value spread over several
indented lines (#267).
"""

import configparser

import pytest

from rocketdoo.core.gitman_config import (
    enable_gitman_in_dockerfile,
    gitman_has_scripts,
    gitman_module_paths,
    gitman_repos,
    gitman_ssh_hosts,
    sync_odoo_conf_with_gitman,
)
from rocketdoo.core.odoo_conf import COLLAPSED

ODOO = "/usr/lib/python3/dist-packages/odoo"
EXTERNAL = f"{ODOO}/external_addons"
TWO_SOURCES = (
    "location: external_addons\nsources:\n"
    "  - repo: https://github.com/a/odoo-argentina.git\n    name: odoo-argentina\n"
    "  - repo: https://github.com/a/account-payment.git\n    name: account-payment\n"
)
BOTH = [f"{EXTERNAL}/odoo-argentina", f"{EXTERNAL}/account-payment"]


def _entries(conf):
    parser = configparser.ConfigParser()
    parser.read(conf)
    return [path.strip() for path in parser["options"]["addons_path"].split(",")]


def _project(tmp_path, conf_text, gitman_text=TWO_SOURCES):
    conf = tmp_path / "odoo.conf"
    conf.write_text(conf_text)
    gitman = tmp_path / "gitman.yaml"
    gitman.write_text(gitman_text)
    return conf, gitman


def test_adds_the_gitman_paths_behind_what_is_there(tmp_path):
    conf, gitman = _project(tmp_path, "[options]\naddons_path = /mnt/extra-addons\n")

    action, changes = sync_odoo_conf_with_gitman(conf, gitman)

    assert action == "updated"
    assert changes == [f"+{path}" for path in BOTH]
    assert _entries(conf) == ["/mnt/extra-addons", *BOTH]


def test_a_second_run_is_ok_and_writes_nothing(tmp_path):
    conf, gitman = _project(tmp_path, "[options]\naddons_path = /mnt/extra-addons\n")
    sync_odoo_conf_with_gitman(conf, gitman)
    before = conf.read_bytes()

    assert sync_odoo_conf_with_gitman(conf, gitman) == ("ok", [])
    assert conf.read_bytes() == before


def test_a_source_removed_from_the_file_is_pruned(tmp_path):
    conf, gitman = _project(tmp_path, "[options]\naddons_path = /mnt/extra-addons\n")
    sync_odoo_conf_with_gitman(conf, gitman)
    gitman.write_text(TWO_SOURCES.split("  - repo: https://github.com/a/account-payment.git")[0])

    action, changes = sync_odoo_conf_with_gitman(conf, gitman)

    assert (action, changes) == ("updated", [f"-{EXTERNAL}/account-payment"])
    assert _entries(conf) == ["/mnt/extra-addons", f"{EXTERNAL}/odoo-argentina"]


def test_a_renamed_source_replaces_the_old_path_inside_the_block(tmp_path):
    conf, gitman = _project(tmp_path, f"[options]\naddons_path = /mnt/a,{EXTERNAL}/old,/mnt/last\n", TWO_SOURCES)
    gitman.write_text("location: external_addons\nsources:\n  - repo: https://h/x.git\n    name: new\n")

    action, changes = sync_odoo_conf_with_gitman(conf, gitman)

    assert action == "updated"
    assert sorted(changes) == sorted([f"+{EXTERNAL}/new", f"-{EXTERNAL}/old"])
    assert _entries(conf) == ["/mnt/a", f"{EXTERNAL}/new", "/mnt/last"]


def test_a_foreign_path_between_two_gitman_paths_keeps_its_position(tmp_path):
    conf, gitman = _project(
        tmp_path, f"[options]\naddons_path = {EXTERNAL}/odoo-argentina,/mnt/mine,{EXTERNAL}/account-payment\n"
    )

    assert sync_odoo_conf_with_gitman(conf, gitman) == ("ok", [])
    assert _entries(conf) == [f"{EXTERNAL}/odoo-argentina", "/mnt/mine", f"{EXTERNAL}/account-payment"]


def test_the_managed_root_is_the_one_the_file_declares(tmp_path):
    """An entry under another location is foreign to this file and survives."""
    conf, gitman = _project(
        tmp_path,
        f"[options]\naddons_path = {EXTERNAL}/x\n",
        "location: oca_addons\nsources:\n  - repo: https://h/web.git\n    name: web\n",
    )

    sync_odoo_conf_with_gitman(conf, gitman)

    assert _entries(conf) == [f"{EXTERNAL}/x", f"{ODOO}/oca_addons/web"]


def test_an_absolute_location_skips_and_leaves_the_conf_untouched(tmp_path):
    original = "[options]\naddons_path = /mnt/extra-addons,/mnt/oca/old\n"
    conf, gitman = _project(tmp_path, original, "location: /mnt/oca\nsources:\n  - repo: https://h/web.git\n    name: web\n")

    action, _ = sync_odoo_conf_with_gitman(conf, gitman)

    assert action == "skipped"
    assert conf.read_text() == original


@pytest.mark.parametrize(
    "gitman_text",
    [None, "a: [unclosed", "", "- just\n- a list\n", b"# configuraci\xf3n\nsources: []\n"],
    ids=["absent", "broken-yaml", "empty", "list", "latin-1"],
)
def test_an_unreadable_gitman_file_skips_and_leaves_the_conf_untouched(tmp_path, gitman_text):
    conf, gitman = _project(tmp_path, f"[options]\naddons_path = /mnt/a,{EXTERNAL}/keep\n")
    if gitman_text is None:
        gitman.unlink()
    elif isinstance(gitman_text, bytes):
        gitman.write_bytes(gitman_text)
    else:
        gitman.write_text(gitman_text)
    before = conf.read_bytes()

    action, _ = sync_odoo_conf_with_gitman(conf, gitman)

    assert action == "skipped"
    assert conf.read_bytes() == before


def test_a_file_with_no_sources_prunes_the_whole_block(tmp_path):
    conf, gitman = _project(
        tmp_path,
        f"[options]\naddons_path = /mnt/a,{EXTERNAL}/one,{EXTERNAL}/two\n",
        "location: external_addons\nsources: []\n",
    )

    action, changes = sync_odoo_conf_with_gitman(conf, gitman)

    assert (action, changes) == ("updated", [f"-{EXTERNAL}/one", f"-{EXTERNAL}/two"])
    assert _entries(conf) == ["/mnt/a"]


def test_a_multi_line_addons_path_keeps_every_entry(tmp_path):
    conf, gitman = _project(tmp_path, "[options]\naddons_path = /mnt/a,\n              /mnt/b\ndb_host = db\n")

    sync_odoo_conf_with_gitman(conf, gitman)

    assert _entries(conf) == ["/mnt/a", "/mnt/b", *BOTH]
    assert "db_host = db" in conf.read_text()


def test_another_option_sharing_the_prefix_is_not_the_addons_path(tmp_path):
    conf, gitman = _project(tmp_path, "[options]\naddons_path_backup = /mnt/old\naddons_path = /mnt/extra-addons\n")

    sync_odoo_conf_with_gitman(conf, gitman)

    assert "addons_path_backup = /mnt/old\n" in conf.read_text()
    assert _entries(conf) == ["/mnt/extra-addons", *BOTH]


def test_adds_the_option_when_absent(tmp_path):
    conf, gitman = _project(tmp_path, "[options]\ndb_host = db\n")

    sync_odoo_conf_with_gitman(conf, gitman)

    assert _entries(conf) == BOTH


def test_keeps_crlf_line_endings(tmp_path):
    conf, gitman = _project(tmp_path, "")
    conf.write_bytes(b"[options]\r\naddons_path = /mnt/a\r\ndb_host = db\r\n")
    gitman.write_text("location: external_addons\nsources:\n  - repo: https://h/x.git\n    name: odoo-argentina\n")

    sync_odoo_conf_with_gitman(conf, gitman)

    assert conf.read_bytes() == (
        b"[options]\r\n"
        b"addons_path = /mnt/a,/usr/lib/python3/dist-packages/odoo/external_addons/odoo-argentina\r\n"
        b"db_host = db\r\n"
    )


def test_a_missing_conf_is_reported_and_not_created(tmp_path):
    gitman = tmp_path / "gitman.yaml"
    gitman.write_text(TWO_SOURCES)

    assert sync_odoo_conf_with_gitman(tmp_path / "odoo.conf", gitman) == ("missing", [])
    assert not (tmp_path / "odoo.conf").exists()


def test_a_name_that_cannot_be_listed_is_dropped(tmp_path):
    conf, gitman = _project(
        tmp_path,
        "[options]\naddons_path = /mnt/a\n",
        'location: external_addons\nsources:\n  - repo: x\n    name: "a,b"\n',
    )

    assert sync_odoo_conf_with_gitman(conf, gitman) == ("ok", [])
    assert _entries(conf) == ["/mnt/a"]


@pytest.mark.parametrize("name", ["/", "../web", "/opt/oca/web", "a/b", ".."])
def test_a_source_outside_the_root_is_dropped_and_never_listed(tmp_path, name):
    conf, gitman = _project(
        tmp_path,
        "[options]\naddons_path = /mnt/a\n",
        f'location: external_addons\nsources:\n  - repo: x\n    name: "{name}"\n',
    )

    assert sync_odoo_conf_with_gitman(conf, gitman) == ("ok", [])
    assert _entries(conf) == ["/mnt/a"]


def test_a_deeper_path_under_a_source_is_not_managed_and_survives(tmp_path):
    deep = f"{EXTERNAL}/web/odoo/addons"
    conf, gitman = _project(
        tmp_path,
        f"[options]\naddons_path = /mnt/extra-addons,{deep}\n",
        "location: external_addons\nsources:\n  - repo: https://h/web.git\n    name: web\n",
    )

    sync_odoo_conf_with_gitman(conf, gitman)

    assert _entries(conf) == ["/mnt/extra-addons", deep, f"{EXTERNAL}/web"]


@pytest.mark.parametrize("location", ["extra-addons", "/mnt", "/mnt/extra-addons"])
def test_a_location_over_the_project_addons_root_skips(tmp_path, location):
    original = f"[options]\naddons_path = {ODOO}/extra-addons,{ODOO}/extra-addons/oca,{ODOO}/enterprise\n"
    conf, gitman = _project(
        tmp_path, original, f"location: {location}\nsources:\n  - repo: https://h/web.git\n    name: web\n"
    )

    action, _ = sync_odoo_conf_with_gitman(conf, gitman)

    assert action == "skipped"
    assert conf.read_text() == original


def test_an_unreadable_conf_is_failed_not_raised(tmp_path):
    conf, gitman = _project(tmp_path, "[options]\naddons_path = /mnt/a\n")
    conf.write_bytes(b"[options]\naddons_path = \xff\xfe\n")

    action, changes = sync_odoo_conf_with_gitman(conf, gitman)

    assert action == "failed"
    assert changes


def test_two_sources_with_the_same_name_make_one_entry(tmp_path):
    conf, gitman = _project(
        tmp_path,
        "[options]\naddons_path = /mnt/a\n",
        "location: external_addons\nsources:\n  - repo: https://h/a.git\n    name: dup\n  - repo: https://h/b.git\n    name: dup\n",
    )

    sync_odoo_conf_with_gitman(conf, gitman)

    assert _entries(conf) == ["/mnt/a", f"{EXTERNAL}/dup"]


def test_a_sibling_sharing_the_prefix_is_not_managed(tmp_path):
    conf, gitman = _project(
        tmp_path, f"[options]\naddons_path = {EXTERNAL}-private/x\n", "location: external_addons\nsources: []\n"
    )

    assert sync_odoo_conf_with_gitman(conf, gitman) == ("ok", [])
    assert _entries(conf) == [f"{EXTERNAL}-private/x"]


def test_an_option_layout_change_alone_reports_collapsed(tmp_path):
    conf, gitman = _project(
        tmp_path, f"[options]\naddons_path = /mnt/a,\n    {EXTERNAL}/odoo-argentina,{EXTERNAL}/account-payment\n"
    )

    assert sync_odoo_conf_with_gitman(conf, gitman) == ("updated", [COLLAPSED])


@pytest.mark.parametrize("location", [".", "/", "..", "../..", ODOO, "/usr/lib/python3", "/usr"])
def test_a_location_that_would_swallow_odoos_own_directories_skips(tmp_path, location):
    """Without the guard the prune would empty the addons_path."""
    original = f"[options]\naddons_path = /mnt/extra-addons,{ODOO}/addons\n"
    conf, gitman = _project(tmp_path, original, f"location: {location}\nsources: []\n")

    action, _ = sync_odoo_conf_with_gitman(conf, gitman)

    assert action == "skipped"
    assert conf.read_text() == original


def test_an_unwritable_conf_is_reported_as_failed(tmp_path, monkeypatch):
    conf, gitman = _project(tmp_path, "[options]\naddons_path = /mnt/a\n")

    def refuse(*args):
        raise PermissionError("read-only")

    monkeypatch.setattr("rocketdoo.core.gitman_config.write_addons_path", refuse)

    assert sync_odoo_conf_with_gitman(conf, gitman) == ("failed", ["read-only"])


def _gitman(tmp_path, text):
    path = tmp_path / "gitman.yml"
    path.write_text(text)
    return path


def test_module_paths_use_the_declared_location_and_derive_a_missing_name(tmp_path):
    path = _gitman(
        tmp_path,
        "location: external_addons\nsources:\n"
        "  - repo: https://github.com/a/one.git\n    name: first\n"
        "  - repo: https://github.com/OCA/web.git\n",
    )
    assert gitman_module_paths(path, "/opt/g") == ["/opt/g/external_addons/first", "/opt/g/external_addons/web"]


def test_module_paths_fall_back_to_the_gitman_1_4_default_location(tmp_path):
    path = _gitman(tmp_path, "sources:\n  - repo: https://github.com/a/one.git\n    name: first\n")
    assert gitman_module_paths(path, "/opt/g") == ["/opt/g/gitman_sources/first"]


def test_module_paths_drop_a_name_that_would_break_the_comma_separated_line(tmp_path):
    path = _gitman(
        tmp_path,
        'sources:\n  - repo: x\n    name: "a,b"\n  - repo: x\n    name: "a\\nb"\n  - repo: https://h/ok.git\n',
    )
    assert gitman_module_paths(path, "/opt/g") == ["/opt/g/gitman_sources/ok"]


def test_an_absent_broken_or_sourceless_file_gives_nothing(tmp_path):
    assert gitman_module_paths(tmp_path / "nope.yml", "/opt/g") == []
    assert gitman_module_paths(_gitman(tmp_path, "a: [unclosed"), "/opt/g") == []
    assert gitman_module_paths(_gitman(tmp_path, "location: x\n"), "/opt/g") == []
    assert gitman_module_paths(_gitman(tmp_path, "- just\n- a list\n"), "/opt/g") == []


def test_repos_lists_every_declared_url(tmp_path):
    path = _gitman(tmp_path, "sources:\n  - repo: https://h/a.git\n  - name: no-repo\n")
    assert gitman_repos(path) == ["https://h/a.git"]


def test_a_name_is_inferred_as_gitman_does_before_the_first_dot(tmp_path):
    path = _gitman(tmp_path, "sources:\n  - repo: https://h/org/addons.v2.git\n")
    assert gitman_module_paths(path, "/opt/g") == ["/opt/g/gitman_sources/addons"]


def test_a_latin_1_file_gives_nothing_instead_of_raising(tmp_path):
    path = tmp_path / "gitman.yml"
    path.write_bytes("# configuraci\xf3n\nsources: []\n".encode("latin-1"))
    assert gitman_module_paths(path, "/opt/g") == []


def test_an_absolute_or_dotted_location_does_not_produce_a_false_path(tmp_path):
    src = "sources:\n  - repo: https://h/a.git\n    name: a\n"
    assert gitman_module_paths(_gitman(tmp_path, "location: /mnt/oca\n" + src), "/opt/g") == ["/mnt/oca/a"]
    assert gitman_module_paths(_gitman(tmp_path, "location: ./x\n" + src), "/opt/g") == ["/opt/g/x/a"]
    assert gitman_module_paths(_gitman(tmp_path, "location: ''\n" + src), "/opt/g") == ["/opt/g/gitman_sources/a"]


def test_scripts_and_ssh_hosts_are_read_from_the_sources(tmp_path):
    path = _gitman(
        tmp_path,
        "sources:\n  - repo: git@gitlab.com:g/a.git\n    scripts: [sh x]\n"
        "  - repo: ssh://git@git.corp.io:2222/g/b.git\n  - repo: https://github.com/o/c.git\n",
    )
    assert gitman_has_scripts(path) is True
    assert gitman_ssh_hosts(path) == ["gitlab.com", "git.corp.io"]
    assert gitman_has_scripts(_gitman(tmp_path, "sources:\n  - repo: https://h/a.git\n")) is False


OLD_DOCKERFILE = (
    "FROM odoo:18.0\n"
    "#COPY ./gitman.yaml /usr/lib/python3/dist-packages/odoo/\n"
    "RUN apt-get update\n"
    "#RUN gitman install -r /usr/lib/python3/dist-packages/odoo/\n"
    "USER odoo\n"
)
COPY_LINE = "COPY ./gitman.yaml /usr/lib/python3/dist-packages/odoo/"
RUN_LINE = "RUN gitman install -r /usr/lib/python3/dist-packages/odoo/"


class TestDockerfile:
    def _write(self, tmp_path, text):
        path = tmp_path / "Dockerfile"
        path.write_text(text)
        return path

    def test_commented_lines_are_activated_and_nothing_else_changes(self, tmp_path):
        path = self._write(tmp_path, OLD_DOCKERFILE)

        assert enable_gitman_in_dockerfile(path) == "patched"

        assert path.read_text() == OLD_DOCKERFILE.replace(f"#{COPY_LINE}", COPY_LINE).replace(f"#{RUN_LINE}", RUN_LINE)

    def test_the_current_template_and_a_patched_file_are_ok_and_untouched(self, tmp_path):
        new = "FROM odoo:18.0\nCOPY ./install_dependencies.sh gitman.yam[l] /odoo/\nRUN gitman install -r /odoo/\n"
        path = self._write(tmp_path, new)
        assert enable_gitman_in_dockerfile(path) == "ok"
        assert path.read_text() == new

        path = self._write(tmp_path, OLD_DOCKERFILE)
        enable_gitman_in_dockerfile(path)
        patched = path.read_text()
        assert enable_gitman_in_dockerfile(path) == "ok"
        assert path.read_text() == patched

    def test_crlf_line_endings_survive_the_patch(self, tmp_path):
        crlf = OLD_DOCKERFILE.replace("\n", "\r\n")
        path = tmp_path / "Dockerfile"
        path.write_bytes(crlf.encode())

        assert enable_gitman_in_dockerfile(path) == "patched"

        expected = crlf.replace(f"#{COPY_LINE}", COPY_LINE).replace(f"#{RUN_LINE}", RUN_LINE)
        assert path.read_bytes() == expected.encode()

    def test_a_dockerfile_without_the_lines_is_manual_and_untouched(self, tmp_path):
        path = self._write(tmp_path, "FROM odoo:18.0\nUSER odoo\n")

        assert enable_gitman_in_dockerfile(path) == "manual"
        assert path.read_text() == "FROM odoo:18.0\nUSER odoo\n"

    def test_a_missing_dockerfile_is_manual_without_raising(self, tmp_path):
        assert enable_gitman_in_dockerfile(tmp_path / "Dockerfile") == "manual"

    def test_one_active_and_one_commented_line_ends_with_both_active(self, tmp_path):
        path = self._write(tmp_path, f"FROM odoo:18.0\n{COPY_LINE}\n#{RUN_LINE}\n")

        assert enable_gitman_in_dockerfile(path) == "patched"
        assert path.read_text() == f"FROM odoo:18.0\n{COPY_LINE}\n{RUN_LINE}\n"
