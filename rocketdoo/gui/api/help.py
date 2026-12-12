import click
from fastapi import APIRouter

router = APIRouter()

EXCLUDED = ("del", "pause", "gui")


def _leaves(group: click.Group, ctx: click.Context, prefix: str = ""):
    for name in group.list_commands(ctx):
        command = group.get_command(ctx, name)
        if isinstance(command, click.Group):
            yield from _leaves(command, ctx, f"{prefix}{name} ")
        else:
            yield f"{prefix}{name}", command


def _canonical(names: list[str], command: click.Command) -> str:
    """The name that spells the command the way it is declared, the shortest one on a tie."""
    return min(names, key=lambda name: (name.split()[-1] != command.name, len(name.split())))


def command_reference(group: click.Group) -> list[dict]:
    """Every leaf command of `group`, read from the Click objects so a new command shows up on its own.

    A command registered under several names (`up` and `docker up`) is one entry
    with its other names as aliases. Hidden commands and the objects registered
    as `EXCLUDED` are left out whatever name they carry.
    """
    ctx = click.Context(group)
    excluded = {id(command) for name in EXCLUDED if (command := group.get_command(ctx, name))}
    commands: dict[int, click.Command] = {}
    names: dict[int, list[str]] = {}
    for name, command in _leaves(group, ctx):
        if command.hidden or id(command) in excluded:
            continue
        commands[id(command)] = command
        names.setdefault(id(command), []).append(name)
    reference = []
    for key, command in commands.items():
        name = _canonical(names[key], command)
        reference.append(
            {
                "name": name,
                "aliases": sorted(n for n in names[key] if n != name),
                "help": command.get_short_help_str(limit=200),
                "arguments": [p.human_readable_name for p in command.params if isinstance(p, click.Argument)],
                "options": [
                    {"opts": [*p.opts, *p.secondary_opts], "help": p.help or ""}
                    for p in command.params
                    if isinstance(p, click.Option) and not p.hidden
                ],
            }
        )
    return sorted(reference, key=lambda item: item["name"])


@router.get("/commands")
def help_commands():
    from rocketdoo.cli import main

    return {"commands": command_reference(main)}
