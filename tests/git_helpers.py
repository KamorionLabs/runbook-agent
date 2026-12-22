import subprocess
from pathlib import Path


def commit_all(root: Path) -> str:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "tests"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "tests@example.invalid"], cwd=root, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://example.invalid/fixtures/runbooks.git"],
        cwd=root,
        check=True,
    )
    return commit_changes(root, update_origin=True)


def commit_changes(root: Path, *, update_origin: bool) -> str:
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "test fixture"], cwd=root, check=True)
    commit_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if update_origin:
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/main", commit_sha],
            cwd=root,
            check=True,
        )
    return commit_sha
