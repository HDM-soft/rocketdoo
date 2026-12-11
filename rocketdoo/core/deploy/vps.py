"""
RocketDoo Deploy - VPS Deployer
Deploys Odoo modules to VPS servers (Docker or Native)
"""

import shlex
import shutil
import stat
import subprocess
from datetime import datetime, timezone
from getpass import getpass
from pathlib import Path
from typing import Dict, List, Optional

from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn

from rocketdoo.core.ssh_manager import check_sshpass, env_ref_name, resolve_env_ref, resolve_key_path, sshpass_wrap

from .base import BaseDeployer, DeploymentResult
from .module_packager import ModulePackager

console = Console()


class VPSDeployer(BaseDeployer):
    """
    Deployer for VPS servers

    Supports both Docker and Native Odoo installations
    Uses SSH/SCP for file transfer and remote command execution
    Supports both SSH key and password authentication
    """

    def __init__(self, target_name: str, config: Dict, project_path: Path, deploy_config: Optional[Dict] = None):
        """
        Initialize VPS deployer

        Args:
            target_name: Name of the target
            config: VPS configuration from deploy.yaml
            project_path: Root path of the project
            deploy_config: Whole deploy.yaml, used for sections the target does not declare
        """
        super().__init__(target_name, config, project_path, deploy_config)

        # Extract connection config
        self.connection = config.get("connection", {})
        self.host = self.connection.get("host")
        self.port = self.connection.get("port", 22)
        self.user = self.connection.get("user")

        # Authentication credentials
        self.ssh_key = resolve_key_path(self.connection.get("ssh_key") or "")
        self.password = self.connection.get("password")

        # Determine authentication method by presence
        if self.ssh_key and self.password:
            raise ValueError("Invalid configuration: both ssh_key and password defined")

        if self.ssh_key:
            self.auth_method = "ssh_key"
        elif self.password:
            self.auth_method = "password"
        else:
            self.auth_method = None

        # Resolve environment variables in password
        env_var = env_ref_name(self.password) if self.password else None
        if env_var:
            self.password = resolve_env_ref(self.password)
            if not self.password:
                console.print(f"[yellow]Warning: Environment variable {env_var} not set[/yellow]")

        # Deployment type (docker or native)
        self.deployment_type = config.get("deployment_type", "docker")

        # Type-specific config
        if self.deployment_type == "docker":
            self.docker_config = config.get("docker", {})
            self.container_name = self.docker_config.get("container_name", "odoo")
            self.compose_path = self.docker_config.get("compose_path", "/opt/odoo")
            self.addons_mount = self.docker_config.get("addons_mount", "/mnt/extra-addons")
        else:
            self.native_config = config.get("native", {})
            self.odoo_path = self.native_config.get("odoo_path", "/opt/odoo")
            self.remote_addons_path = self.native_config.get("addons_path", "/opt/odoo/custom_addons")
            self.service_name = self.native_config.get("service_name", "odoo")

        # Post-deploy config
        self.post_deploy_config = config.get("post_deploy", {})

        self._backup_dir: Optional[str] = None
        self._backup_modules: List[str] = []

        # Module packager
        exclude_patterns = self._section("modules").get("exclude_patterns", [])
        self.packager = ModulePackager(project_path, exclude_patterns)

        # Ask for password interactively if required and not set
        if self.auth_method == "password" and not self.password:
            console.print("[yellow]🔐 VPS password not found. Please enter it below.[/yellow]")
            self.password = getpass("VPS Password: ")

            if not self.password:
                raise ValueError("Password authentication selected but no password provided")

            # Persist password locally (secure storage)
            secrets_dir = self.project_path / ".rkd" / "secrets"
            secrets_dir.mkdir(parents=True, exist_ok=True)

            secret_file = secrets_dir / f"vps_{self.target_name}.env"

            secret_file.write_text(f"VPS_PASSWORD={self.password}\n")
            secret_file.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 600

            console.print(f"[green]✔ Password stored securely at {secret_file}[/green]")

    @property
    def _sshpass_password(self) -> str | None:
        """The password to feed sshpass, or None when authenticating with a key."""
        return self.password if self.auth_method == "password" else None

    def validate_config(self) -> List[str]:
        """
        Validate VPS configuration

        Returns:
            List of configuration errors
        """
        errors = []

        # Validate connection
        if not self.host:
            errors.append("Missing 'connection.host'")
        if not self.user:
            errors.append("Missing 'connection.user'")

        # Validate authentication method
        if not self.auth_method:
            errors.append("No authentication method defined (ssh_key or password required)")

        # Validate authentication credentials
        if self.auth_method == "ssh_key":
            if not self.ssh_key:
                errors.append("SSH key authentication selected but 'ssh_key' not configured")
            elif not Path(self.ssh_key).exists():
                errors.append(f"SSH key not found: {self.ssh_key}")
        elif self.auth_method == "password":
            if not self.password:
                errors.append("Password authentication selected but 'password' not configured or environment variable not set")
            elif not check_sshpass():
                errors.append("Password authentication requires 'sshpass'. Install it with: sudo apt install sshpass")

        target = self._target_path()
        if target and not target.startswith("/"):
            errors.append(f"Addons path must be absolute, got '{target}'")

        if self._section("backup").get("enabled", True):
            root = self._section("backup").get("path") or ""
            if root.startswith("~"):
                errors.append(f"'backup.path' must not start with '~', got '{root}'")
            try:
                self._backup_settings()
            except ValueError as e:
                errors.append(str(e))

        # Validate type-specific config
        if self.deployment_type == "docker":
            if not self.container_name:
                errors.append("Missing 'docker.container_name'")
            if not self.addons_mount:
                errors.append("Missing 'docker.addons_mount'")
        elif self.deployment_type == "native":
            if not self.remote_addons_path:
                errors.append("Missing 'native.addons_path'")
        else:
            errors.append(f"Invalid deployment_type: {self.deployment_type}")

        return errors

    def pre_deploy_check(self) -> bool:
        """
        Pre-deployment checks

        Verifies:
        - SSH connectivity
        - Remote paths exist
        - Required commands available
        - Sudo permissions (if needed)

        Returns:
            True if all checks pass
        """
        try:
            # Test SSH connection
            self.log("Testing SSH connection...", "info")
            result = self._run_ssh_command("echo 'Connection successful'")

            if result.returncode != 0:
                self.log(f"SSH connection failed: {result.stderr}", "error")
                return False

            self.log("✓ SSH connection established", "success")

            # Check sudo permissions if using native deployment with restart enabled
            if self.deployment_type == "native" and self.post_deploy_config.get("restart_service", False):
                self.log("Checking sudo permissions...", "info")

                # Test sudo without password (passwordless sudo)
                result = self._run_ssh_command("sudo -n true 2>&1")

                if result.returncode != 0:
                    if self.auth_method == "password":
                        self.log("✓ Sudo requires password (will use authentication password)", "info")
                    else:
                        self.log(
                            "⚠️  Sudo requires password but SSH key authentication is used.\n"
                            "   Configure passwordless sudo for service restart or disable 'restart_service'.\n"
                            "   Run on server: sudo visudo\n"
                            f"   Add: {self.user} ALL=(ALL) NOPASSWD: /bin/systemctl restart {self.service_name}",
                            "warning",
                        )
                        # Don't fail, just warn
                else:
                    self.log("✓ Passwordless sudo available", "success")

            # Check if remote path exists
            if self.deployment_type == "docker":
                remote_path = f"{self.compose_path}"
            else:
                remote_path = self.remote_addons_path

            result = self._run_ssh_command(f"test -d {remote_path} && echo 'exists'")

            if "exists" not in result.stdout:
                self.log(f"Warning: Remote path {remote_path} does not exist", "warning")
                # Try to create it
                self.log(f"Attempting to create {remote_path}...", "info")
                create_result = self._run_ssh_command(f"sudo mkdir -p {remote_path}", use_sudo=True)
                if create_result.returncode != 0:
                    self.log(f"Failed to create remote path: {create_result.stderr}", "error")
                    return False

            # Check Docker if needed
            if self.deployment_type == "docker":
                result = self._run_ssh_command("docker --version")
                if result.returncode != 0:
                    self.log("Docker not found on remote server", "error")
                    return False
                self.log("✓ Docker available", "success")

                # Check if container exists
                result = self._run_ssh_command(f"docker ps -a --filter name={self.container_name} --format '{{{{.Names}}}}'")
                if self.container_name not in result.stdout:
                    self.log(f"Warning: Container '{self.container_name}' not found", "warning")

            return True

        except Exception as e:
            self.log(f"Pre-deploy check failed: {e}", "error")
            return False

    def deploy_modules(self, modules: List[Dict]) -> DeploymentResult:
        """
        Deploy modules to VPS

        Args:
            modules: List of modules to deploy

        Returns:
            DeploymentResult
        """
        try:
            # Prepare modules
            self.log(f"Preparing {len(modules)} modules...", "info")
            temp_dir = self.packager.prepare_modules(modules)

            target_path = self._target_path()

            # Transfer modules
            self.log(f"Transferring modules to {self.host}:{target_path}...", "info")

            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                TaskProgressColumn(),
                console=console,
            ) as progress:
                task = progress.add_task("[cyan]Uploading modules...", total=len(modules))

                for module in modules:
                    module_name = module["name"]
                    local_path = temp_dir / module_name
                    remote_module_path = f"{target_path}/{module_name}"

                    # Upload module
                    success = self._upload_directory(local_path, remote_module_path)

                    if not success:
                        return DeploymentResult(success=False, message=f"Failed to upload module: {module_name}")

                    # Mark as managed by RocketDoo
                    self._run_ssh_command(f"touch {remote_module_path}/.rkd_managed")

                    progress.update(task, advance=1)

            # Clean up temp directory
            shutil.rmtree(temp_dir)

            self.log("✓ All modules transferred successfully", "success")

            return DeploymentResult(
                success=True, message="Modules deployed successfully", details={"modules": [m["name"] for m in modules]}
            )

        except Exception as e:
            self.log(f"Deployment failed: {e}", "error")
            return DeploymentResult(success=False, message=f"Deployment error: {e}")

    def _target_path(self) -> str:
        """Remote directory where the modules live"""
        return self.addons_mount if self.deployment_type == "docker" else self.remote_addons_path

    def _restart_odoo(self) -> Optional[DeploymentResult]:
        """Restart Odoo; returns the failure result, or None when it worked"""
        if self.deployment_type == "docker":
            result = self._run_ssh_command(f"cd {self.compose_path} && docker-compose restart {self.container_name}")
            if result.returncode != 0:
                self.log(f"Failed to restart container: {result.stderr}", "error")
                return DeploymentResult(success=False, message="Failed to restart Docker container")
        else:
            result = self._run_ssh_command(f"systemctl restart {self.service_name}", use_sudo=True)
            if result.returncode != 0:
                self.log(f"Failed to restart service: {result.stderr}", "error")
                return DeploymentResult(success=False, message="Failed to restart Odoo service")
        return None

    @staticmethod
    def _shell_path(path: str) -> str:
        """Quote a remote path; a relative one is anchored at the SSH user's home"""
        if path.startswith("/"):
            return shlex.quote(path)
        return f'"$HOME"/{shlex.quote(path)}'

    def _backup_settings(self) -> tuple[str, int]:
        """Backup root and keep_last; raises ValueError when keep_last is unusable"""
        backup = self._section("backup")
        root = backup.get("path") or ".rkd/deploy_backups"
        raw = backup.get("keep_last")
        keep_last = 3 if raw is None else raw
        if isinstance(keep_last, bool) or not isinstance(keep_last, int):
            raise ValueError(f"backup.keep_last must be an integer, got {raw!r}")
        return root, max(keep_last, 1)

    def _backup_key(self) -> str:
        return self._target_path().strip("/").replace("/", "_") or "root"

    def _backup_script(self, backup_root: str, stamp: str, modules: List[str], keep_last: int) -> str:
        """Shell script that copies the existing modules aside and prunes older backups"""
        names = " ".join(shlex.quote(m) for m in modules)
        return "\n".join(
            [
                "set -e",
                f"T={shlex.quote(self._target_path())}",
                f"R={self._shell_path(backup_root)}/{shlex.quote(self._backup_key())}",
                f'B="$R"/{shlex.quote(stamp)}',
                'mkdir -p "$R"',
                'mkdir "$B"',
                f"for m in {names}; do",
                '  if [ -d "$T/$m" ]; then cp -a "$T/$m" "$B/$m"; fi',
                "done",
                f'ls -1 "$R" | grep -vxF {shlex.quote(stamp)} | sort -r | tail -n +{keep_last} '
                '| while IFS= read -r d; do rm -rf "$R/$d"; done',
            ]
        )

    def _restore_script(self, backup_dir: str, modules: List[str]) -> str:
        """Shell script that puts the backed up modules back and removes the new ones"""
        names = " ".join(shlex.quote(m) for m in modules)
        return "\n".join(
            [
                "set -e",
                f"T={shlex.quote(self._target_path())}",
                f"B={self._shell_path(backup_dir)}",
                '[ -d "$B" ] || { echo "backup missing: $B" >&2; exit 1; }',
                f"for m in {names}; do",
                '  rm -rf "$T/$m"',
                '  if [ -d "$B/$m" ]; then cp -a "$B/$m" "$T/$m"; fi',
                "done",
            ]
        )

    @staticmethod
    def _sh(script: str) -> str:
        return f"sh -c {shlex.quote(script)}"

    def create_backup(self, modules: List[Dict]) -> bool:
        """
        Copy the modules that already exist on the server to a backup directory

        Returns:
            True if the backup was taken
        """
        try:
            root, keep_last = self._backup_settings()
        except ValueError as e:
            self.log(f"Error creating remote backup: {e}", "error")
            return False
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        names = [m["name"] for m in modules]
        script = self._backup_script(root, stamp, names, keep_last)

        try:
            result = self._run_ssh_command(self._sh(script))
        except Exception as e:
            self.log(f"Error creating remote backup: {e}", "error")
            return False

        if result.returncode != 0:
            self.log(f"Error creating remote backup: {result.stderr}", "error")
            return False

        self._backup_dir = f"{root.rstrip('/')}/{self._backup_key()}/{stamp}"
        self._backup_modules = names
        self.log(f"Remote backup at {self._backup_dir}", "success")
        return True

    def post_deploy_actions(self) -> DeploymentResult:
        """
        Execute post-deployment actions

        Actions:
        - Restart Odoo service/container
        - Update modules
        - Run custom commands

        Returns:
            DeploymentResult
        """
        try:
            # Restart service
            if self.post_deploy_config.get("restart_service", False):
                self.log("Restarting Odoo service...", "info")

                restart_failure = self._restart_odoo()
                if restart_failure is not None:
                    return restart_failure

                self.log("✓ Service restarted", "success")

            # Update modules
            if self.post_deploy_config.get("update_modules", False):
                self.log("Updating modules in Odoo...", "info")

                if self.deployment_type == "docker":
                    # Update via Docker exec
                    update_cmd = f"docker exec {self.container_name} odoo-bin -c /etc/odoo/odoo.conf -u all --stop-after-init"
                else:
                    # Update via direct command
                    python_env = self.native_config.get("python_env", "python3")
                    update_cmd = (
                        f"{python_env} {self.odoo_path}/odoo-bin -c {self.odoo_path}/odoo.conf -u all --stop-after-init"
                    )

                result = self._run_ssh_command(update_cmd)

                if result.returncode != 0:
                    self.log(f"Warning: Module update had issues: {result.stderr}", "warning")
                else:
                    self.log("✓ Modules updated", "success")

            # Run custom commands
            custom_commands = self.post_deploy_config.get("custom_commands", [])
            if custom_commands:
                self.log(f"Running {len(custom_commands)} custom commands...", "info")

                for cmd in custom_commands:
                    self.log(f"Executing: {cmd}", "info")
                    result = self._run_ssh_command(cmd)

                    if result.returncode != 0:
                        self.log(f"Command failed: {result.stderr}", "warning")
                    else:
                        self.log("✓ Command completed", "success")

            return DeploymentResult(success=True, message="Post-deploy actions completed")

        except Exception as e:
            self.log(f"Post-deploy actions failed: {e}", "error")
            return DeploymentResult(success=False, message=f"Post-deploy error: {e}")

    def _run_ssh_command(self, command: str, timeout: int = 300, use_sudo: bool = False) -> subprocess.CompletedProcess:
        """
        Execute command on remote server via SSH

        Args:
            command: Command to execute
            timeout: Command timeout in seconds
            use_sudo: If True, prepend sudo to command and handle password if needed

        Returns:
            CompletedProcess with result
        """
        # Handle sudo with password authentication. The password never touches
        # the command string: it travels through the stdin of subprocess.run,
        # which ssh forwards over the encrypted channel to the remote sudo -S.
        # This keeps the password out of `ps aux` on both ends and, unlike the
        # old `echo '{password}' | sudo -S` interpolation, means the password's
        # content can never alter the structure of the remote command.
        # The password goes to sudo's stdin, so a remote command that reads
        # stdin itself cannot be run with use_sudo=True: it would consume the
        # password line. Today none of the callers do (the only two are
        # `mkdir` and `systemctl restart`).
        sudo_input = None
        if use_sudo:
            if self.auth_method == "password" and self.password:
                command = f"sudo -S -p '' {command}"
                # Only the first line reaches sudo; a multi-line password would
                # leave the rest in the remote command's stdin.
                sudo_input = self.password.splitlines()[0] + "\n" if self.password else None
            else:
                # Try passwordless sudo or rely on SSH key having sudo access
                command = f"sudo {command}"

        ssh_cmd = ["ssh"]

        # Add SSH options
        ssh_cmd.extend(["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-p", str(self.port)])

        # Add authentication based on method
        if self.auth_method == "ssh_key" and self.ssh_key:
            key_path = self.ssh_key
            ssh_cmd.extend(["-i", key_path])

        # Add user@host
        ssh_cmd.append(f"{self.user}@{self.host}")

        # Add command
        ssh_cmd.append(command)

        ssh_cmd, env = sshpass_wrap(self._sshpass_password, ssh_cmd)

        # Execute
        try:
            result = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=timeout, env=env, input=sudo_input)
            return result
        except FileNotFoundError as e:
            if "sshpass" in str(e):
                self.log("Error: 'sshpass' not found. Install it with: sudo apt install sshpass", "error")
                raise
            raise

    def _upload_directory(self, local_path: Path, remote_path: str) -> bool:
        """
        Upload directory to remote server using rsync

        Args:
            local_path: Local directory to upload
            remote_path: Remote destination path

        Returns:
            True if successful
        """
        try:
            # Build rsync command
            rsync_cmd = ["rsync", "-avz", "--delete"]

            # Add SSH options based on auth method
            ssh_opts = f"-p {self.port} -o StrictHostKeyChecking=no"

            if self.auth_method == "ssh_key" and self.ssh_key:
                key_path = self.ssh_key
                ssh_opts += f" -i {key_path}"

            rsync_cmd.extend(["-e", f"ssh {ssh_opts}"])

            # Add source and destination
            rsync_cmd.append(f"{local_path}/")
            rsync_cmd.append(f"{self.user}@{self.host}:{remote_path}/")

            rsync_cmd, env = sshpass_wrap(self._sshpass_password, rsync_cmd)

            # Execute rsync
            result = subprocess.run(rsync_cmd, capture_output=True, text=True, timeout=600, env=env)

            if result.returncode != 0:
                self.log(f"rsync failed: {result.stderr}", "error")
                return False

            return True

        except subprocess.TimeoutExpired:
            self.log("Upload timeout exceeded", "error")
            return False
        except FileNotFoundError as e:
            if "sshpass" in str(e):
                self.log("Error: 'sshpass' not found. Install it with: sudo apt install sshpass", "error")
            else:
                self.log(f"Upload error: {e}", "error")
            return False
        except Exception as e:
            self.log(f"Upload error: {e}", "error")
            return False

    def _upload_file_scp(self, local_path: Path, remote_path: str) -> bool:
        """
        Upload single file using SCP (fallback if rsync not available)

        Args:
            local_path: Local file to upload
            remote_path: Remote destination path

        Returns:
            True if successful
        """
        try:
            scp_cmd = ["scp"]

            # Add SSH options
            scp_cmd.extend(["-o", "StrictHostKeyChecking=no", "-P", str(self.port)])

            # Add authentication based on method
            if self.auth_method == "ssh_key" and self.ssh_key:
                key_path = self.ssh_key
                scp_cmd.extend(["-i", key_path])

            # Add source and destination
            scp_cmd.append(str(local_path))
            scp_cmd.append(f"{self.user}@{self.host}:{remote_path}")

            scp_cmd, env = sshpass_wrap(self._sshpass_password, scp_cmd)

            # Execute
            result = subprocess.run(scp_cmd, capture_output=True, text=True, timeout=300, env=env)

            return result.returncode == 0

        except Exception as e:
            self.log(f"SCP upload error: {e}", "error")
            return False

    def rollback(self) -> DeploymentResult:
        """
        Roll the modules back to the remote backup taken before the deploy

        Returns:
            DeploymentResult
        """
        if self._backup_dir is None:
            self.log("No remote backup was taken: nothing was reverted on the server", "warning")
            return DeploymentResult(success=False, message="No remote backup to restore")

        try:
            self.log("Initiating rollback...", "warning")
            result = self._run_ssh_command(self._sh(self._restore_script(self._backup_dir, self._backup_modules)))
            if result.returncode != 0:
                self.log(f"Rollback failed: {result.stderr}", "error")
                return DeploymentResult(success=False, message="Rollback failed")

            if self.post_deploy_config.get("restart_service", False):
                restart_failure = self._restart_odoo()
                if restart_failure is not None:
                    return restart_failure

            message = f"Rollback completed: restored {len(self._backup_modules)} module(s) from {self._backup_dir}"
            self.log(message, "success")
            return DeploymentResult(success=True, message=message)

        except Exception as e:
            self.log(f"Rollback failed: {e}", "error")
            return DeploymentResult(success=False, message=f"Rollback error: {e}")
