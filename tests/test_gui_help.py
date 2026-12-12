"""The generated command reference behind `GET /api/help/commands` (Stage 3)."""

import click
import pytest

fastapi_testclient = pytest.importorskip("fastapi.testclient")

from rocketdoo.cli import main  # noqa: E402
from rocketdoo.gui.api.help import command_reference  # noqa: E402
from rocketdoo.gui.server import create_app  # noqa: E402

HIDDEN_AND_EXCLUDED = {"del", "pause", "docker pause", "gui", "launch", "snoopy", "server-down", "amazing-grace"}


def _every_path(group, prefix=""):
    """Every leaf path under `group`, by the `commands` dict and not by `list_commands`."""
    for name, command in group.commands.items():
        if isinstance(command, click.Group):
            yield from _every_path(command, f"{prefix}{name} ")
        else:
            yield f"{prefix}{name}", command


@pytest.fixture(scope="module")
def reference():
    return command_reference(main)


def _spelled(reference):
    return {n for item in reference for n in [item["name"], *item["aliases"]]}


def test_every_visible_command_is_listed_and_nothing_else():
    excluded = {id(main.commands[name]) for name in ("del", "pause", "gui")}
    expected = {path for path, command in _every_path(main) if not command.hidden and id(command) not in excluded}
    assert _spelled(command_reference(main)) == expected


def test_nothing_excluded_or_hidden_appears_under_any_name(reference):
    assert not _spelled(reference) & HIDDEN_AND_EXCLUDED


def test_the_easter_eggs_are_hidden_commands():
    assert {"launch", "snoopy", "server-down", "amazing-grace"} <= {n for n, c in _every_path(main) if c.hidden}


def test_a_command_registered_twice_is_one_entry_with_its_aliases(reference):
    by_name = {item["name"]: item for item in reference}
    assert by_name["up"]["aliases"] == ["docker up"]
    assert by_name["deploy init"]["aliases"] == ["deploy-init"]
    assert "docker up" not in by_name and "deploy-init" not in by_name


def test_options_carry_their_help(reference):
    run = next(item for item in reference if item["name"] == "deploy run")
    target = next(option for option in run["options"] if "--target" in option["opts"])
    assert sorted(target["opts"]) == ["--target", "-t"] and target["help"]


def test_arguments_and_short_help_are_reported(reference):
    logs = next(item for item in reference if item["name"] == "logs")
    assert logs["arguments"] == ["CONTAINER"] and logs["help"]


def test_the_list_is_sorted_by_name(reference):
    names = [item["name"] for item in reference]
    assert names == sorted(names)


def test_the_rules_apply_to_a_built_group():
    @click.command()
    def visible():
        """Shown."""

    @click.command(hidden=True)
    def secret():
        pass

    @click.command()
    def gui():
        pass

    sub = click.Group("sub")
    sub.add_command(visible)
    root = click.Group("root")
    root.add_command(sub, name="sub")
    root.add_command(secret, name="secret")
    root.add_command(gui, name="gui")
    root.add_command(gui, name="web")
    reference = command_reference(root)
    assert [(item["name"], item["aliases"]) for item in reference] == [("sub visible", [])]


def test_the_canonical_name_is_the_one_ending_in_the_command_name():
    @click.command()
    def init():
        pass

    group = click.Group("root")
    deploy = click.Group("deploy")
    deploy.add_command(init)
    group.add_command(deploy, name="deploy")
    group.add_command(init, name="deploy-init")
    assert command_reference(group) == [
        {"name": "deploy init", "aliases": ["deploy-init"], "help": "", "arguments": [], "options": []}
    ]


class TestEndpoint:
    @pytest.fixture
    def client(self, tmp_path):
        app = create_app()
        return fastapi_testclient.TestClient(app, headers={"X-RKD-Token": app.state.rkd_token}), app

    def test_it_answers_without_a_project(self, client):
        response = client[0].get("/api/help/commands")
        assert response.status_code == 200
        assert response.json() == {"commands": command_reference(main)}

    def test_it_requires_the_token(self, client):
        bare = fastapi_testclient.TestClient(client[1])
        assert bare.get("/api/help/commands").status_code == 401
