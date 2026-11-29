import posixpath
import re
from pathlib import Path

import yaml

from rocketdoo.core.addons_path import CONTAINER_ADDONS_ROOT
from rocketdoo.core.odoo_conf import COLLAPSED, merge_managed, read_addons_path, write_addons_path


def generate_gitman_yaml(output_path, sources=None, location="external_addons"):
    """
    Generates a gitman.yaml file with correct structure and indentation.
    Each repository has its own dependency installation script.
    """
    if sources is None:
        sources = []

    # Add the script to each individual repository
    sources_with_scripts = []
    for source in sources:
        repo_config = {
            "repo": source["repo"],
            "name": source["name"],
            "rev": source["rev"],
            "type": source["type"],
            "scripts": ["sh /usr/lib/python3/dist-packages/odoo/install_dependencies.sh"],
        }
        sources_with_scripts.append(repo_config)

    config = {"location": location, "sources": sources_with_scripts, "default_group": "", "groups": []}

    yaml_text = yaml.safe_dump(config, sort_keys=False, default_flow_style=False, indent=2)

    # Manual fix: ensure correct indentation for `scripts`
    yaml_text = yaml_text.replace("scripts:\n  - ", "scripts:\n    - ")

    with open(output_path, "w") as f:
        f.write(yaml_text)

    return output_path


GITMAN_DEFAULT_LOCATION = "gitman_sources"

CONTAINER_ODOO_ROOT = "/usr/lib/python3/dist-packages/odoo"


def _read_gitman(config_path):
    """(location, sources) of a gitman file, or None when it cannot be read.

    Missing, unparseable, empty and non-mapping files are all None: an empty
    file is what an interrupted writer leaves, and it is not "zero sources".
    """
    try:
        data = yaml.safe_load(Path(config_path).read_text())
    except (OSError, ValueError, yaml.YAMLError):
        return None
    if not isinstance(data, dict):
        return None
    sources = data.get("sources")
    sources = [s for s in sources if isinstance(s, dict)] if isinstance(sources, list) else []
    return data.get("location") or GITMAN_DEFAULT_LOCATION, sources


def gitman_location(config_path):
    """The `location` a readable gitman file declares, or None."""
    parsed = _read_gitman(config_path)
    return parsed[0] if parsed else None


def _tolerant(config_path):
    return _read_gitman(config_path) or (GITMAN_DEFAULT_LOCATION, [])


def gitman_repos(config_path):
    """Repository URLs declared by a gitman file; [] if it is unreadable."""
    return [s["repo"] for s in _tolerant(config_path)[1] if isinstance(s.get("repo"), str) and s["repo"]]


def gitman_has_scripts(config_path):
    """True when any source declares `scripts:`."""
    return any(s.get("scripts") for s in _tolerant(config_path)[1])


_SSH_HOST = re.compile(r"^(?:ssh://(?:[^@/]+@)?|[^@/:]+@)([A-Za-z0-9.-]+)[:/]")


def gitman_ssh_hosts(config_path):
    """Hosts reached over SSH, whose keys the build must know in advance."""
    hosts = (_SSH_HOST.match(url) for url in gitman_repos(config_path))
    return list(dict.fromkeys(m.group(1) for m in hosts if m))


def _gitman_name(repo):
    return repo.split("/")[-1].split(".")[0]


def _module_paths(location, sources, root):
    paths = []
    for source in sources:
        repo = source.get("repo")
        name = source.get("name") or (_gitman_name(repo) if isinstance(repo, str) else "")
        if not isinstance(name, str) or not name or any(c in name for c in ",\r\n"):
            continue
        base = posixpath.normpath(posixpath.join(root, str(location)))
        path = posixpath.normpath(posixpath.join(base, name))
        if posixpath.dirname(path) == base:
            paths.append(path)
    return paths


def gitman_module_paths(config_path, root):
    """
    Addons paths that `gitman install` leaves under `root`, one per source.

    `location` falls back to "gitman_sources", the default of gitman 1.4.0
    (the version the instance Dockerfile pins; Config.__init__), and not to
    the "external_addons" that rkd writes: the file belongs to the user. A
    source without `name` is named as gitman does (Source._infer_name: what
    precedes the first dot of the last path segment), which is not what
    extract_repo_name_from_url returns for `addons.v2.git`. A name with a
    comma or a line break is dropped: addons_path is one line of
    comma-separated entries. A missing, unreadable or source-less file gives [].
    """
    location, sources = _tolerant(config_path)
    return _module_paths(location, sources, root)


def sync_odoo_conf_with_gitman(odoo_conf_path, gitman_config_path):
    """Make the addons_path entries under gitman's location match the gitman file.

    Returns (action, changes) with the vocabulary of
    addons_path.ensure_addons_path():
        "missing" - odoo.conf does not exist, nothing written.
        "skipped" - the gitman file is unreadable, or its `location` is absolute or would make
                    the managed block swallow Odoo's own directories; nothing
                    written, changes holds the reason.
        "ok"      - addons_path already said exactly this.
        "updated" - rewritten; changes lists "+path" and "-path" entries, or
                    COLLAPSED when only the option's layout changed.
        "failed"  - odoo.conf could not be read or written; changes holds the reason.

    The managed block is what hangs from the root the gitman file declares, so
    a source removed from the file is pruned and every other entry keeps its
    place. An unreadable file is not an empty one: treating it as such would
    wipe the block on a half-written YAML.
    """
    odoo_conf_path = Path(odoo_conf_path)
    if not odoo_conf_path.exists():
        return "missing", []

    parsed = _read_gitman(gitman_config_path)
    if parsed is None:
        return "skipped", [f"{gitman_config_path} is missing or unreadable"]

    location, sources = parsed
    root = posixpath.normpath(posixpath.join(CONTAINER_ODOO_ROOT, str(location)))
    # A root equal to, or above, extra-addons (which holds Odoo's own directories
    # and the block ensure_addons_path() manages) would claim them as its own and
    # the prune would empty the addons_path. An absolute location makes join()
    # drop the prefix, so the root could be anywhere.
    if posixpath.isabs(str(location)) or root == "/" or f"{CONTAINER_ADDONS_ROOT}/".startswith(f"{root}/"):
        return "skipped", [f"gitman location {location!r} resolves to {root}"]

    desired = _module_paths(location, sources, CONTAINER_ODOO_ROOT)
    try:
        entries, changes = merge_managed(
            read_addons_path(odoo_conf_path), desired, lambda path: posixpath.dirname(path) == root
        )
        written = write_addons_path(odoo_conf_path, entries)
    except (OSError, ValueError) as error:
        return "failed", [str(error)]

    if not written:
        return "ok", []
    return "updated", changes or [COLLAPSED]


# (line the old template emitted commented out, pattern that recognizes it active).
# The pattern only rejects a commented line, it does not anchor on COPY or RUN: the
# current template copies the gitman file alongside other sources and runs `gitman
# install` on a continuation line of a shell conditional, so neither keyword opens
# the line that carries it.
_GITMAN_DOCKERFILE_LINES = (
    ("COPY ./gitman.yaml /usr/lib/python3/dist-packages/odoo/", r"^(?!\s*#).*gitman\.yam"),
    ("RUN gitman install -r /usr/lib/python3/dist-packages/odoo/", r"^(?!\s*#).*gitman install"),
)


def _missing(lines):
    """The lines of _GITMAN_DOCKERFILE_LINES that none of `lines` already carries."""
    return [exact for exact, pattern in _GITMAN_DOCKERFILE_LINES if not any(re.search(pattern, line) for line in lines)]


def enable_gitman_in_dockerfile(dockerfile_path):
    """Make the project Dockerfile run gitman at build time.

    Uncomments the two lines the old template emitted commented out. That
    template rendered once, at `rkd init`, so a project created without
    third-party repos never installs gitman however many repos are added later.

    Returns:
        "ok"      - both lines are already active (the current template emits
                    them unconditionally); nothing is written.
        "patched" - both lines were activated and the file was rewritten.
        "manual"  - the Dockerfile is missing, unreadable, or would not end up
                    with both lines active; nothing is written, because half a
                    build recipe is worse than an untouched one.
    """
    dockerfile_path = Path(dockerfile_path)
    try:
        with dockerfile_path.open(encoding="utf-8", newline="") as handle:
            lines = handle.read().splitlines(keepends=True)
    except (OSError, ValueError):
        return "manual"

    if not _missing(lines):
        return "ok"

    commented = {f"#{exact}": exact for exact, _ in _GITMAN_DOCKERFILE_LINES}
    patched = [
        line.replace(stripped, commented[stripped], 1) if (stripped := line.strip()) in commented else line for line in lines
    ]

    if _missing(patched):
        return "manual"
    try:
        with dockerfile_path.open("w", encoding="utf-8", newline="") as handle:
            handle.write("".join(patched))
    except OSError:
        return "manual"
    return "patched"


def missing_gitman_dockerfile_lines(dockerfile_path):
    """The Dockerfile lines enable_gitman_in_dockerfile() could not find active."""
    try:
        lines = Path(dockerfile_path).read_text().splitlines()
    except (OSError, ValueError):
        lines = []
    return _missing(lines)


def extract_repo_name_from_url(url):
    """
    Extracts the repository name from a Git URL.

    Examples:
        https://github.com/ingadhoc/odoo-argentina.git -> odoo-argentina
        https://gitlab.com/user/my-repo -> my-repo
    """
    # Get the last part of the URL
    url = url.rstrip("/")
    repo_name_with_ext = url.split("/")[-1]

    # Remove .git extension if it exists
    if repo_name_with_ext.endswith(".git"):
        repo_name = repo_name_with_ext[:-4]
    else:
        repo_name = repo_name_with_ext

    # Return the name as-is (keep hyphens)
    return repo_name


def detect_repo_type(url):
    """
    Detects the repository type based on the URL.
    Returns 'git' by default.
    """
    url_lower = url.lower()

    if ".git" in url_lower or "github.com" in url_lower or "gitlab.com" in url_lower or "bitbucket.org" in url_lower:
        return "git"

    # You can add more types if needed (svn, hg, etc.)
    return "git"
