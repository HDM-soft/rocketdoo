"""
RocketDoo Deploy - Base Deployer
Abstract base class for all deployers
"""

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from rich.console import Console

from rocketdoo.core import history
from rocketdoo.core.models import DeploymentResult

console = Console()


class BaseDeployer(ABC):
    """
    Abstract base class for deployers

    Each deployment type (VPS, Odoo.sh, etc) inherits from this class
    and implements the abstract methods.
    """

    def __init__(self, target_name: str, config: Dict, project_path: Path, deploy_config: Optional[Dict] = None):
        """
        Initialize the deployer

        Args:
            target_name: Name of the target (e.g., 'vps_production')
            config: Target configuration from deploy.yaml
            project_path: Root path of the project
            deploy_config: Whole deploy.yaml, used for sections the target does not declare
        """
        self.target_name = target_name
        self.config = config
        self.deploy_config = deploy_config or {}
        self.project_path = Path(project_path)
        self.console = console

        # Deployment logs
        self.logs = []

        logging_section = self._section("logging")
        self._log_file = history.log_path(self.project_path, logging_section)
        self._log_threshold = history.LOG_LEVELS.get(str(logging_section.get("level", "info")).lower(), 20)
        if logging_section.get("file") and self._log_file is None:
            self.console.print("Deploy log disabled: logging.file must be inside the project", style="yellow")

    def _section(self, key: str) -> Dict:
        """Resolve a config section: the target wins over the top level of deploy.yaml"""
        source = self.config if key in self.config else self.deploy_config
        value = source.get(key)
        return value if isinstance(value, dict) else {}

    def log(self, message: str, level: str = "info"):
        """Log a message"""
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.logs.append({"timestamp": timestamp, "level": level, "message": message})

        # Also print to console
        styles = {"info": "cyan", "success": "green", "warning": "yellow", "error": "red"}
        self.console.print(f"[{timestamp}] {message}", style=styles.get(level, "white"))

        if self._log_file and history.LOG_LEVELS.get(level, 20) >= self._log_threshold:
            iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            try:
                history.append_line(self._log_file, f"{iso} {level.upper()} {self.target_name} {history.redact(message)}\n")
            except OSError as exc:
                self._log_file = None
                self.console.print(f"Deploy log disabled: {exc}", style="yellow")

    @abstractmethod
    def validate_config(self) -> List[str]:
        """
        Validate deployer configuration

        Returns:
            List of configuration errors (empty if OK)
        """
        pass

    @abstractmethod
    def pre_deploy_check(self) -> bool:
        """
        Pre-deployment checks (connectivity, permissions, etc)

        Returns:
            True if all checks pass
        """
        pass

    @abstractmethod
    def deploy_modules(self, modules: List[Dict]) -> DeploymentResult:
        """
        Deploy the modules

        Args:
            modules: List of modules to deploy (from ModuleScanner)

        Returns:
            DeploymentResult with the operation result
        """
        pass

    @abstractmethod
    def post_deploy_actions(self) -> DeploymentResult:
        """
        Post-deployment actions (restart, update, etc)

        Returns:
            DeploymentResult with the operation result
        """
        pass

    def rollback(self) -> DeploymentResult:
        """
        Rollback in case of error
        Default reports that nothing can be reverted, subclasses can implement

        Returns:
            DeploymentResult with rollback result
        """
        self.log("Rollback not implemented for this deployer", "warning")
        return DeploymentResult(success=False, message="Rollback not available for this deployer")

    def create_backup(self, modules: List[Dict]) -> bool:
        """
        Create backup of modules before deployment

        Default has no backup step; deployers that can back up override it.

        Args:
            modules: List of modules to backup

        Returns:
            True if backup was successful
        """
        self.log("No backup step for this target type", "info")
        return True

    def validate_modules(self, modules: List[Dict]) -> List[str]:
        """
        Validate modules before deployment

        Args:
            modules: List of modules to validate

        Returns:
            List of errors found
        """
        errors = []
        validations = self._section("validations")

        if not validations:
            return errors

        for module in modules:
            module_name = module["name"]
            module_path = Path(module["full_path"])

            # Validate manifest
            if validations.get("check_manifest", True):
                manifest_path = module_path / "__manifest__.py"
                if not manifest_path.exists():
                    errors.append(f"{module_name}: __manifest__.py not found")

            # Validate Python syntax
            if validations.get("check_python_syntax", True):
                py_files = list(module_path.rglob("*.py"))
                for py_file in py_files:
                    try:
                        with open(py_file, "r", encoding="utf-8") as f:
                            compile(f.read(), str(py_file), "exec")
                    except SyntaxError as e:
                        errors.append(f"{module_name}: Syntax error in {py_file.name}: {e}")

            # Validate XML
            if validations.get("check_xml_syntax", True):
                xml_files = list(module_path.rglob("*.xml"))
                for xml_file in xml_files:
                    try:
                        import xml.etree.ElementTree as ET

                        ET.parse(xml_file)
                    except ET.ParseError as e:
                        errors.append(f"{module_name}: Invalid XML in {xml_file.name}: {e}")

        return errors

    def execute(self, modules: List[Dict]) -> DeploymentResult:
        """
        Execute the complete deployment and record it in the deploy history

        Args:
            modules: List of modules to deploy

        Returns:
            DeploymentResult with final result
        """
        entry = {
            "kind": "modules",
            "target": self.target_name,
            "target_type": self.config.get("type", ""),
            "host": (self.config.get("connection") or {}).get("host", ""),
            "modules": [m["name"] for m in modules],
        }
        with history.recording(self.project_path, entry):
            result = self._execute(modules)
            if not result.success:
                entry["outcome"] = "failed"
            else:
                entry["outcome"] = "partial" if "post_deploy" in result.details else "success"
            entry["message"] = result.message
            if "rollback" in result.details:
                entry["rollback"] = dict(result.details["rollback"])
            return result

    def _execute(self, modules: List[Dict]) -> DeploymentResult:
        self.console.print(f"\n🚀 Starting deployment to: {self.target_name}", style="bold blue")
        self.console.print(f"📦 Modules to deploy: {len(modules)}\n")

        # 1. Validate configuration
        self.log("Validating configuration...", "info")
        config_errors = self.validate_config()
        if config_errors:
            for error in config_errors:
                self.log(f"  ❌ {error}", "error")
            return DeploymentResult(success=False, message="Invalid configuration", details={"errors": config_errors})

        # 2. Validate modules
        self.log("Validating modules...", "info")
        validation_errors = self.validate_modules(modules)
        if validation_errors:
            for error in validation_errors:
                self.log(f"  ❌ {error}", "error")
            return DeploymentResult(success=False, message="Module validation failed", details={"errors": validation_errors})

        # 3. Pre-deploy check
        self.log("Checking connectivity...", "info")
        if not self.pre_deploy_check():
            return DeploymentResult(success=False, message="Pre-deploy check failed")

        # 4. Create backup
        if self._section("backup").get("enabled", True):
            self.log("Creating backup...", "info")
            if not self.create_backup(modules):
                return DeploymentResult(success=False, message="Backup failed")
        else:
            self.log("Backup skipped (disabled)", "info")

        # 5. Deploy
        self.log("Deploying modules...", "info")
        deploy_result = self.deploy_modules(modules)
        if not deploy_result.success:
            self.log("Deployment failed, initiating rollback...", "error")
            rollback_result = self.rollback()
            self.log(f"Rollback: {rollback_result.message}", "info" if rollback_result.success else "error")
            return DeploymentResult(
                success=False,
                message=f"{deploy_result.message}; rollback: {rollback_result.message}",
                details={
                    **deploy_result.details,
                    "rollback": {"success": rollback_result.success, "message": rollback_result.message},
                },
            )

        # 6. Post-deploy
        self.log("Executing post-deploy actions...", "info")
        post_result = self.post_deploy_actions()
        if not post_result.success:
            self.log("Post-deploy failed", "warning")
            # Don't rollback here, modules are already deployed

        details = {"modules_deployed": len(modules), "logs": self.logs}
        if not post_result.success:
            details["post_deploy"] = {"success": False, "message": post_result.message}

        self.console.print("\n✅ Deployment completed successfully!", style="bold green")
        return DeploymentResult(success=True, message=f"Deployment to {self.target_name} completed", details=details)
