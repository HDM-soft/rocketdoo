"""Unit tests for core/ssh_manager.py.

`check_sshpass` and the `${VAR}` resolution were duplicated between the module
deployer (core/deploy/vps.py) and the instance deployer
(core/instance/ssh_utils.py) before #137, with slightly different behaviour on
an unset variable. These pin down the consolidated version.
"""

from pathlib import Path

import pytest

from rocketdoo.core import ssh_manager


class TestListPrivateKeys:
    def test_lists_private_keys_only(self, tmp_path):
        (tmp_path / "id_ed25519").write_text("private")
        (tmp_path / "id_ed25519.pub").write_text("public")
        (tmp_path / "id_rsa").write_text("private")
        assert sorted(ssh_manager.list_private_keys(tmp_path)) == ["id_ed25519", "id_rsa"]

    def test_ignores_subdirectories(self, tmp_path):
        (tmp_path / "id_rsa").write_text("private")
        (tmp_path / "control").mkdir()
        assert ssh_manager.list_private_keys(tmp_path) == ["id_rsa"]

    def test_missing_directory_returns_empty(self, tmp_path):
        assert ssh_manager.list_private_keys(tmp_path / "nope") == []

    def test_empty_directory_returns_empty(self, tmp_path):
        assert ssh_manager.list_private_keys(tmp_path) == []

    def test_openssh_own_files_are_not_offered(self, tmp_path):
        """A key picker that offers `config` produces a config that fails at deploy time (#318)."""
        for name in ("config", "known_hosts", "authorized_keys", "environment", "rc"):
            (tmp_path / name).write_text("not a key")
        (tmp_path / "id_rsa").write_text("private")

        assert ssh_manager.list_private_keys(tmp_path) == ["id_rsa"]

    def test_their_backups_go_with_them(self, tmp_path):
        # Matched on the name up to the first dot: ssh-keygen and editors leave
        # these behind, and none of them is a key either.
        for name in ("known_hosts.old", "config.bak.20261118-111526", "known_hosts.tmp"):
            (tmp_path / name).write_text("not a key")
        (tmp_path / "deploy_key").write_text("private")

        assert ssh_manager.list_private_keys(tmp_path) == ["deploy_key"]

    def test_putty_keys_and_dotfiles_are_not_offered(self, tmp_path):
        # .ppk is PuTTY's format and `ssh -i` does not read it, so offering it
        # produces a config that fails at deploy time. A dotfile has an empty
        # stem, which no reserved name would ever match.
        for name in (".DS_Store", ".bash_history", "putty.ppk", "id_rsa.pub"):
            (tmp_path / name).write_text("not usable")
        (tmp_path / "id_ed25519").write_text("private")

        assert ssh_manager.list_private_keys(tmp_path) == ["id_ed25519"]

    def test_the_match_ignores_case(self, tmp_path):
        # On a case-insensitive filesystem `Config` is OpenSSH's own file.
        for name in ("Config", "Known_Hosts", "AUTHORIZED_KEYS"):
            (tmp_path / name).write_text("not a key")
        (tmp_path / "deploy_key").write_text("private")

        assert ssh_manager.list_private_keys(tmp_path) == ["deploy_key"]

    def test_openssh_second_generation_files_are_not_offered(self, tmp_path):
        for name in ("authorized_keys2", "known_hosts2", "allowed_signers"):
            (tmp_path / name).write_text("not a key")
        (tmp_path / "id_rsa").write_text("private")

        assert ssh_manager.list_private_keys(tmp_path) == ["id_rsa"]

    def test_a_key_whose_name_merely_starts_like_one_is_kept(self, tmp_path):
        # The match is on the whole segment, not a prefix: these are real keys.
        for name in ("configuracion", "known_hosts_backup_key", "rc2"):
            (tmp_path / name).write_text("private")

        assert sorted(ssh_manager.list_private_keys(tmp_path)) == ["configuracion", "known_hosts_backup_key", "rc2"]


class TestEnvRefName:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("${VPS_PASSWORD}", "VPS_PASSWORD"),
            ("${INSTANCE_STAGE_PASSWORD}", "INSTANCE_STAGE_PASSWORD"),
            ("plain-password", None),
            ("", None),
            ("${unclosed", None),
            ("unopened}", None),
            ("${a}secret${b}", None),
            ("${not a name}", None),
            (None, None),
        ],
    )
    def test_detects_a_reference(self, value, expected):
        assert ssh_manager.env_ref_name(value) == expected


class TestResolveEnvRef:
    def test_resolves_a_set_variable(self, monkeypatch):
        monkeypatch.setenv("RKD_TEST_SECRET", "s3cr3t")
        assert ssh_manager.resolve_env_ref("${RKD_TEST_SECRET}") == "s3cr3t"

    def test_unset_variable_resolves_to_empty(self, monkeypatch):
        """Empty, not None: callers fall back to prompting on a falsy value."""
        monkeypatch.delenv("RKD_TEST_MISSING", raising=False)
        assert ssh_manager.resolve_env_ref("${RKD_TEST_MISSING}") == ""

    def test_a_literal_password_is_untouched(self):
        assert ssh_manager.resolve_env_ref("plain-password") == "plain-password"

    def test_does_not_resolve_a_partial_reference(self):
        assert ssh_manager.resolve_env_ref("prefix-${VAR}") == "prefix-${VAR}"


class TestSshpassWrap:
    def test_password_moves_to_env_not_argv(self):
        argv, env = ssh_manager.sshpass_wrap("secret", ["ssh", "host"])
        assert argv == ["sshpass", "-e", "ssh", "host"]
        assert env["SSHPASS"] == "secret"
        assert "secret" not in argv

    def test_none_password_returns_argv_untouched(self):
        argv, env = ssh_manager.sshpass_wrap(None, ["ssh", "host"])
        assert argv == ["ssh", "host"]
        assert env is None

    def test_empty_password_returns_argv_untouched(self):
        argv, env = ssh_manager.sshpass_wrap("", ["ssh", "host"])
        assert argv == ["ssh", "host"]
        assert env is None

    def test_special_characters_are_preserved_in_env_only(self):
        password = "p'a;s$(w)ord"
        argv, env = ssh_manager.sshpass_wrap(password, ["ssh", "host"])
        assert env["SSHPASS"] == password
        assert all(password not in item for item in argv)

    def test_does_not_mutate_the_input_list(self):
        original = ["ssh", "host"]
        ssh_manager.sshpass_wrap("secret", original)
        assert original == ["ssh", "host"]

    def test_env_inherits_the_parent_environment(self, monkeypatch):
        monkeypatch.setenv("PATH", "/usr/bin")
        _, env = ssh_manager.sshpass_wrap("secret", ["ssh", "host"])
        assert env["PATH"] == "/usr/bin"


class TestCheckSshpass:
    def test_true_when_present(self, monkeypatch):
        monkeypatch.setattr(ssh_manager.shutil, "which", lambda name: "/usr/bin/sshpass")
        assert ssh_manager.check_sshpass() is True

    def test_false_when_absent(self, monkeypatch):
        monkeypatch.setattr(ssh_manager.shutil, "which", lambda name: None)
        assert ssh_manager.check_sshpass() is False


class TestBuildContext:
    def test_copies_the_key_into_dot_ssh(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        (home / ".ssh").mkdir(parents=True)
        (home / ".ssh" / "id_ed25519").write_text("KEY")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

        project = tmp_path / "project"
        project.mkdir()
        dst = ssh_manager.copy_key_to_build_context("id_ed25519", project)

        assert dst == project / ".ssh" / "id_ed25519"
        assert dst.read_text() == "KEY"

    def test_uncomments_the_ssh_lines_of_the_dockerfile(self, tmp_path):
        dockerfile = tmp_path / "Dockerfile"
        dockerfile.write_text(
            "FROM odoo:17.0\n#RUN mkdir -p /root/.ssh\n#COPY ./.ssh/rsa /root/.ssh/id_rsa\n#RUN chmod 700 /root/.ssh/id_rsa\n"
        )
        ssh_manager.inject_ssh_into_dockerfile(dockerfile, "id_ed25519")

        content = dockerfile.read_text()
        assert "RUN mkdir -p /root/.ssh" in content
        assert "#RUN mkdir -p /root/.ssh" not in content
        assert "COPY ./.ssh/id_ed25519 /root/.ssh/id_ed25519" in content


class TestResolveKeyPath:
    """A configured `ssh_key` that names a key in ~/.ssh/ instead of pointing at it.

    Every rkd wizard lists ~/.ssh/ by name, so the name is what the user types
    back. `expanduser()` alone left it relative to the current directory and the
    deploy died with "SSH key not found" for a key that was there all along (#314).
    """

    @pytest.fixture(autouse=True)
    def fake_home(self, monkeypatch, tmp_path):
        # HOME is what both Path.home() and expanduser() read, so one knob
        # covers the helper however it is written.
        monkeypatch.setenv("HOME", str(tmp_path))

    def test_bare_name_resolves_under_ssh_dir(self, tmp_path):
        assert ssh_manager.resolve_key_path("hdmsoft") == str(tmp_path / ".ssh" / "hdmsoft")

    def test_tilde_path_is_expanded(self, tmp_path):
        assert ssh_manager.resolve_key_path("~/.ssh/hdmsoft") == str(tmp_path / ".ssh" / "hdmsoft")

    def test_absolute_path_is_left_alone(self):
        assert ssh_manager.resolve_key_path("/etc/keys/deploy") == "/etc/keys/deploy"

    def test_relative_path_with_separator_is_left_alone(self):
        assert ssh_manager.resolve_key_path("keys/deploy") == "keys/deploy"

    def test_empty_value_stays_empty(self):
        # Not "~/.ssh/": no key configured must not resolve to the directory itself.
        assert ssh_manager.resolve_key_path("") == ""
