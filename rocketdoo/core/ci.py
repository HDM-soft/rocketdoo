"""Names of the generated CI workflow, shared by `rkd ci` and the GUI."""

from pathlib import Path

WORKFLOW_RELATIVE_PATH = Path(".github") / "workflows" / "rkd-ci.yml"
INSTALL_TRIGGERS = ("pull_request", "push", "manual", "never")
DEFAULT_INSTALL_TRIGGER = "pull_request"
