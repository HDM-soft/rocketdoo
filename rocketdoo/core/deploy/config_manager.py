"""
RocketDoo Deploy - Configuration Manager
Manages deployment configuration (deploy.yaml)
"""

import copy
import re
from pathlib import Path
from typing import Dict, List, Optional

import questionary
import yaml
from pydantic import ValidationError
from questionary import Style
from rich.console import Console
from rich.markup import escape
from rich.prompt import Confirm, IntPrompt, Prompt

from rocketdoo.core.models import DeployConfig, DeployTarget
from rocketdoo.core.ssh_manager import list_private_keys

console = Console()

# Custom style for questionary
custom_style = Style(
    [
        ("qmark", "fg:#673ab7 bold"),
        ("question", "bold"),
        ("answer", "fg:#2196f3 bold"),
        ("pointer", "fg:#673ab7 bold"),
        ("highlighted", "fg:#673ab7 bold"),
        ("selected", "fg:#4caf50"),
        ("separator", "fg:#cc5454"),
        ("instruction", ""),
        ("text", ""),
    ]
)


def _readable_errors(exc: ValidationError) -> List[str]:
    """Turn pydantic's report into the field-named messages the CLI prints."""
    messages = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"]) or "config"
        messages.append(f"{location}: {error['msg']}")
    return messages


TARGET_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def with_target(config: Dict, name: str, target: Dict, *, replace: bool = False) -> Dict:
    """Copy of `config` with `target` added (or replaced) under `name`; everything else untouched."""
    if not TARGET_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid target name '{name}': use letters, digits, '-' or '_'")
    targets = config.get("targets") or {}
    if name in targets and not replace:
        raise ValueError(f"Target '{name}' already exists")
    try:
        errors = DeployTarget.model_validate(target).validation_errors(name)
    except ValidationError as exc:
        errors = _readable_errors(exc)
    if errors:
        raise ValueError("; ".join(errors))
    result = copy.deepcopy(config)
    result["targets"] = {**copy.deepcopy(targets), name: copy.deepcopy(target)}
    try:
        DeployConfig.model_validate(result)
    except ValidationError as exc:
        raise ValueError("; ".join(_readable_errors(exc)))
    return result


def without_target(config: Dict, name: str) -> Dict:
    """Copy of `config` without the target `name`; refuses to remove the last one."""
    targets = config.get("targets") or {}
    if name not in targets:
        raise ValueError(f"Target '{name}' not found")
    if len(targets) == 1:
        raise ValueError(f"Cannot remove '{name}': it is the only target. Run 'rkd deploy init --force' to start over")
    result = copy.deepcopy(config)
    del result["targets"][name]
    return result


def _int_or(value, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


class DeployConfigManager:
    """Manages deployment configuration"""

    DEFAULT_CONFIG_NAME = "deploy.yaml"
    CONFIG_DIR = ".rkd"

    def __init__(self, project_path: Path):
        """
        Initialize configuration manager

        Args:
            project_path: Root path of the project
        """
        self.project_path = Path(project_path)
        self.config_dir = self.project_path / self.CONFIG_DIR
        self.config_path = self.config_dir / self.DEFAULT_CONFIG_NAME

    def config_exists(self) -> bool:
        """Checks if configuration file exists"""
        return self.config_path.exists()

    def load(self) -> Dict:
        """
        Loads configuration from deploy.yaml

        Returns:
            Dictionary with configuration
        """
        if not self.config_exists():
            raise FileNotFoundError(f"Configuration file not found: {self.config_path}")

        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                config = yaml.safe_load(f)
            return config or {}
        except Exception as e:
            raise ValueError(f"Error loading configuration: {e}")

    def save(self, config: Dict):
        """
        Saves configuration to deploy.yaml

        Args:
            config: Dictionary with configuration
        """
        # Create directory if it doesn't exist
        self.config_dir.mkdir(parents=True, exist_ok=True)

        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                yaml.dump(config, f, default_flow_style=False, sort_keys=False, allow_unicode=True)
        except Exception as e:
            raise ValueError(f"Error saving configuration: {e}")

    def validate(self, config: Dict) -> List[str]:
        """
        Validates configuration

        Args:
            config: Configuration to validate

        Returns:
            List of errors (empty if OK)
        """
        try:
            parsed = DeployConfig.model_validate(config)
        except ValidationError as exc:
            return _readable_errors(exc)
        return parsed.validation_errors()

    def get_default_config(self) -> Dict:
        """
        Returns default configuration

        Returns:
            Dictionary with base configuration
        """
        return {
            "modules": {
                "auto_detect": True,
                "base_path": "addons",
                "exclude_patterns": ["*/tests/*", "*/__pycache__/*", "*/.git/*", "*/node_modules/*", "*.pyc", "*.pyo"],
            },
            "targets": {},
            "backup": {"enabled": True, "keep_last": 3, "path": ".rkd/deploy_backups"},
            "validations": {
                "check_manifest": True,
                "check_python_syntax": True,
                "check_xml_syntax": True,
                "check_dependencies": True,
                "run_tests": False,
            },
            "logging": {"level": "INFO", "file": ".rkd/deploy.log", "console": True},
        }

    def interactive_setup(self, fresh: bool = False):
        """Interactive wizard: adds targets to deploy.yaml; `fresh` starts from scratch."""
        console.print("[bold cyan]🚀 Deploy Configuration Wizard[/bold cyan]\n")

        if fresh or not self.config_exists():
            config = self.get_default_config()
        else:
            config = self.load()
            console.print("[dim]Loading existing configuration...[/dim]\n")
        modules = config.setdefault("modules", {})
        config["targets"] = config.get("targets") or {}

        console.print("[bold]📦 Module Configuration[/bold]")

        modules["auto_detect"] = Confirm.ask(
            "Auto-detect all modules in addons directory?", default=modules.get("auto_detect", True)
        )
        modules["base_path"] = Prompt.ask("Addons directory path", default=modules.get("base_path", "addons"))

        console.print()

        console.print("[bold]🎯 Deployment Targets[/bold]")
        console.print("[dim]Configure servers where you'll deploy your modules[/dim]\n")

        while True:
            if not Confirm.ask("Add a deployment target?", default=True):
                break

            target_config = self._configure_target(set(config["targets"]))
            if target_config:
                target_name, target_data, replace = target_config
                try:
                    config = with_target(config, target_name, target_data, replace=replace)
                    console.print(f"[green]✓[/green] Target '{target_name}' added\n")
                except ValueError as exc:
                    console.print(f"[red]✗ {escape(str(exc))}[/red]\n")

            if not Confirm.ask("Add another target?", default=False):
                break

        console.print()
        console.print("[bold]💾 Backup Configuration[/bold]")

        backup_enabled = Confirm.ask(
            "Enable automatic backup before deploy?", default=config.get("backup", {}).get("enabled", True)
        )

        backup = config.get("backup") or {}
        backup["enabled"] = backup_enabled
        if backup_enabled:
            backup["keep_last"] = IntPrompt.ask("How many backups to keep?", default=_int_or(backup.get("keep_last"), 3))
            backup.setdefault("path", ".rkd/deploy_backups")
        config["backup"] = backup

        console.print()
        console.print("[bold]🔍 Validation Configuration[/bold]")

        validations = config.get("validations") or {}
        for key, question in (
            ("check_manifest", "Validate __manifest__.py files?"),
            ("check_python_syntax", "Check Python syntax?"),
            ("check_xml_syntax", "Check XML syntax?"),
        ):
            validations[key] = Confirm.ask(question, default=validations.get(key, True))
        config["validations"] = validations

        console.print()
        self.save(config)

        console.print(f"[green]✓[/green] Configuration saved to: [cyan]{self.config_path}[/cyan]")

    @staticmethod
    def _ask_target_name(existing: set) -> tuple:
        """Asks for a valid target name; returns (name, replace)."""
        default = next((n for n in ("production", "staging") if n not in existing), None)
        extra = {"default": default} if default else {}
        while True:
            name = Prompt.ask("[bold]Target name[/bold]", **extra).strip()
            if not TARGET_NAME_RE.fullmatch(name):
                console.print("[red]Use letters, digits, '-' or '_'.[/red]")
                continue
            if name not in existing:
                return name, False
            if Confirm.ask(f"Target '{name}' already exists. Reconfigure it?", default=False):
                return name, True

    def _configure_target(self, existing: Optional[set] = None) -> Optional[tuple]:
        """
        Configures a deployment target interactively

        Returns:
            Tuple (target_name, configuration, replace) or None if cancelled
        """
        console.print()

        target_name, replace = self._ask_target_name(existing or set())

        target_type = questionary.select(
            "Deployment type:",
            choices=[
                questionary.Choice("VPS (Docker)", value="vps_docker"),
                questionary.Choice("VPS (Native)", value="vps_native"),
                questionary.Choice("Odoo.sh", value="odoo-sh"),
            ],
            style=custom_style,
        ).ask()

        if not target_type:
            return None

        if target_type in ["vps_docker", "vps_native"]:
            name, data = self._configure_vps_target(target_name, target_type)
        else:
            name, data = self._configure_odoo_sh_target(target_name)
        return name, data, replace

    def _configure_vps_target(self, target_name: str, target_type: str) -> tuple:
        """
        Configures a VPS target

        Args:
            target_name: Name of the target
            target_type: vps_docker or vps_native

        Returns:
            Tuple (name, configuration)
        """
        console.print("\n[bold cyan]🖥️  VPS Configuration[/bold cyan]")

        # SSH connection
        host = Prompt.ask("Server hostname or IP")
        port = Prompt.ask("SSH port", default="22")
        user = Prompt.ask("SSH username", default="odoo")

        use_key = Confirm.ask("Use SSH key authentication?", default=True)

        if use_key:
            ssh_key = self._ask_ssh_key()
            connection = {"host": host, "port": int(port), "user": user, "ssh_key": ssh_key}
        else:
            console.print("[yellow]⚠️  Password will be requested at deploy time[/yellow]")
            connection = {
                "host": host,
                "port": int(port),
                "user": user,
                "password": "${VPS_PASSWORD}",  # Environment variable
            }

        # Type-specific configuration
        deployment_type = "docker" if target_type == "vps_docker" else "native"

        config = {"type": "vps", "enabled": True, "connection": connection, "deployment_type": deployment_type}

        if deployment_type == "docker":
            console.print("\n[bold]Docker Configuration[/bold]")
            container_name = Prompt.ask("Odoo container name", default="odoo")
            compose_path = Prompt.ask("Docker compose path", default="/opt/odoo")
            addons_mount = Prompt.ask("Addons mount path", default="/mnt/extra-addons")

            config["docker"] = {"container_name": container_name, "compose_path": compose_path, "addons_mount": addons_mount}
        else:
            console.print("\n[bold]Native Installation Configuration[/bold]")
            odoo_path = Prompt.ask("Odoo installation path", default="/opt/odoo")
            addons_path = Prompt.ask("Custom addons path", default="/opt/odoo/custom_addons")
            service_name = Prompt.ask("System service name", default="odoo")

            config["native"] = {"odoo_path": odoo_path, "addons_path": addons_path, "service_name": service_name}

        # Post-deploy actions
        console.print("\n[bold]Post-Deploy Actions[/bold]")
        restart = Confirm.ask("Restart Odoo after deploy?", default=True)
        update = Confirm.ask("Update modules automatically?", default=True)

        config["post_deploy"] = {
            "restart_service": restart,
            "update_modules": update,
            "run_tests": False,
            "custom_commands": [],
        }

        return (target_name, config)

    @staticmethod
    def _ask_ssh_key() -> str:
        """Pick a key from ~/.ssh/, the way `rkd init` and `rkd instance init` do.

        A free-text prompt took a bare name and wrote it unchanged, which the
        deployer then read as a relative path (#314).
        """
        available_keys = list_private_keys()
        if not available_keys:
            console.print("[yellow]⚠ No SSH keys found in ~/.ssh/[/yellow]")
            console.print("[dim]Generate one with: ssh-keygen -t ed25519[/dim]")
            return Prompt.ask("SSH key path (full)", default="~/.ssh/id_rsa")

        console.print(f"[dim]Found {len(available_keys)} key(s) in ~/.ssh/[/dim]")
        selected = questionary.select(
            "Select the SSH key configured on this server:", choices=available_keys, style=custom_style
        ).ask()
        if not selected:
            return Prompt.ask("SSH key path (full)", default="~/.ssh/id_rsa")
        return f"~/.ssh/{selected}"

    def _configure_odoo_sh_target(self, target_name: str) -> tuple:
        """
        Configures an Odoo.sh target

        Args:
            target_name: Name of the target

        Returns:
            Tuple (name, configuration)
        """
        console.print("\n[bold cyan]☁️  Odoo.sh Configuration[/bold cyan]")

        project_id = Prompt.ask("Odoo.sh project ID")
        branch = Prompt.ask("Git branch", default="development or staging")

        use_api = Confirm.ask("Use Odoo.sh API?", default=False)

        config = {
            "type": "odoo-sh",
            "enabled": True,
            "odoo_sh": {"project_id": project_id, "branch": branch},
            "structure": {"custom_addons_path": ".."},
            "post_deploy": {"wait_for_build": True, "open_browser": False},
        }

        if use_api:
            console.print("[yellow]⚠️  API token should be set as environment variable: ODOO_SH_TOKEN[/yellow]")
            config["odoo_sh"]["api_token"] = "${ODOO_SH_TOKEN}"
        else:
            git_remote = Prompt.ask("Git remote name", default="origin")
            git_url = Prompt.ask("Git repository URL")

            config["odoo_sh"]["git_remote"] = git_remote
            config["odoo_sh"]["git_url"] = git_url

        # Protection for production
        if "production" in target_name.lower():
            console.print("\n[yellow]⚠️  Production environment detected[/yellow]")
            require_confirm = Confirm.ask("Require explicit confirmation for this target?", default=True)
            require_tag = Confirm.ask("Only allow tagged releases?", default=True)

            config["require_confirmation"] = require_confirm
            config["require_git_tag"] = require_tag

        return (target_name, config)

    def add_target(self, target_name: str, target_config: Dict, *, replace: bool = False):
        """Adds a target, keeping the existing ones; creates the file if missing."""
        config = self.load() if self.config_exists() else self.get_default_config()
        self.save(with_target(config, target_name, target_config, replace=replace))

    def remove_target(self, target_name: str) -> bool:
        """Removes a target and its stored password; returns whether a password file was deleted."""
        self.save(without_target(self.load(), target_name))
        if not TARGET_NAME_RE.fullmatch(target_name):
            return False
        secret = self.config_dir / "secrets" / f"vps_{target_name}.env"
        if secret.exists():
            secret.unlink()
            return True
        return False

    def get_target(self, target_name: str) -> Optional[Dict]:
        """
        Gets configuration of a specific target

        Args:
            target_name: Name of the target

        Returns:
            Target configuration or None if not found
        """
        config = self.load()
        return config.get("targets", {}).get(target_name)

    def list_targets(self) -> List[str]:
        """
        Lists all configured targets

        Returns:
            List of target names
        """
        config = self.load()
        return list(config.get("targets", {}).keys())

    def create_from_template(self, template_name: str = "basic"):
        """
        Creates configuration from predefined template

        Args:
            template_name: Template name (basic, advanced)
        """
        templates = {"basic": self._get_basic_template(), "advanced": self._get_advanced_template()}

        config = templates.get(template_name, templates["basic"])
        self.save(config)

    def _get_basic_template(self) -> Dict:
        """Basic template with one VPS Docker"""
        config = self.get_default_config()
        config["targets"] = {
            "production": {
                "type": "vps",
                "enabled": True,
                "connection": {"host": "your-server.com", "port": 22, "user": "odoo", "ssh_key": "~/.ssh/id_rsa"},
                "deployment_type": "docker",
                "docker": {"container_name": "odoo", "compose_path": "/opt/odoo", "addons_mount": "/mnt/extra-addons"},
                "post_deploy": {"restart_service": True, "update_modules": True, "run_tests": False, "custom_commands": []},
            }
        }
        return config

    def _get_advanced_template(self) -> Dict:
        """Advanced template with multiple targets"""
        config = self.get_default_config()
        config["targets"] = {
            "staging": {
                "type": "vps",
                "enabled": True,
                "connection": {"host": "staging.example.com", "port": 22, "user": "odoo", "ssh_key": "~/.ssh/id_rsa"},
                "deployment_type": "docker",
                "docker": {"container_name": "odoo", "compose_path": "/opt/odoo", "addons_mount": "/mnt/extra-addons"},
                "post_deploy": {"restart_service": True, "update_modules": True, "run_tests": False},
            },
            "production": {
                "type": "vps",
                "enabled": True,
                "connection": {"host": "production.example.com", "port": 22, "user": "odoo", "ssh_key": "~/.ssh/id_rsa"},
                "deployment_type": "docker",
                "docker": {"container_name": "odoo", "compose_path": "/opt/odoo", "addons_mount": "/mnt/extra-addons"},
                "require_confirmation": True,
                "post_deploy": {"restart_service": True, "update_modules": True, "run_tests": False},
            },
            "odoo_sh_test": {
                "type": "odoo-sh",
                "enabled": True,
                "odoo_sh": {
                    "project_id": "my-project",
                    "branch": "test",
                    "git_remote": "odoo-sh",
                    "git_url": "git@github.com:username/odoo-sh-project.git",
                },
                "structure": {"custom_addons_path": "custom_addons"},
                "post_deploy": {"wait_for_build": True, "open_browser": False},
            },
        }
        return config
