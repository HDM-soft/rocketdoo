"""
RocketDoo Instance - Full Odoo instance deployment
rkd instance init / deploy / import-db / health / logs / backup / status
"""

import subprocess
from pathlib import Path

import click
import yaml
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

console = Console()


def _human_size(size: int) -> str:
    return f"{size / (1024 * 1024):.0f} MiB" if size < 1024**3 else f"{size / 1024**3:.1f} GiB"


def _confirm_seed(env: str, seed_database: str, remote_db: str, host: str) -> bool:
    """Ask before a deploy that restores a local database on the server.

    Not covered by the generic confirmation: what is at stake is the database
    that will be served, and for prod it cannot be undone.
    """
    from rocketdoo.core.odoo_db import database_bytes, filestore_bytes
    from rocketdoo.core.project_info import read_docker_compose

    compose = read_docker_compose(Path.cwd()) or {}
    try:
        odoo_container = compose["services"]["web"]["container_name"]
    except (KeyError, TypeError):
        odoo_container = ""
    size = database_bytes(seed_database, compose)
    if odoo_container:
        size += filestore_bytes(odoo_container, seed_database)
    console.print(
        f"\n[yellow]⚠  The local database [bold]{seed_database}[/bold] ({_human_size(size)} with its filestore) "
        f"will be restored as [bold]{remote_db}[/bold] on {host}.[/yellow]"
    )
    console.print("[dim]A database already seeded is left alone; one initialised by a plain deploy is not touched.[/dim]")
    if env == "prod":
        console.print(
            "[bold red]This puts a development database into PRODUCTION and cannot be undone: "
            "every user, mail server and setting in it goes live.[/bold red]"
        )
        return Prompt.ask("Type 'prod' to confirm") == "prod"
    return Confirm.ask(f"Restore it as {remote_db} on {env}?", default=False)


def _confirm_import(env: str, label: str, remote_db: str, host: str) -> bool:
    """Ask before replacing the database of an environment: the old one is not kept."""
    console.print(
        f"\n[yellow]⚠  The database [bold]{remote_db}[/bold] and its filestore on {host} will be REPLACED by "
        f"{label}. Odoo is stopped while it happens, and its users and passwords become those of the source.[/yellow]"
    )
    if env == "prod":
        console.print("[bold red]This replaces the data of PRODUCTION and cannot be undone.[/bold red]")
        return Prompt.ask("Type 'prod' to confirm") == "prod"
    return Confirm.ask(f"Replace the database of {env}?", default=False)


def _load_env(env: str) -> dict:
    """The configuration of one environment, or exit 1 saying why there is none."""
    from rocketdoo.core.instance.config_manager import InstanceConfigManager

    mgr = InstanceConfigManager(Path.cwd())
    if not mgr.exists():
        console.print("\n[red]No instance.yaml found. Run rkd instance init first.[/red]\n")
        raise SystemExit(1)
    try:
        env_config = mgr.get_env(env)
    except Exception as e:
        console.print(f"\n[red]Error loading config: {e}[/red]\n")
        raise SystemExit(1)
    if not env_config:
        console.print(f'\n[red]Environment "{env}" not found in instance.yaml.[/red]')
        console.print("[dim]Run rkd instance init to add it.[/dim]\n")
        raise SystemExit(1)
    return env_config


def _run_or_exit(action, interrupted: str = ""):
    """Run `action` with the exit codes of #292: 130 on Ctrl-C, 1 on any error."""
    try:
        return action()
    except KeyboardInterrupt:
        console.print(f"\n[yellow]Cancelled. {interrupted}[/yellow]\n")
        raise SystemExit(130)
    except Exception as e:
        console.print(f"\n[red]Error: {e}[/red]\n")
        raise SystemExit(1)


def _still_running(env: str) -> str:
    return f"The remote process may still be running: check with rkd instance health --env {env} before retrying."


def _deployer(env: str, cfg: dict):
    from rocketdoo.core.instance.deployer_docker import DockerInstanceDeployer
    from rocketdoo.core.instance.deployer_native import NativeInstanceDeployer

    deployers = {"docker": DockerInstanceDeployer, "native": NativeInstanceDeployer}
    dep_type = cfg.get("type", "docker")
    if dep_type not in deployers:
        console.print(f"\n[red]Unknown deployment type: {dep_type}[/red]\n")
        raise SystemExit(1)
    return deployers[dep_type](env, cfg, Path.cwd())


def _health_checks(env: str, cfg: dict) -> list[dict]:
    from rocketdoo.core.instance import health
    from rocketdoo.core.instance.db_import import endpoint
    from rocketdoo.core.instance.ssh_utils import resolve_auth

    ep = endpoint(env, cfg)
    auth = resolve_auth(cfg["vps"], env, Path.cwd())
    return health.run(auth, cfg["vps"], ep, remote_path=cfg["remote_path"], domain=cfg.get("domain", ""))


@click.group(name="instance")
def instance():
    """Deploy complete Odoo instances to VPS (stage / prod).

    \b
    Supports two deployment types:
      docker  — Transfers Dockerfile + compose, builds on the VPS
      native  — Installs Odoo via nightly apt packages

    \b
    Examples:

    \b
    # Configure environments interactively
    rkd instance init

    \b
    # Deploy stage environment
    rkd instance deploy --env stage

    \b
    # Deploy prod (dry-run first)
    rkd instance deploy --env prod --dry-run
    rkd instance deploy --env prod

    \b
    # Bring prod's database into stage
    rkd instance import-db --env stage --from-env prod

    \b
    # Check status of deployed instances
    rkd instance status
    """
    pass


@instance.command(name="init")
@click.option(
    "--force",
    "-f",
    is_flag=True,
    help="Ignore the existing configuration and start over: environments not configured again are dropped",
)
def instance_init(force):
    """Interactive wizard to configure stage / prod deployment targets.

    Saves configuration to .rkd/instance.yaml. Re-running it keeps the
    environments already configured and the deployment type they use; only
    the ones you choose are added or reconfigured.
    """
    from rocketdoo.core.instance.config_manager import InstanceConfigManager
    from rocketdoo.core.project_info import project_exists

    project_path = Path.cwd()

    # Both wizards write credentials under .rkd/. Run one directory too deep
    # and they land somewhere the generated .gitignore does not cover and
    # `rkd pack` used to ship (#246): refuse rather than scatter them.
    if not project_exists(project_path):
        console.print("\n[red]No Rocketdoo project in this directory.[/red]")
        console.print(f"[dim]{project_path} has no Dockerfile and docker-compose.yaml next to each other.[/dim]")
        console.print("[dim]Run this from the project root: what it writes under .rkd/ are credentials,[/dim]")
        console.print("[dim]and a copy below the root is neither gitignored nor kept out of `rkd pack`.[/dim]\n")
        # Non-zero, so `rkd deploy init && rkd deploy run` does not carry on
        # as if a configuration had been written.
        raise SystemExit(1)

    mgr = InstanceConfigManager(project_path)

    before = {}
    if mgr.exists():
        try:
            before = mgr.load()["environments"]
        except (ValueError, yaml.YAMLError) as exc:
            if not force:
                console.print(f"\n[red]Cannot read {mgr.config_path}:[/red] {exc}")
                console.print("[dim]Fix the file, or run rkd instance init --force to start over.[/dim]\n")
                raise SystemExit(1)

    console.print()
    console.print(
        Panel(
            "[bold cyan]Instance Deployment Wizard[/bold cyan]\n\n"
            "[dim]Configure stage / production environments for VPS deployment[/dim]",
            border_style="cyan",
            box=box.ROUNDED,
        )
    )
    console.print()

    try:
        config = mgr.interactive_setup(fresh=force)
    except (KeyboardInterrupt, SystemExit):
        console.print("\n[yellow]Cancelled.[/yellow]\n")
        return
    except ValueError as exc:
        console.print(f"\n[red]The answers do not make a valid configuration; nothing was written:[/red] {exc}\n")
        raise SystemExit(1)

    after = config.get("environments", {})
    lines = []
    for env, cfg in after.items():
        state = "added" if env not in before else "kept" if before[env] == cfg else "updated"
        lines.append(f"  [cyan]{env}[/cyan]  {state}")
    lines += [f"  [cyan]{env}[/cyan]  removed" for env in before if env not in after]
    changed = any(not line.endswith("kept") for line in lines)
    title = "Configuration saved" if changed else "Configuration unchanged"
    console.print()
    console.print(
        Panel(
            f"[bold green]{title}[/bold green]\n\n"
            f"[dim]File:[/dim] [cyan]{mgr.config_path}[/cyan]\n"
            + "\n".join(lines)
            + "\n\n[dim]Deploy with:[/dim] [cyan bold]rkd instance deploy --env stage[/cyan bold]",
            border_style="green",
            box=box.ROUNDED,
        )
    )
    console.print()


@instance.command(name="deploy")
@click.option("--env", "-e", required=True, type=click.Choice(["stage", "prod"]), help="Environment to deploy")
@click.option("--dry-run", is_flag=True, help="Render and show generated files without deploying")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt")
def instance_deploy(env, dry_run, yes):
    """Deploy a full Odoo instance to a VPS.

    \b
    For dockerized deployments the build uses --ssh default (BuildKit).
    Make sure your SSH agent is running and has the required keys:

    \b
      eval $(ssh-agent)
      ssh-add ~/.ssh/id_rsa
    """
    from rocketdoo.core.instance.config_manager import InstanceConfigManager
    from rocketdoo.core.instance.deployer_docker import DockerInstanceDeployer
    from rocketdoo.core.instance.deployer_native import NativeInstanceDeployer

    project_path = Path.cwd()
    mgr = InstanceConfigManager(project_path)

    if not mgr.exists():
        console.print("\n[red]No instance.yaml found. Run rkd instance init first.[/red]\n")
        raise SystemExit(1)

    try:
        env_config = mgr.get_env(env)
    except Exception as e:
        console.print(f"\n[red]Error loading config: {e}[/red]\n")
        raise SystemExit(1)

    if not env_config:
        console.print(f'\n[red]Environment "{env}" not found in instance.yaml.[/red]')
        console.print("[dim]Run rkd instance init to add it.[/dim]\n")
        raise SystemExit(1)

    dep_type = env_config.get("type", "docker")
    host = env_config.get("vps", {}).get("host", "?")
    domain = env_config.get("domain", "?")
    seed_database = env_config.get("seed_database", "")
    remote_db = env_config.get("db_name") or env_config.get("db_user") or f"odoo_{env}"

    # ── Banner ──
    console.print()
    if dry_run:
        console.print(
            Panel("[bold yellow]DRY-RUN MODE — no changes will be made[/bold yellow]", border_style="yellow", box=box.ROUNDED)
        )
        console.print()

    console.print(
        Panel(
            f"[bold cyan]Deploying {env.upper()}[/bold cyan]\n\n"
            f"[dim]Type   :[/dim] {dep_type}\n"
            f"[dim]Host   :[/dim] {host}\n"
            f"[dim]Domain :[/dim] {domain}"
            + (f"\n[dim]Seed   :[/dim] local {seed_database} → {remote_db}" if seed_database else ""),
            border_style="cyan",
            box=box.ROUNDED,
        )
    )

    # ── Confirmation ──
    if not yes and not dry_run:
        console.print()
        if env == "prod":
            console.print("[yellow]⚠  You are deploying to PRODUCTION.[/yellow]")
        if not Confirm.ask(f"Deploy {env} to {host}?", default=False):
            console.print("[dim]Cancelled.[/dim]\n")
            raise SystemExit(1)

    if seed_database and not yes and not dry_run and not _confirm_seed(env, seed_database, remote_db, host):
        console.print("[dim]Cancelled.[/dim]\n")
        raise SystemExit(1)

    # ── Run deployer ──
    try:
        if dep_type == "docker":
            deployer = DockerInstanceDeployer(env, env_config, project_path)
        elif dep_type == "native":
            deployer = NativeInstanceDeployer(env, env_config, project_path)
        else:
            console.print(f"\n[red]Unknown deployment type: {dep_type}[/red]\n")
            raise SystemExit(1)

        success = deployer.deploy(dry_run=dry_run)

    except KeyboardInterrupt:
        console.print("\n[yellow]Deployment cancelled.[/yellow]\n")
        raise SystemExit(130)
    except Exception as e:
        console.print(f"\n[red]Deployment error: {e}[/red]\n")
        if click.get_current_context().obj and click.get_current_context().obj.get("verbose"):
            import traceback

            console.print("[dim]" + traceback.format_exc() + "[/dim]")
        raise SystemExit(1)

    # ── Result ──
    console.print()
    if dry_run:
        if success:
            body = (
                "[bold green]Dry-run complete — nothing was deployed[/bold green]\n\n"
                "[dim]The VPS was read, never written. Passwords are generated by the real run.[/dim]\n"
                f"[dim]Deploy for real:[/dim] [cyan]rkd instance deploy --env {env}[/cyan]"
            )
        else:
            body = (
                "[bold red]Dry-run found blocking problems[/bold red]\n\n"
                "[dim]Fix the checks marked above and run the dry-run again.[/dim]"
            )
        console.print(Panel(body, border_style="green" if success else "red", box=box.ROUNDED))
    elif success:
        restore_warnings = [c for c in getattr(deployer, "checks", []) if c["name"] == "seed restore"]
        admin_line = (
            "[dim]Admin      :[/dim] the users of the seeded database keep their passwords"
            if seed_database
            else f"[dim]Admin      :[/dim] admin, password in .rkd/secrets/instance_{env}_db.env"
        )
        warning_line = "".join(f"\n[yellow]⚠  {c['detail']}[/yellow]\n[dim]{c['hint']}[/dim]" for c in restore_warnings)
        if dep_type == "native":
            # Nothing stands in front of a native deploy until #211: the
            # domain has no certificate and nothing listens on 443, so
            # promising https there sends the operator to a dead URL.
            body = (
                f"[bold green]Deployment successful![/bold green]\n\n"
                f"[dim]Environment:[/dim] {env}\n"
                f"[dim]URL        :[/dim] [cyan underline]http://{host}:8069[/cyan underline]\n"
                f"{admin_line}\n\n"
                "[dim]Plain HTTP on port 8069: a native deploy has no reverse proxy yet.[/dim]"
                f"{warning_line}"
            )
        else:
            unanswered = [c for c in getattr(deployer, "checks", []) if c["name"] in ("traefik", "public url") and not c["ok"]]
            if unanswered:
                url_line = (
                    f"[dim]URL (not answering yet):[/dim] [cyan underline]https://{domain}[/cyan underline]\n"
                    f"[dim]Why        :[/dim] {unanswered[-1]['detail']}\n"
                    f"[dim]Fix        :[/dim] [cyan]rkd instance traefik --env {env}[/cyan]\n"
                )
                note = "[dim]Odoo itself is running; the URL depends on Traefik, DNS and the certificate.[/dim]"
            else:
                url_line = f"[dim]URL        :[/dim] [cyan underline]https://{domain}[/cyan underline]\n"
                note = "[dim]It may take a few minutes for Let's Encrypt to issue the certificate.[/dim]"
            body = (
                f"[bold green]Deployment successful![/bold green]\n\n"
                f"[dim]Environment:[/dim] {env}\n"
                f"{url_line}"
                f"{admin_line}\n\n"
                f"{note}"
                f"{warning_line}"
            )
        console.print(Panel(body, border_style="green", box=box.DOUBLE))
    else:
        console.print(
            Panel(
                "[bold red]Deployment failed[/bold red]\n\n"
                "[dim]Review the output above for details.[/dim]\n"
                "[dim]Run with [/dim][cyan]rkd -v instance deploy[/cyan][dim] for verbose output.[/dim]",
                border_style="red",
                box=box.ROUNDED,
            )
        )
    console.print()
    # A failed deploy and a blocked dry-run are failures of the command:
    # `rkd instance deploy --dry-run && rkd instance deploy` has to stop.
    if not success:
        raise SystemExit(1)


@instance.command(name="import-db")
@click.option(
    "--env", "-e", required=True, type=click.Choice(["stage", "prod"]), help="Environment that receives the database"
)
@click.option(
    "--from-env", "from_env", type=click.Choice(["stage", "prod"]), help="Environment on the same server to copy from"
)
@click.option(
    "--file",
    "file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Odoo database zip, pg_dump custom dump or .sql file",
)
@click.option("--dry-run", is_flag=True, help="Run the pre-flight and describe what would happen, changing nothing")
@click.option(
    "--backup", is_flag=True, help="Back up the current database of --env on the VPS first; no older backup is removed"
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt")
def instance_import_db(env, from_env, file, dry_run, backup, yes):
    """Replace the database of an environment with another's or a backup.

    \b
    The database and filestore of --env are replaced; the source is never
    touched. Odoo of --env is stopped during the restore and started again.

    \b
      rkd instance import-db --env stage --from-env prod
      rkd instance import-db --env prod --file backup.zip
      rkd instance import-db --env stage --from-env prod --backup
    """
    if bool(from_env) == bool(file):
        raise click.UsageError("one of --from-env or --file is required, and they are mutually exclusive")
    if from_env == env:
        raise click.UsageError("--from-env must be a different environment than --env")

    from rocketdoo.core.instance.config_manager import InstanceConfigManager
    from rocketdoo.core.instance.db_seed import runs_odoo_neutralize
    from rocketdoo.core.instance.deployer_docker import DockerInstanceDeployer
    from rocketdoo.core.instance.deployer_native import NativeInstanceDeployer

    project_path = Path.cwd()
    mgr = InstanceConfigManager(project_path)

    if not mgr.exists():
        console.print("\n[red]No instance.yaml found. Run rkd instance init first.[/red]\n")
        raise SystemExit(1)

    try:
        env_config = mgr.get_env(env)
        source_config = mgr.get_env(from_env) if from_env else None
    except Exception as e:
        console.print(f"\n[red]Error loading config: {e}[/red]\n")
        raise SystemExit(1)

    for name, cfg in ((env, env_config), (from_env, source_config)):
        if name and not cfg:
            console.print(f'\n[red]Environment "{name}" not found in instance.yaml.[/red]')
            console.print("[dim]Run rkd instance init to add it.[/dim]\n")
            raise SystemExit(1)

    dep_type = env_config.get("type", "docker")
    host = env_config.get("vps", {}).get("host", "?")
    remote_db = env_config.get("db_name") or env_config.get("db_user") or f"odoo_{env}"
    if from_env:
        source_db = source_config.get("db_name") or source_config.get("db_user") or f"odoo_{from_env}"
        label = f"{from_env} ({source_db})"
    else:
        label = str(file)

    console.print()
    if dry_run:
        console.print(
            Panel("[bold yellow]DRY-RUN MODE — no changes will be made[/bold yellow]", border_style="yellow", box=box.ROUNDED)
        )
        console.print()
    console.print(
        Panel(
            f"[bold cyan]Importing a database into {env.upper()}[/bold cyan]\n\n"
            f"[dim]From   :[/dim] {label}\n"
            f"[dim]To     :[/dim] {env} ({remote_db}) on {host}\n"
            "[dim]The database and filestore of the destination are replaced.[/dim]",
            border_style="cyan",
            box=box.ROUNDED,
        )
    )

    if not yes and not dry_run and not _confirm_import(env, label, remote_db, host):
        console.print("[dim]Cancelled.[/dim]\n")
        raise SystemExit(1)

    try:
        if dep_type == "docker":
            deployer = DockerInstanceDeployer(env, env_config, project_path)
        elif dep_type == "native":
            deployer = NativeInstanceDeployer(env, env_config, project_path)
        else:
            console.print(f"\n[red]Unknown deployment type: {dep_type}[/red]\n")
            raise SystemExit(1)

        success = deployer.import_database(
            source_env=from_env or "", source_cfg=source_config, file=file, dry_run=dry_run, backup=backup
        )
    except KeyboardInterrupt:
        console.print("\n[yellow]Import cancelled.[/yellow]\n")
        raise SystemExit(130)
    except Exception as e:
        console.print(f"\n[red]Import error: {e}[/red]\n")
        if click.get_current_context().obj and click.get_current_context().obj.get("verbose"):
            import traceback

            console.print("[dim]" + traceback.format_exc() + "[/dim]")
        raise SystemExit(1)

    console.print()
    if dry_run:
        if success:
            body = "[bold green]Dry-run complete — nothing was imported[/bold green]\n\n[dim]The VPS was read, never written.[/dim]"
        else:
            body = (
                "[bold red]Dry-run found blocking problems[/bold red]\n\n"
                "[dim]Fix the checks marked above and run the dry-run again.[/dim]"
            )
        console.print(Panel(body, border_style="green" if success else "red", box=box.ROUNDED))
    elif success:
        warnings = [c for c in getattr(deployer, "checks", []) if c["level"] == "warn" and not c["ok"]]
        warning_line = "".join(f"\n[yellow]⚠  {c['detail']}[/yellow]\n[dim]{c['hint']}[/dim]" for c in warnings)
        base_url = "set web.base.url, " if env_config.get("domain") else ""
        neutralized = f"regenerated database.uuid, archived the Mailpit mail server, {base_url}cleared web assets"
        if env == "stage":
            neutralized = "switched off crons, mail, fetchmail, payment providers and the enterprise code; " + neutralized
            if runs_odoo_neutralize(env, env_config.get("odoo_version", "")):
                neutralized = "ran odoo neutralize; " + neutralized
        body = (
            "[bold green]Import complete[/bold green]\n\n"
            f"[dim]From       :[/dim] {label}\n"
            f"[dim]To         :[/dim] {env} ({remote_db}) on {host}\n"
            f"[dim]Neutralized:[/dim] {neutralized}\n"
            f"[dim]Admin      :[/dim] the users of {label} keep their passwords; "
            f".rkd/secrets/instance_{env}_db.env no longer describes the admin user"
            f"{warning_line}"
        )
        console.print(Panel(body, border_style="green", box=box.DOUBLE))
    else:
        console.print(
            Panel(
                "[bold red]Import failed[/bold red]\n\n[dim]Review the output above for details.[/dim]",
                border_style="red",
                box=box.ROUNDED,
            )
        )
    console.print()
    if not success:
        raise SystemExit(1)


@instance.command(name="traefik")
@click.option("--env", "-e", required=True, type=click.Choice(["stage", "prod"]), help="Environment whose VPS gets Traefik")
@click.option("--traefik-dir", default=None, help="Directory on the VPS (default: /opt/traefik)")
@click.option("--email", default=None, help="Let's Encrypt email (default: traefik_email of the environment)")
def instance_traefik(env, traefik_dir, email):
    """Install Traefik on the VPS of an environment (Docker deploys only).

    \b
    The Odoo container only exposes its port; Traefik is what answers on
    80/443 and gets the certificate. Safe to run again: files you tuned and
    the certificates already issued are kept.
    """
    from rocketdoo.cli_output import console_progress
    from rocketdoo.core.instance import proxy
    from rocketdoo.core.instance.config_manager import InstanceConfigManager
    from rocketdoo.core.instance.ssh_utils import resolve_auth
    from rocketdoo.core.service import ServiceError

    project_path = Path.cwd()
    mgr = InstanceConfigManager(project_path)
    if not mgr.exists():
        console.print("\n[red]No instance.yaml found. Run rkd instance init first.[/red]\n")
        raise SystemExit(1)
    try:
        env_config = mgr.get_env(env)
    except Exception as e:
        console.print(f"\n[red]Error loading config: {e}[/red]\n")
        raise SystemExit(1)
    if not env_config:
        console.print(f'\n[red]Environment "{env}" not found in instance.yaml.[/red]\n')
        raise SystemExit(1)
    if env_config.get("type", "docker") == "native":
        console.print(
            f'\n[red]"{env}" is a native deploy.[/red] It has no way to use a reverse proxy yet (#211): '
            "its Odoo answers on port 8069. Use type docker to get Traefik.\n"
        )
        raise SystemExit(1)
    email = email or env_config.get("traefik_email", "")
    if not email:
        console.print(f"\n[red]No Let's Encrypt email.[/red] Pass --email, or set traefik_email for {env}.\n")
        raise SystemExit(1)

    vps = env_config["vps"]
    directory = traefik_dir or proxy.TRAEFIK_DIR
    try:
        auth = resolve_auth(vps, env, project_path)
        report = proxy.install(auth, vps, traefik_dir=directory, email=email, on_progress=console_progress(console))
    except (ServiceError, ValueError) as e:
        console.print(f"\n[red]{e}[/red]\n")
        raise SystemExit(1)

    console.print()
    if report["traefik_foreign"]:
        attached = "is" if report["foreign_attached"] == "yes" else "is [bold]not[/bold]"
        console.print(
            Panel(
                f"[yellow]Another Traefik is running ({report['traefik_foreign']}); nothing was changed.[/yellow]\n\n"
                f"It {attached} attached to the traefik-public network. "
                "Odoo is routed only if it is, with a certificate resolver named letsencrypt.",
                border_style="yellow",
                box=box.ROUNDED,
            )
        )
    elif report["ports_taken"]:
        console.print(
            Panel(
                f"[bold red]Port {', '.join(report['ports_taken'])} is already taken on the VPS "
                "by something that is not this Traefik.[/bold red]\n\nNothing was written. Free it and run this again.",
                border_style="red",
                box=box.ROUNDED,
            )
        )
    else:
        ok = report["started"]
        console.print(
            Panel(
                f"[bold {'green' if ok else 'red'}]Traefik {'is running' if ok else 'did not start'}[/bold "
                f"{'green' if ok else 'red'}]\n\n"
                f"[dim]Directory    :[/dim] {directory}\n"
                f"[dim]Wrote        :[/dim] {', '.join(report['wrote']) or '-'}\n"
                f"[dim]Kept         :[/dim] {', '.join(report['kept']) or '-'}\n"
                f"[dim]Ports checked:[/dim] {report['ports_checked']}",
                border_style="green" if ok else "red",
                box=box.ROUNDED,
            )
        )
    console.print()
    # Non-zero when nothing ends up serving this Odoo, so the command can be
    # chained: a foreign proxy off the network routes nothing either.
    if report["ports_taken"] or not (report["started"] or report["foreign_attached"] == "yes"):
        raise SystemExit(1)


@instance.command(name="health")
@click.option("--env", "-e", required=True, type=click.Choice(["stage", "prod"]), help="Environment to check")
def instance_health(env):
    """Check that a deployed instance works, reading only.

    \b
    Exits 1 when something does not work or the VPS does not answer; warnings
    alone exit 0.
    """
    from rocketdoo.cli_output import print_checks
    from rocketdoo.core.instance import preflight

    cfg = _load_env(env)
    checks = _run_or_exit(lambda: _health_checks(env, cfg))
    print_checks(console, checks)
    if preflight.blocking(checks):
        console.print("\n[bold red]Problems found[/bold red]")
        raise SystemExit(1)
    console.print("\n[bold green]Healthy[/bold green]")


@instance.command(name="logs")
@click.option("--env", "-e", required=True, type=click.Choice(["stage", "prod"]), help="Environment whose logs to read")
@click.option("--service", type=click.Choice(["odoo", "db"]), default="odoo", show_default=True, help="Which log")
@click.option("--tail", "-n", type=click.IntRange(min=1), default=100, show_default=True, help="Lines to show")
@click.option("--follow", "-f", is_flag=True, help="Keep printing new lines until Ctrl-C")
def instance_logs(env, service, tail, follow):
    """Show the logs of a deployed instance."""
    from rocketdoo.cli_output import print_checks
    from rocketdoo.core.instance import health, preflight
    from rocketdoo.core.instance.db_import import endpoint
    from rocketdoo.core.instance.ssh_utils import build_ssh_cmd, resolve_auth

    cfg = _load_env(env)
    ep = endpoint(env, cfg)
    unsafe = preflight.blocking(preflight.target_checks([ep["db_user"], ep["db_name"]], [cfg["remote_path"]]))
    if unsafe:
        print_checks(console, unsafe)
        raise SystemExit(1)

    def stream() -> int:
        vps = cfg["vps"]
        auth = resolve_auth(vps, env, Path.cwd())
        command = health.logs_command(ep, service, tail, follow)
        cmd, environ = build_ssh_cmd(auth, vps.get("port", 22), vps["user"], vps["host"], command)
        # Following a log has no timeout, so the client has to notice a server that went away.
        position = cmd.index("ssh") + 1
        cmd[position:position] = ["-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30"]
        return subprocess.run(cmd, env=environ, stdin=subprocess.DEVNULL).returncode

    if _run_or_exit(stream) != 0:
        raise SystemExit(1)


@instance.group(name="backup")
def instance_backup():
    """Back up and restore a deployed instance, on its own VPS."""


@instance_backup.command(name="create")
@click.option("--env", "-e", required=True, type=click.Choice(["stage", "prod"]), help="Environment to back up")
@click.option("--keep", type=click.IntRange(min=1), default=3, show_default=True, help="Backups to keep")
def instance_backup_create(env, keep):
    """Back up the database and filestore of an environment."""
    cfg = _load_env(env)
    if not _run_or_exit(lambda: _deployer(env, cfg).create_backup(keep), _still_running(env)):
        raise SystemExit(1)


@instance_backup.command(name="list")
@click.option("--env", "-e", required=True, type=click.Choice(["stage", "prod"]), help="Environment whose backups to list")
def instance_backup_list(env):
    """List the backups of an environment."""
    cfg = _load_env(env)
    found = _run_or_exit(lambda: _deployer(env, cfg).list_backups())
    if found is None:
        raise SystemExit(1)
    if not found:
        console.print(f"No backups for {env}.")
        return
    table = Table(box=box.ROUNDED)
    for column in ("Id", "Date (UTC)", "Size", "Filestore"):
        table.add_column(column)
    for backup in found:
        i = backup["id"]
        table.add_row(
            i,
            f"{i[:4]}-{i[4:6]}-{i[6:8]} {i[9:11]}:{i[11:13]}:{i[13:15]}",
            _human_size(backup["kb"] * 1024),
            "yes" if backup["filestore"] else "no",
        )
    console.print(table)


@instance_backup.command(name="restore")
@click.option("--env", "-e", required=True, type=click.Choice(["stage", "prod"]), help="Environment to restore")
@click.option("--backup", "backup_id", default=None, help="Backup id (default: the newest)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt")
def instance_backup_restore(env, backup_id, yes):
    """Replace the database and filestore with a backup, exactly as they were.

    \b
    Nothing is neutralized and the backup is not removed. Odoo is stopped
    during the restore and started again.
    """
    from rocketdoo.core.instance import backups

    if backup_id is not None and not backups.ID.fullmatch(backup_id):
        console.print("\n[red]Not a backup id: see rkd instance backup list.[/red]\n")
        raise SystemExit(1)
    cfg = _load_env(env)
    deployer = _run_or_exit(lambda: _deployer(env, cfg))
    found = _run_or_exit(deployer.list_backups)
    if found is None:
        raise SystemExit(1)
    if not found:
        console.print(f"No backups for {env}.")
        raise SystemExit(1)
    backup_id = backup_id or found[0]["id"]
    if backup_id not in [backup["id"] for backup in found]:
        console.print(f"\n[red]No backup {backup_id} on the VPS: see rkd instance backup list.[/red]\n")
        raise SystemExit(1)

    remote_db = cfg.get("db_name") or cfg.get("db_user") or f"odoo_{env}"
    host = cfg.get("vps", {}).get("host", "?")
    source_db = next((backup.get("db_name") for backup in found if backup["id"] == backup_id), "")
    label = f"backup {backup_id}" + (f" (database {source_db})" if source_db and source_db != remote_db else "")
    if not yes and not _run_or_exit(lambda: _confirm_import(env, label, remote_db, host)):
        console.print("[dim]Cancelled.[/dim]\n")
        raise SystemExit(1)
    if not _run_or_exit(lambda: deployer.restore_backup(backup_id), _still_running(env)):
        raise SystemExit(1)
    console.print(f"\n[bold green]Restored {backup_id} into {env}[/bold green]")


def _remote_status(environments: dict) -> bool:
    """Print the health of each environment next to what was last deployed; False on any problem."""
    from rocketdoo.cli_output import format_outcome, format_when, print_checks
    from rocketdoo.core import history
    from rocketdoo.core.instance import health

    project_path = Path.cwd()
    head = history.git_head(project_path)
    last = history.latest(project_path)
    table = Table(box=box.ROUNDED)
    for column in ("Env", "Health", "Last deploy", "Deployed commit", "vs HEAD"):
        table.add_column(column)
    failed = []
    healthy = True
    for env, cfg in environments.items():
        try:
            checks = _health_checks(env, cfg)
        except Exception as e:
            checks = [{"name": "vps connection", "level": "block", "ok": False, "detail": str(e), "hint": ""}]
        state = health.summary(checks)
        healthy = healthy and state == "ok"
        entry = last.get(("instance", env))
        deployed = history.last_deploy(project_path, env, kind="instance", outcome="success")
        commit = (deployed or {}).get("commit", "")
        relation = "unknown" if not (commit and head) else "same" if commit == head else "differs"
        table.add_row(
            env.upper(),
            f"[{'green' if state == 'ok' else 'red'}]{state}[/]",
            f"{format_when(entry.get('started_at'))} {format_outcome(entry.get('outcome', ''))}" if entry else "—",
            commit[:8] or "—",
            relation,
        )
        failed.append((env, [check for check in checks if not check["ok"]]))
    console.print(table)
    for env, checks in failed:
        if checks:
            console.print(f"\n[bold]{env.upper()}[/bold]")
            print_checks(console, checks)
    return healthy


@instance.command(name="status")
@click.option("--remote", is_flag=True, help="Also connect to each VPS: health and what was last deployed")
def instance_status(remote):
    """Show configuration status of all configured environments."""
    from rocketdoo.core.instance.config_manager import InstanceConfigManager

    project_path = Path.cwd()
    mgr = InstanceConfigManager(project_path)

    if not mgr.exists():
        console.print("\n[yellow]No instance.yaml found.[/yellow]")
        console.print("[dim]Run [cyan bold]rkd instance init[/cyan bold] to configure environments.[/dim]\n")
        if remote:
            raise SystemExit(1)
        return

    try:
        config = mgr.load()
    except Exception as e:
        console.print(f"\n[red]Error reading config: {e}[/red]\n")
        if remote:
            raise SystemExit(1)
        return

    environments = config.get("environments", {})
    if not environments:
        console.print("\n[yellow]No environments configured.[/yellow]\n")
        if remote:
            raise SystemExit(1)
        return

    table = Table(show_header=True, box=box.ROUNDED, padding=(0, 1), expand=True)
    table.add_column("Env", style="cyan bold", width=8)
    table.add_column("Type", width=8)
    table.add_column("Host", style="yellow")
    table.add_column("Domain", style="green")
    table.add_column("Odoo", width=8)
    table.add_column("PG Profile", width=10)
    table.add_column("Enterprise", justify="center", width=10)

    for env_name, env_cfg in environments.items():
        vps = env_cfg.get("vps", {})
        table.add_row(
            env_name.upper(),
            env_cfg.get("type", "docker"),
            vps.get("host", "—"),
            env_cfg.get("domain") or "—",
            env_cfg.get("odoo_version", "—"),
            env_cfg.get("pg_profile") if env_cfg.get("type", "docker") == "docker" else "—",
            "[green]Yes[/green]" if env_cfg.get("use_enterprise") else "[dim]No[/dim]",
        )

    console.print()
    console.print(
        Panel(
            table,
            title=f"[bold cyan]Instance Configuration[/bold cyan]  [dim]{mgr.config_path}[/dim]",
            border_style="cyan",
            box=box.ROUNDED,
            padding=(1, 1),
        )
    )

    # Deploy hints
    console.print()
    for env_name in environments:
        console.print(f"  [dim]Deploy {env_name}:[/dim] [cyan bold]rkd instance deploy --env {env_name}[/cyan bold]")
    console.print()
    if remote and not _run_or_exit(lambda: _remote_status(environments)):
        raise SystemExit(1)
