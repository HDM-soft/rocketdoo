"""Unit tests for core/deploy/config_manager.py.

deploy.yaml decides where modules get shipped, so validation gaps here surface
as a deployment against the wrong host or with half a connection block.
"""

import pytest
import yaml

from rocketdoo.core.deploy.config_manager import DeployConfigManager, with_target, without_target


@pytest.fixture
def manager(tmp_path) -> DeployConfigManager:
    return DeployConfigManager(tmp_path)


VPS_TARGET = {
    "type": "vps",
    "deployment_type": "docker",
    "connection": {"host": "vps.example.com", "user": "odoo", "port": 22},
}
ODOO_SH_TARGET = {
    "type": "odoo-sh",
    "odoo_sh": {"project_id": "abc123", "branch": "production"},
}


class TestPaths:
    def test_config_lives_under_dot_rkd(self, manager, tmp_path):
        assert manager.config_path == tmp_path / ".rkd" / "deploy.yaml"

    def test_config_exists_is_false_before_saving(self, manager):
        assert manager.config_exists() is False


class TestLoadSave:
    def test_save_creates_the_directory(self, manager):
        manager.save({"targets": {}})
        assert manager.config_exists()

    def test_roundtrip_preserves_content(self, manager):
        config = manager.get_default_config()
        config["targets"]["production"] = VPS_TARGET
        manager.save(config)
        assert manager.load() == config

    def test_save_writes_readable_yaml(self, manager):
        manager.save({"targets": {"prod": VPS_TARGET}})
        assert yaml.safe_load(manager.config_path.read_text())["targets"]["prod"]["type"] == "vps"

    def test_load_without_a_file_raises(self, manager):
        with pytest.raises(FileNotFoundError):
            manager.load()

    def test_load_of_an_empty_file_returns_empty_dict(self, manager):
        manager.config_dir.mkdir(parents=True)
        manager.config_path.write_text("")
        assert manager.load() == {}

    def test_load_of_broken_yaml_raises_valueerror(self, manager):
        manager.config_dir.mkdir(parents=True)
        manager.config_path.write_text("targets: [unclosed\n")
        with pytest.raises(ValueError, match="Error loading configuration"):
            manager.load()


class TestValidate:
    def test_default_config_has_no_targets_yet(self, manager):
        """A fresh default config is incomplete on purpose: no target set up."""
        errors = manager.validate(manager.get_default_config())
        assert any("target" in e.lower() for e in errors)

    def test_a_complete_vps_config_validates(self, manager):
        config = manager.get_default_config()
        config["targets"]["production"] = VPS_TARGET
        assert manager.validate(config) == []

    def test_a_complete_odoo_sh_config_validates(self, manager):
        config = manager.get_default_config()
        config["targets"]["staging"] = ODOO_SH_TARGET
        assert manager.validate(config) == []

    @pytest.mark.parametrize("section", ["modules", "targets"])
    def test_missing_top_level_section_is_reported(self, manager, section):
        config = manager.get_default_config()
        config["targets"]["production"] = VPS_TARGET
        del config[section]
        assert any(section in e for e in manager.validate(config))

    def test_target_without_a_type_is_reported(self, manager):
        config = manager.get_default_config()
        config["targets"]["mystery"] = {"connection": {"host": "h", "user": "u"}}
        assert any("type" in e for e in manager.validate(config))

    @pytest.mark.parametrize("field", ["host", "user"])
    def test_vps_missing_connection_field_is_reported(self, manager, field):
        target = {**VPS_TARGET, "connection": dict(VPS_TARGET["connection"])}
        del target["connection"][field]
        config = manager.get_default_config()
        config["targets"]["production"] = target
        assert any(f"connection.{field}" in e for e in manager.validate(config))

    def test_vps_without_a_connection_section_is_reported(self, manager):
        target = {k: v for k, v in VPS_TARGET.items() if k != "connection"}
        config = manager.get_default_config()
        config["targets"]["production"] = target
        assert any("connection" in e for e in manager.validate(config))

    def test_vps_without_deployment_type_is_reported(self, manager):
        target = {k: v for k, v in VPS_TARGET.items() if k != "deployment_type"}
        config = manager.get_default_config()
        config["targets"]["production"] = target
        assert any("deployment_type" in e for e in manager.validate(config))

    @pytest.mark.parametrize("field", ["project_id", "branch"])
    def test_odoo_sh_missing_field_is_reported(self, manager, field):
        target = {"type": "odoo-sh", "odoo_sh": dict(ODOO_SH_TARGET["odoo_sh"])}
        del target["odoo_sh"][field]
        config = manager.get_default_config()
        config["targets"]["staging"] = target
        assert any(f"odoo_sh.{field}" in e for e in manager.validate(config))

    def test_errors_name_the_offending_target(self, manager):
        config = manager.get_default_config()
        config["targets"]["staging"] = {"type": "vps"}
        assert all("staging" in e for e in manager.validate(config))


class TestTargets:
    @pytest.fixture
    def configured(self, manager):
        config = manager.get_default_config()
        config["targets"]["production"] = VPS_TARGET
        manager.save(config)
        return manager

    def test_add_target_persists(self, configured):
        configured.add_target("staging", ODOO_SH_TARGET)
        assert configured.get_target("staging") == ODOO_SH_TARGET

    def test_list_targets(self, configured):
        configured.add_target("staging", ODOO_SH_TARGET)
        assert sorted(configured.list_targets()) == ["production", "staging"]

    def test_get_unknown_target_returns_none(self, configured):
        assert configured.get_target("ghost") is None

    def test_remove_target_persists(self, configured):
        configured.add_target("staging", ODOO_SH_TARGET)
        configured.remove_target("production")
        assert configured.list_targets() == ["staging"]

    def test_add_keeps_existing_target_and_sections(self, configured):
        before = configured.load()
        configured.add_target("stage", VPS_TARGET)
        after = configured.load()
        assert after["targets"]["production"] == before["targets"]["production"]
        assert {k: v for k, v in after.items() if k != "targets"} == {k: v for k, v in before.items() if k != "targets"}

    def test_add_duplicate_fails_and_leaves_file(self, configured):
        before = configured.load()
        with pytest.raises(ValueError, match="already exists"):
            configured.add_target("production", ODOO_SH_TARGET)
        assert configured.load() == before

    def test_add_with_replace_overwrites(self, configured):
        configured.add_target("production", ODOO_SH_TARGET, replace=True)
        assert configured.get_target("production") == ODOO_SH_TARGET

    def test_add_without_file_creates_defaults(self, manager):
        manager.add_target("production", VPS_TARGET)
        assert manager.load()["backup"] == manager.get_default_config()["backup"]
        assert manager.list_targets() == ["production"]

    def test_remove_deletes_own_secret_only(self, configured):
        configured.add_target("stage", VPS_TARGET)
        secrets = configured.config_dir / "secrets"
        secrets.mkdir()
        (secrets / "vps_stage.env").write_text("x")
        (secrets / "vps_production.env").write_text("x")
        assert configured.remove_target("stage") is True
        assert not (secrets / "vps_stage.env").exists()
        assert (secrets / "vps_production.env").exists()

    def test_remove_without_secret_returns_false(self, configured):
        configured.add_target("stage", VPS_TARGET)
        assert configured.remove_target("stage") is False

    def test_remove_without_file_raises(self, manager):
        with pytest.raises(FileNotFoundError):
            manager.remove_target("x")

    def test_removing_an_unknown_target_raises(self, configured):
        with pytest.raises(ValueError, match="not found"):
            configured.remove_target("ghost")


class TestTargetFunctions:
    CONFIG = {"modules": {}, "backup": {"enabled": True}, "targets": {"production": VPS_TARGET}}

    def test_with_target_does_not_mutate_input(self):
        import copy

        original = copy.deepcopy(self.CONFIG)
        result = with_target(self.CONFIG, "stage", VPS_TARGET)
        assert self.CONFIG == original
        assert set(result["targets"]) == {"production", "stage"}

    @pytest.mark.parametrize("name", ["", "../x", "a b", "a/b", "x\n"])
    def test_invalid_names_rejected(self, name):
        with pytest.raises(ValueError, match="Invalid target name"):
            with_target(self.CONFIG, name, VPS_TARGET)

    def test_invalid_target_rejected(self):
        with pytest.raises(ValueError, match="connection"):
            with_target(self.CONFIG, "stage", {"type": "vps"})

    def test_invalid_sibling_does_not_block(self):
        config = {"targets": {"bad": {"type": "vps"}}}
        assert "stage" in with_target(config, "stage", VPS_TARGET)["targets"]

    def test_none_targets_tolerated(self):
        assert list(with_target({"targets": None}, "stage", VPS_TARGET)["targets"]) == ["stage"]

    def test_without_target_keeps_others(self):
        config = with_target(self.CONFIG, "stage", VPS_TARGET)
        assert list(without_target(config, "stage")["targets"]) == ["production"]

    def test_without_unknown_target_fails(self):
        with pytest.raises(ValueError, match="not found"):
            without_target(self.CONFIG, "ghost")

    def test_without_last_target_names_force(self):
        with pytest.raises(ValueError, match="deploy init --force"):
            without_target(self.CONFIG, "production")


class TestTemplates:
    @pytest.mark.parametrize("name", ["basic", "advanced"])
    def test_templates_produce_a_valid_config(self, manager, name):
        manager.create_from_template(name)
        assert manager.validate(manager.load()) == []

    def test_unknown_template_falls_back_to_basic(self, manager):
        manager.create_from_template("does-not-exist")
        assert manager.validate(manager.load()) == []


class TestValidateExitCode:
    """`rkd deploy validate` is only a gate if a broken module fails the shell.

    It used to print "Validation failed with errors" and still exit 0, so any
    CI step or pre-commit hook calling it passed regardless of what it found.
    """

    def _run(self, project_root):
        from click.testing import CliRunner

        from rocketdoo.deploy_cli import validate_modules

        return CliRunner().invoke(validate_modules, [], obj={}, catch_exceptions=False)

    def test_a_broken_manifest_exits_nonzero(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        broken = tmp_path / "addons" / "broken"
        broken.mkdir(parents=True)
        (broken / "__init__.py").write_text("")
        (broken / "__manifest__.py").write_text('{ "name": "broken", "depends": ["base"],')

        result = self._run(tmp_path)

        assert result.exit_code == 1
        assert "Validation failed with errors" in result.output

    def test_healthy_modules_exit_zero(self, addons_tree, monkeypatch):
        monkeypatch.chdir(addons_tree.parent)

        result = self._run(addons_tree.parent)

        assert result.exit_code == 0

    def test_no_modules_exits_zero(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "addons").mkdir()

        result = self._run(tmp_path)

        assert result.exit_code == 0


class TestConfiguredKeyReachesTheDeployer:
    """What the wizard writes under `ssh_key` has to work when the deploy reads it.

    `rkd deploy init` took the key as free text while `rkd init` and
    `rkd instance init` list ~/.ssh/ by name, so a bare name was the natural
    thing to type — and the deployer then read it as a path relative to the
    current directory (#314).
    """

    @staticmethod
    def _deployer(tmp_path, ssh_key):
        from rocketdoo.core.deploy.vps import VPSDeployer

        target = {
            "type": "vps",
            "deployment_type": "docker",
            "connection": {"host": "vps.example.com", "user": "root", "port": 22, "ssh_key": ssh_key},
            "docker": {"container_name": "odoo", "addons_mount": "/mnt/extra-addons"},
        }
        return VPSDeployer("production", target, tmp_path)

    @pytest.fixture
    def home_with_key(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        (home / ".ssh").mkdir(parents=True)
        (home / ".ssh" / "hdmsoft").write_text("private")
        monkeypatch.setenv("HOME", str(home))
        return home

    @pytest.mark.parametrize("configured", ["hdmsoft", "~/.ssh/hdmsoft"])
    def test_name_and_tilde_path_both_validate(self, configured, home_with_key, tmp_path):
        deployer = self._deployer(tmp_path, configured)

        assert deployer.validate_config() == []
        assert deployer.ssh_key == str(home_with_key / ".ssh" / "hdmsoft")

    def test_missing_key_still_reported(self, home_with_key, tmp_path):
        deployer = self._deployer(tmp_path, "not-there")

        errors = deployer.validate_config()

        assert len(errors) == 1
        assert "SSH key not found" in errors[0]
        # The message names the resolved path, not the bare word that was typed.
        assert str(home_with_key / ".ssh" / "not-there") in errors[0]

    def test_ssh_command_gets_the_absolute_path(self, home_with_key, tmp_path, monkeypatch):
        from rocketdoo.core.deploy import vps

        deployer = self._deployer(tmp_path, "hdmsoft")
        calls = []
        monkeypatch.setattr(
            vps.subprocess,
            "run",
            lambda *a, **k: calls.append(a) or type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
        )

        deployer._run_ssh_command("echo hi")

        argv = calls[0][0]
        assert argv[argv.index("-i") + 1] == str(home_with_key / ".ssh" / "hdmsoft")

    def test_wizard_writes_a_path_not_a_name(self, monkeypatch):
        from rocketdoo.core.deploy import config_manager as cm

        monkeypatch.setattr(cm, "list_private_keys", lambda: ["hdmsoft", "id_rsa"])
        monkeypatch.setattr(cm.questionary, "select", lambda *a, **k: type("Q", (), {"ask": lambda self: "hdmsoft"})())

        assert cm.DeployConfigManager._ask_ssh_key() == "~/.ssh/hdmsoft"


class TestWizard:
    @staticmethod
    def _answers(monkeypatch, cm, prompts=(), confirms=()):
        prompts, confirms = iter(prompts), iter(confirms)
        monkeypatch.setattr(cm.Prompt, "ask", lambda *a, **k: next(prompts))
        monkeypatch.setattr(cm.Confirm, "ask", lambda *a, **k: next(confirms))

    def test_default_name_is_the_first_free(self, monkeypatch):
        from rocketdoo.core.deploy import config_manager as cm

        seen = []
        monkeypatch.setattr(cm.Prompt, "ask", lambda *a, **k: seen.append(k) or "stage")
        cm.DeployConfigManager._ask_target_name({"production"})
        cm.DeployConfigManager._ask_target_name({"production", "staging"})
        assert seen == [{"default": "staging"}, {}]

    def test_invalid_name_is_asked_again(self, monkeypatch):
        from rocketdoo.core.deploy import config_manager as cm

        self._answers(monkeypatch, cm, prompts=["a b", "../x", "stage"])
        assert cm.DeployConfigManager._ask_target_name(set()) == ("stage", False)

    def test_existing_name_declined_asks_again(self, monkeypatch):
        from rocketdoo.core.deploy import config_manager as cm

        self._answers(monkeypatch, cm, prompts=["production", "stage"], confirms=[False])
        assert cm.DeployConfigManager._ask_target_name({"production"}) == ("stage", False)

    def test_existing_name_confirmed_replaces(self, monkeypatch):
        from rocketdoo.core.deploy import config_manager as cm

        self._answers(monkeypatch, cm, prompts=["production"], confirms=[True])
        assert cm.DeployConfigManager._ask_target_name({"production"}) == ("production", True)

    def test_validations_keep_saved_defaults_and_extra_keys(self, manager, monkeypatch):
        from rocketdoo.core.deploy import config_manager as cm

        config = manager.get_default_config()
        config["targets"]["production"] = VPS_TARGET
        config["validations"].update(check_manifest=False, run_tests=True)
        manager.save(config)
        monkeypatch.setattr(cm.Prompt, "ask", lambda *a, **k: k["default"])
        monkeypatch.setattr(cm.IntPrompt, "ask", lambda *a, **k: k["default"])
        monkeypatch.setattr(cm.Confirm, "ask", lambda msg, **k: False if msg.startswith("Add") else k["default"])

        manager.interactive_setup()

        saved = manager.load()
        assert saved["validations"]["check_manifest"] is False
        assert saved["validations"]["run_tests"] is True
        assert "production" in saved["targets"]

    def test_backup_keys_are_merged_not_replaced(self, manager, monkeypatch):
        from rocketdoo.core.deploy import config_manager as cm

        config = manager.get_default_config()
        config["targets"]["production"] = VPS_TARGET
        config["backup"] = {"enabled": True, "keep_last": 7, "path": "custom", "extra": 1}
        manager.save(config)
        monkeypatch.setattr(cm.Prompt, "ask", lambda *a, **k: k["default"])
        monkeypatch.setattr(cm.IntPrompt, "ask", lambda *a, **k: k["default"])
        monkeypatch.setattr(cm.Confirm, "ask", lambda msg, **k: False if msg.startswith("Add") else k["default"])

        manager.interactive_setup()
        assert manager.load()["backup"] == {"enabled": True, "keep_last": 7, "path": "custom", "extra": 1}

        monkeypatch.setattr(cm.Confirm, "ask", lambda msg, **k: False)
        manager.interactive_setup()
        assert manager.load()["backup"] == {"enabled": False, "keep_last": 7, "path": "custom", "extra": 1}
