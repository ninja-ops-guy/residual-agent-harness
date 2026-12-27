"""Read-only diagnostics and bounded self-update support for RESIDUAL."""
from __future__ import annotations

import json
import ntpath
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from urllib.parse import unquote, urlparse

from .core import ContractError
from .version import current_version

PACKAGE = "residual-agent-harness"
REPOSITORY = "https://github.com/ninja-ops-guy/residual-agent-harness.git"
DEFAULT_BRANCH = "main"
COMMAND_TIMEOUT_S = 120
_HEX_COMMIT = frozenset("0123456789abcdef")
_GIT_TRANSPORT_ENV_ALLOWLIST = frozenset({
    "GIT_ASKPASS",
    "GIT_HTTP_PROXY_AUTHMETHOD",
    "GIT_HTTP_USER_AGENT",
})


@dataclass(frozen=True)
class Installation:
    method: str
    package_path: str
    repo_path: str | None
    editable: bool
    vcs_commit: str | None = None


def _run(argv: list[str], *, cwd: Path | None = None, check: bool = True,
         timeout: int = COMMAND_TIMEOUT_S,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            check=check,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise ContractError(f"maintenance command timed out: {argv[0]}") from None
    except subprocess.CalledProcessError as exc:
        # Subprocess output may contain credentials or local paths. Never promote
        # raw stderr/stdout into a user-facing diagnostic or release receipt.
        raise ContractError(
            f"maintenance command failed: {argv[0]} exited with status {exc.returncode}"
        ) from None
    except OSError:
        raise ContractError(f"maintenance command unavailable: {argv[0]}") from None


def _is_residual_repo(candidate: Path) -> bool:
    try:
        if not (candidate / ".git").exists() or not (candidate / "residual" / "__init__.py").is_file():
            return False
        with (candidate / "pyproject.toml").open("rb") as stream:
            project = tomllib.load(stream).get("project", {})
        return isinstance(project, dict) and project.get("name") == PACKAGE
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False


def _repo_from_path(path: Path) -> Path | None:
    current = path.resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if _is_residual_repo(candidate):
            return candidate
    return None


def _direct_url() -> dict:
    try:
        dist = metadata.distribution(PACKAGE)
        raw = dist.read_text("direct_url.json")
    except (metadata.PackageNotFoundError, UnicodeDecodeError):
        return {}
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def inspect_installation() -> Installation:
    package_path = Path(__file__).resolve().parent
    direct = _direct_url()
    dir_info = direct.get("dir_info")
    editable = isinstance(dir_info, dict) and dir_info.get("editable") is True
    repo = None

    url = direct.get("url")
    if isinstance(url, str) and url.startswith("file:"):
        parsed = urlparse(url)
        local = Path(unquote(parsed.path))
        if os.name == "nt" and parsed.netloc:
            local = Path(f"//{parsed.netloc}{unquote(parsed.path)}")
        repo = _repo_from_path(local)

    repo = repo or _repo_from_path(package_path)
    if editable:
        method = "editable"
    elif repo is not None:
        method = "source-checkout"
    else:
        method = "package"

    vcs = direct.get("vcs_info") if isinstance(direct.get("vcs_info"), dict) else {}
    commit = vcs.get("commit_id") if isinstance(vcs.get("commit_id"), str) else None
    return Installation(method, str(package_path), str(repo) if repo else None, editable, commit)


def _is_commit(value: object) -> bool:
    return isinstance(value, str) and len(value) == 40 and not set(value) - _HEX_COMMIT


def _git(repo: Path, *args: str, check: bool = True) -> str:
    return _run(
        ["git", "-C", str(repo), *args], check=check, env=_isolated_git_env(),
    ).stdout.strip()


def _git_facts(repo: Path) -> dict:
    facts = {
        "source_head": None,
        "source_branch": None,
        "working_tree_clean": None,
        "origin": None,
    }
    if not shutil.which("git"):
        return facts
    try:
        facts["source_head"] = _git(repo, "rev-parse", "HEAD")
        facts["source_branch"] = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        facts["working_tree_clean"] = not bool(_git(repo, "status", "--porcelain", "--untracked-files=all"))
        # Read the effective source local+worktree value, not `remote get-url`,
        # which applies url.*.insteadOf rules before update target resolution.
        facts["origin"] = _git(
            repo, "config", "--includes", "--get", "remote.origin.url",
        )
    except ContractError:
        pass
    return facts


def doctor_report() -> dict:
    install = inspect_installation()
    repo = Path(install.repo_path) if install.repo_path else None
    facts = _git_facts(repo) if repo else {
        "source_head": None,
        "source_branch": None,
        "working_tree_clean": None,
        "origin": None,
    }
    data_dir = Path(os.environ.get("RESIDUAL_DATA", str(Path.home() / ".residual" / "station"))).expanduser()
    database = data_dir / "station.sqlite3"
    git_available = bool(shutil.which("git"))

    blockers = []
    if not git_available:
        blockers.append("git_not_available")
    if install.method in {"editable", "source-checkout"}:
        if not repo:
            blockers.append("source_repo_not_resolved")
        else:
            if not _is_commit(facts["source_head"]):
                blockers.append("source_head_unknown")
            if facts["working_tree_clean"] is False:
                blockers.append("source_worktree_dirty")
            elif facts["working_tree_clean"] is not True:
                blockers.append("source_worktree_unknown")
            if facts["source_branch"] is None:
                blockers.append("source_branch_unknown")
            elif facts["source_branch"] != DEFAULT_BRANCH:
                blockers.append("source_not_on_main")
            if not isinstance(facts["origin"], str) or not facts["origin"].strip():
                blockers.append("source_origin_unknown")
    elif not _is_commit(install.vcs_commit):
        blockers.append("installed_commit_unknown")

    return {
        "residual_version": current_version(),
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "residual_executable": shutil.which("residual"),
        "package_path": install.package_path,
        "install_method": install.method,
        "source_repo": install.repo_path,
        "installed_vcs_commit": install.vcs_commit,
        **facts,
        "git_available": git_available,
        "update_channel": "repository-main",
        "data_directory": str(data_dir),
        "state_directory_exists": data_dir.exists(),
        "database_exists": database.exists(),
        "update_readiness": "READY" if not blockers else "BLOCKED",
        "update_blockers": blockers,
    }


def format_doctor(report: dict) -> str:
    rows = [
        ("Version", report["residual_version"]),
        ("Python", report["python"]),
        ("Executable", report["residual_executable"] or "not found on PATH"),
        ("Package", report["package_path"]),
        ("Install method", report["install_method"]),
        ("Source repo", report["source_repo"] or "not resolved"),
        ("Installed VCS", report["installed_vcs_commit"] or "not recorded"),
        ("Source HEAD", report["source_head"] or "not available"),
        ("Source branch", report["source_branch"] or "not available"),
        ("Worktree clean", "yes" if report["working_tree_clean"] is True else "no" if report["working_tree_clean"] is False else "unknown"),
        ("Git", "available" if report["git_available"] else "missing"),
        ("Update channel", report["update_channel"]),
        ("Station data", report["data_directory"]),
        ("Station DB", "present" if report["database_exists"] else "not present"),
        ("Update readiness", report["update_readiness"]),
    ]
    width = max(len(k) for k, _ in rows)
    body = ["RESIDUAL Doctor", ""]
    body.extend(f"{k:<{width}}  {v}" for k, v in rows)
    if report["update_blockers"]:
        body.extend(["", "Blockers: " + ", ".join(report["update_blockers"])])
    return "\n".join(body)


def _target_ref(version: str | None) -> tuple[str, str]:
    if version:
        clean = version.removeprefix("v").strip()
        if not clean or any(ch not in "0123456789." for ch in clean):
            raise ContractError("update version must be numeric dotted form, for example 0.5.1")
        return f"v{clean}", f"refs/tags/v{clean}"
    return DEFAULT_BRANCH, f"refs/heads/{DEFAULT_BRANCH}"


def _isolated_git_env() -> dict[str, str]:
    # Supported configuration boundary: caller repository/global/system Git
    # config and URL rewrites are intentionally ignored. Standard process
    # proxy/TLS/SSH settings survive, but GIT_* is limited to explicit
    # transport/auth settings; repository, object, index, config, tracing, and
    # command overrides must never redirect verification or disclose output.
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith("GIT_") or key.upper() in _GIT_TRANSPORT_ENV_ALLOWLIST
    }
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    })
    return env


def _assert_no_source_url_rewrites(repo: Path) -> None:
    """Refuse source local+worktree URL rewrites and recursive includes."""
    # A source local or worktree rule can redirect both disposable verification
    # and the later source fetch to a different repository. This configuration
    # is an explicitly unsupported boundary: detect it before either operation,
    # and treat an unreadable/invalid direct or include.path configuration as
    # unsafe. Global, system, and command-injected configuration are disabled.
    result = _run([
        "git", "-C", str(repo), "config", "--includes",
        "--get-regexp", r"^url\..*\.insteadof$",
    ], check=False, env=_isolated_git_env())
    if result.returncode == 1 and not result.stdout:
        return
    if result.returncode == 0:
        raise ContractError("source local+worktree Git URL rewrites are unsupported; update refused")
    raise ContractError(
        "source local+worktree Git URL rewrite configuration could not be verified; update refused"
    )


def _resolve_source_remote(repo: Path, remote: str) -> str:
    """Resolve local relative remotes once, relative to the source checkout."""
    # Git treats C:relative as a local path on Windows, not as scp-like syntax.
    # Its meaning depends on the process's per-drive cwd, so reject it on every
    # platform rather than letting verification and fetch resolve it differently.
    if (
        len(remote) >= 2 and remote[0].isascii() and remote[0].isalpha()
        and remote[1] == ":" and (len(remote) == 2 or remote[2] not in "\\/")
    ):
        raise ContractError("drive-relative source remotes are unsupported; use an absolute path")
    colon = remote.find(":")
    slash = remote.find("/")
    scp_like = colon > 0 and (slash < 0 or colon < slash)
    if ntpath.isabs(remote) or Path(remote).is_absolute() or urlparse(remote).scheme or scp_like:
        return remote
    return str((repo / remote).resolve())


def _remote_target(remote: str, ref: str) -> str:
    if not shutil.which("git"):
        raise ContractError("git is required for update checks")
    env = _isolated_git_env()
    peeled = ref + "^{}"
    # Initialize first and control the working directory for every operation.
    # Otherwise ls-remote can consume the caller's local url.*.insteadOf rules
    # and verify a stale redirect while the later fetch uses the official URL.
    with tempfile.TemporaryDirectory(prefix="residual-update-") as tmp:
        _run(["git", "-C", tmp, "init", "--quiet", "--object-format=sha1"], env=env)
        proc = _run([
            "git", "-C", tmp, "ls-remote", "--exit-code", remote, ref, peeled,
        ], env=env)
        rows = {}
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            fields = line.split()
            if len(fields) != 2 or fields[1] not in {ref, peeled} or fields[1] in rows:
                raise ContractError("update target response was ambiguous")
            rows[fields[1]] = fields[0]
        if peeled in rows and (ref not in rows or not ref.startswith("refs/tags/")):
            raise ContractError("update target response was ambiguous")
        target = rows.get(peeled, rows.get(ref))
        if not _is_commit(target) or any(not _is_commit(value) for value in rows.values()):
            raise ContractError("requested update target was not a resolved commit")

        # A remote ref name is not an object identity, and a 40-character object ID
        # may name a tree, blob, or tag. Fetch only the resolved object into the
        # disposable repository before trusting its actual type as an update target.
        _run([
            "git", "-C", tmp, "fetch", "--quiet", "--depth=1", "--no-tags", remote, target,
        ], env=env)
        object_type = _run(["git", "-C", tmp, "cat-file", "-t", target], env=env).stdout.strip()
    if object_type != "commit":
        raise ContractError("requested update target was not a resolved commit")
    return target


def update_status(*, version: str | None = None) -> dict:
    install = inspect_installation()
    target_name, ref = _target_ref(version)
    repo = Path(install.repo_path) if install.repo_path else None

    if repo:
        facts = _git_facts(repo)
        _assert_no_source_url_rewrites(repo)
        remote = _resolve_source_remote(repo, facts["origin"] or REPOSITORY)
        current = facts["source_head"]
    else:
        facts = {}
        remote = REPOSITORY
        current = install.vcs_commit

    target = _remote_target(remote, ref)
    return {
        "install_method": install.method,
        "source_repo": install.repo_path,
        "current_version": current_version(),
        "current_revision": current,
        "target": target_name,
        "target_revision": target,
        "update_available": None if current is None else current != target,
        "channel": "repository-main" if version is None else "repository-tag",
    }


def perform_update(*, version: str | None = None) -> dict:
    install = inspect_installation()
    repo = Path(install.repo_path) if install.repo_path else None
    if install.method in {"editable", "source-checkout"} and repo is None:
        raise ContractError("source repository could not be resolved; update refused")
    target_name, ref = _target_ref(version)

    if repo:
        facts = _git_facts(repo)
        if facts["working_tree_clean"] is not True:
            raise ContractError("source worktree is not clean; update refused")
        if version is None and facts["source_branch"] != DEFAULT_BRANCH:
            raise ContractError("source checkout must be on main for automatic update")
        _assert_no_source_url_rewrites(repo)
        remote = _resolve_source_remote(repo, facts["origin"] or REPOSITORY)
        target = _remote_target(remote, ref)
        before = facts["source_head"]
        if before == target:
            return {
                "updated": False,
                "install_method": install.method,
                "from_revision": before,
                "to_revision": target,
                "target": target_name,
                "message": "Already up to date.",
            }

        if version is not None:
            raise ContractError("version-pinned update is not supported for a live source checkout; use a clean release checkout")

        # Fetch and merge the already-resolved immutable object, not a mutable
        # branch name or a FETCH_HEAD that a moved ref could redefine. Source
        # mutation must be as isolated from inherited Git redirection as facts.
        env = _isolated_git_env()
        _run(["git", "-C", str(repo), "fetch", "--quiet", remote, target], env=env)
        _run(["git", "-C", str(repo), "merge", "--ff-only", target], env=env)
        after = _git(repo, "rev-parse", "HEAD")
        if after != target:
            raise ContractError("updated source does not match the resolved remote target")

        if install.editable:
            _run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-e", str(repo)])

        return {
            "updated": True,
            "install_method": install.method,
            "from_revision": before,
            "to_revision": after,
            "target": target_name,
            "state_directory": str(Path(os.environ.get("RESIDUAL_DATA", str(Path.home() / ".residual" / "station"))).expanduser()),
            "message": "Source updated with fast-forward-only semantics. RESIDUAL state was not modified.",
        }

    target = _remote_target(REPOSITORY, ref)
    spec = f"git+{REPOSITORY}@{target}"
    before = current_version()
    # Keep declared dependency resolution enabled; --no-deps can leave a new
    # package running against missing or incompatible runtime dependencies.
    _run([
        sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
        "--force-reinstall", spec,
    ])
    check = _run([
        sys.executable, "-c",
        "import json; from importlib.metadata import distribution; "
        "d=distribution('residual-agent-harness'); u=json.loads(d.read_text('direct_url.json')); "
        "print(json.dumps({'version': d.version, 'commit': u['vcs_info']['commit_id']}))",
    ])
    try:
        identity = json.loads(check.stdout)
        installed_commit = identity["commit"]
        installed_version = identity["version"]
    except (json.JSONDecodeError, KeyError, TypeError):
        raise ContractError("updated package identity could not be verified") from None
    if installed_commit != target or not isinstance(installed_version, str) or not installed_version:
        raise ContractError("updated package does not match the resolved remote target")
    return {
        "updated": True,
        "install_method": install.method,
        "from_version": before,
        "to_version": installed_version,
        "to_revision": installed_commit,
        "target": target_name,
        "target_revision": target,
        "state_directory": str(Path(os.environ.get("RESIDUAL_DATA", str(Path.home() / ".residual" / "station"))).expanduser()),
        "message": "Package updated and installed commit verified. RESIDUAL state was not modified.",
    }


def format_update(result: dict) -> str:
    if "update_available" in result:
        availability = result["update_available"]
        status = "unknown" if availability is None else "yes" if availability else "no"
        return "\n".join([
            "RESIDUAL Update Check",
            "",
            f"Current version   {result['current_version']}",
            f"Current revision  {result['current_revision'] or 'not embedded in package install'}",
            f"Target            {result['target']}",
            f"Target revision   {result['target_revision']}",
            f"Update available  {status}",
        ])
    return result["message"]
