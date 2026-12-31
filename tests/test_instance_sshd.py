"""The remote half of the instance operations against a real sshd; only `docker` is faked there."""

import shutil
import subprocess
import time
import uuid

import pytest

from rocketdoo.core.instance import backups
from rocketdoo.core.instance.deployer_docker import DockerInstanceDeployer

pytestmark = pytest.mark.docker

REMOTE_PATH = "/home/rkd/odoo-prod"

DOCKERFILE = """\
FROM alpine:3.20
RUN apk add --no-cache openssh-server rsync bash && ssh-keygen -A \\
 && adduser -D rkd && echo "rkd:$(head -c 18 /dev/urandom | base64)" | chpasswd \\
 && install -d -o rkd -g rkd -m 700 /home/rkd/.ssh \\
 && install -d -o rkd -g rkd /home/rkd/odoo-prod/prod /srv/filestore/odoo_prod \\
 && touch /home/rkd/odoo-prod/prod/docker-compose.yml && echo attachment > /srv/filestore/odoo_prod/file
COPY --chown=rkd:rkd --chmod=600 id_ed25519.pub /home/rkd/.ssh/authorized_keys
COPY --chmod=755 docker /usr/local/bin/docker
CMD ["/usr/sbin/sshd", "-D", "-e"]
"""

FAKE_DOCKER = """\
#!/bin/sh
case "$*" in
  info*) echo /tmp ;;
  "compose ps"*) echo container ;;
  *server_version_num*) echo 160000 ;;
  *pg_database_size*) echo 2048 ;;
  *psql*) echo 1 ;;
  *pg_dump*) printf PGDMPdata ;;
  *pg_restore*) cat > /dev/null ;;
  "compose run"*) tar -czf - -C /srv/filestore odoo_prod ;;
  *" du "*) printf '4\tfilestore\n' ;;
  *) echo "unexpected docker call: $*" >&2; exit 1 ;;
esac
"""


def _docker(*args, timeout=600):
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=True).stdout


@pytest.fixture(scope="module")
def server(tmp_path_factory, docker_available):
    if not docker_available:
        pytest.skip("Docker daemon not available")
    if not all(shutil.which(tool) for tool in ("ssh", "rsync", "ssh-keygen")):
        pytest.skip("ssh, rsync and ssh-keygen are required")
    context = tmp_path_factory.mktemp("sshd")
    key = context / "id_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    (context / "Dockerfile").write_text(DOCKERFILE)
    (context / "docker").write_text(FAKE_DOCKER)
    name = f"rkd-test-sshd-{uuid.uuid4().hex[:8]}"
    try:
        _docker("build", "-q", "-t", name, str(context))
        _docker("run", "-d", "--name", name, "-p", "127.0.0.1::22", name)
        port = int(_docker("port", name, "22/tcp").splitlines()[0].rsplit(":", 1)[1])
        _wait_for_ssh(key, port)
        yield {"key": key, "port": port}
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        subprocess.run(["docker", "rmi", "-f", name], capture_output=True)


def _wait_for_ssh(key, port):
    command = ["ssh", "-p", str(port), "-i", str(key), "-o", "StrictHostKeyChecking=no"]
    command += ["-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=2", "rkd@127.0.0.1", "true"]
    deadline = time.monotonic() + 30
    while subprocess.run(command, capture_output=True).returncode != 0:
        assert time.monotonic() < deadline, "sshd did not answer"
        time.sleep(0.5)


@pytest.fixture
def deployer(server, tmp_path):
    cfg = {
        "type": "docker",
        "vps": {
            "host": "127.0.0.1",
            "port": server["port"],
            "user": "rkd",
            "auth_method": "ssh_key",
            "ssh_key": str(server["key"]),
        },
        "odoo_version": "18.0",
        "odoo_tag": "18.0",
        "db_version": "16",
        "db_user": "odoo_prod",
        "remote_path": REMOTE_PATH,
    }
    return DockerInstanceDeployer("prod", cfg, tmp_path)


def test_ssh_passes_stdin_and_reports_failure(deployer):
    assert deployer._ssh("grep -qx sent", input="sent\n")
    assert not deployer._ssh("exit 7")


def test_ssh_capture_keeps_the_two_streams_apart(deployer):
    rc, out, err = deployer._run_script("echo out; echo err >&2; exit 3\n", timeout=30)

    assert (rc, out) == (3, "out\n")
    # ssh adds its own "known hosts" warning before what the command wrote.
    assert err.endswith("err\n") and "out" not in err


def test_rsync_copies_with_the_requested_permissions(deployer, tmp_path):
    local = tmp_path / "upload"
    local.mkdir()
    (local / "dump").write_text("data")

    assert deployer._rsync(f"{local}/", "/home/rkd/upload/", ["--chmod=D700,F600"])

    _, out, _ = deployer._run_script("cd /home/rkd/upload && stat -c %a . dump && cat dump\n", timeout=30)
    assert out == "700\n600\ndata"


def test_backups_are_created_pruned_and_listed(deployer, monkeypatch):
    ids = ["20270101T000000Z", "20270102T000000Z", "20270103T000000Z"]
    issued = iter(ids)
    monkeypatch.setattr(backups, "new_id", lambda: next(issued))

    for _ in ids:
        assert deployer.create_backup(keep=2), deployer.checks

    found = deployer.list_backups()
    assert [backup["id"] for backup in found] == [ids[2], ids[1]]
    assert all(backup["filestore"] and backup["db_name"] == "odoo_prod" for backup in found)
