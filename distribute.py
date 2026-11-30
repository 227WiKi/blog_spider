"""Distribute blog posts to the authoritative blog repository and its Astro mirror.

The blog repository is the source of truth. Every command compares directory state
instead of relying on what the current run scraped, so a later run repairs whatever
an earlier run left unfinished. Nothing here force-pushes: a rejected push fetches the
moved branch and applies the change again on top of it.
"""
import argparse
import hashlib
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from members import resolve_member
from post_contract import POST_FILE, atomic_write, author_names, read_frontmatter
from translate import check_is_translated, has_translatable_content, split_frontmatter

PUSH_ATTEMPTS = 4
RETRY_DELAY_SECONDS = 5


class DistributeError(Exception):
    pass


# ---------------------------------------------------------------- files

def read_posts(directory):
    """Return {filename: bytes} for the Markdown files directly inside a directory."""
    directory = Path(directory)
    if not directory.is_dir():
        return {}
    return {
        entry.name: entry.read_bytes()
        for entry in sorted(directory.iterdir(), key=lambda entry: entry.name)
        if entry.name.lower().endswith(".md") and entry.is_file()
    }


def post_rank(data):
    """2: translated, 1: original with a body, 0: no usable body."""
    frontmatter, body = split_frontmatter(data.decode("utf-8", errors="replace"))
    if check_is_translated(frontmatter):
        return 2
    return 1 if len(body) >= 10 and has_translatable_content(body) else 0


def directory_digest(posts):
    """SHA-256 of a post set, identical to BLOG_SOURCE_SHA256 in 227wiki-astro."""
    digest = hashlib.sha256()
    for name in sorted(posts):
        digest.update((name + "\0" + hashlib.sha256(posts[name]).hexdigest() + "\n").encode())
    return digest.hexdigest()


@dataclass
class SyncReport:
    added: list = field(default_factory=list)
    updated: list = field(default_factory=list)
    held: list = field(default_factory=list)
    extra: list = field(default_factory=list)
    deleted: list = field(default_factory=list)

    def describe(self):
        parts = [f"{len(getattr(self, name))} {name}" for name in ("added", "updated", "held", "extra", "deleted")]
        return ", ".join(parts)


@dataclass
class BackupReport:
    added: list = field(default_factory=list)
    updated: list = field(default_factory=list)
    unchanged: list = field(default_factory=list)

    def describe(self):
        return f"{len(self.added)} added, {len(self.updated)} updated, {len(self.unchanged)} unchanged"


def backup_originals(incoming, backup_root):
    """Copy the original bytes into their member directories before translation."""
    backup_root = Path(backup_root)
    copies = {}
    for filename, content in sorted(incoming.items()):
        if not POST_FILE.fullmatch(filename):
            raise DistributeError(f"Invalid original filename: {filename}")
        try:
            frontmatter, body = split_frontmatter(content.decode("utf-8"))
            metadata = read_frontmatter(frontmatter)
        except (UnicodeError, ValueError, yaml.YAMLError) as error:
            raise DistributeError(f"Invalid original {filename}: {error}") from error
        if metadata.get("translated") or check_is_translated(frontmatter) or "translation_model" in metadata or "article-translated-cn" in body:
            raise DistributeError(f"Cannot back up translated post as an original: {filename}")
        members = {resolve_member(name) for name in author_names(metadata)}
        if len(members) != 1 or None in members:
            raise DistributeError(f"Cannot identify a single member for {filename}")
        member = next(iter(members))
        relative = Path(member.id) / filename
        destination = backup_root / relative
        if destination.parent.is_symlink() or destination.is_symlink():
            raise DistributeError(f"Backup path must not be a symlink: {relative.as_posix()}")
        copies[relative] = content

    report = BackupReport()
    for relative, content in copies.items():
        destination = backup_root / relative
        existed = destination.exists()
        if existed and destination.read_bytes() == content:
            report.unchanged.append(relative.as_posix())
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(destination, content)
        (report.updated if existed else report.added).append(relative.as_posix())
    return report


def sync_posts(incoming, target_dir, prune=False, max_deletions=0):
    """Bring target_dir up to date with the incoming posts.

    A post is never replaced by a less complete version of itself: a translated file
    keeps its translation and a post with a body is not emptied. Files missing from
    the incoming set are only removed with prune, and never more than max_deletions.
    """
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    current = read_posts(target_dir)
    report = SyncReport()
    for name, data in incoming.items():
        existing = current.get(name)
        if existing == data:
            continue
        if existing is not None and post_rank(data) < post_rank(existing):
            report.held.append(name)
            continue
        (target_dir / name).write_bytes(data)
        (report.added if existing is None else report.updated).append(name)

    report.extra = sorted(set(current) - set(incoming))
    if prune and report.extra:
        if len(report.extra) > max_deletions:
            raise DistributeError(
                f"Refusing to delete {len(report.extra)} posts (limit {max_deletions}); "
                "the source snapshot may be incomplete."
            )
        for name in report.extra:
            (target_dir / name).unlink()
        report.deleted, report.extra = report.extra, []
    return report


# ---------------------------------------------------------------- git

def git(repo, *args, check=True, binary=False):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=not binary)
    if check and result.returncode:
        stderr = result.stderr if isinstance(result.stderr, str) else result.stderr.decode("utf-8", "replace")
        raise DistributeError(f"git {args[0]} failed in {repo}: {stderr.strip()}")
    return result


def fetch_remote_head(repo, branch):
    git(repo, "fetch", "--quiet", "origin", branch)
    return git(repo, "rev-parse", "FETCH_HEAD").stdout.strip()


def ensure_safe_checkout(repo, branch, allow_dirty=False):
    """Refuse to run on a checkout holding work that resetting to the remote would lose."""
    if not allow_dirty and git(repo, "status", "--porcelain").stdout.strip():
        raise DistributeError(f"{repo} has uncommitted changes")
    fetch_remote_head(repo, branch)
    if git(repo, "rev-list", "--count", "FETCH_HEAD..HEAD").stdout.strip() != "0":
        raise DistributeError(f"{repo} has commits that are not on origin/{branch}")


def checkout_remote_head(repo, branch, posts_path):
    """Move the checkout to the latest origin/<branch> and return its commit."""
    head = fetch_remote_head(repo, branch)
    git(repo, "reset", "--quiet", "--hard", head)
    git(repo, "clean", "--quiet", "-fd", "--", posts_path)
    return head


def commit_and_push(repo, branch, posts_path, apply, message):
    """Apply a change on top of the latest remote branch and push it.

    Returns the pushed commit, or None when the change is already on the branch.
    When the branch moved in the meantime the push is rejected; the change is then
    recomputed against the new head, so newer remote content is never overwritten.
    """
    for attempt in range(1, PUSH_ATTEMPTS + 1):
        base = checkout_remote_head(repo, branch, posts_path)
        try:
            outcome = apply()
            git(repo, "add", "--all", "--", posts_path)
            if git(repo, "diff", "--cached", "--quiet", check=False).returncode == 0:
                return None
            git(repo, "commit", "--quiet", "-m", message(outcome))
            pushed = git(repo, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", check=False)
        except BaseException:
            git(repo, "reset", "--quiet", "--hard", base, check=False)
            git(repo, "clean", "--quiet", "-fd", "--", posts_path, check=False)
            raise
        if pushed.returncode == 0:
            return git(repo, "rev-parse", "HEAD").stdout.strip()
        git(repo, "reset", "--quiet", "--hard", base)
        print(f"Push to {branch} rejected (attempt {attempt}/{PUSH_ATTEMPTS}): {pushed.stderr.strip()}", file=sys.stderr)
        if attempt < PUSH_ATTEMPTS:
            time.sleep(RETRY_DELAY_SECONDS * attempt)
    raise DistributeError(f"Could not push to {branch} of {repo} after {PUSH_ATTEMPTS} attempts")


# ---------------------------------------------------------------- commands

def save_original_backups(args):
    try:
        report = backup_originals(read_posts(args.source), args.backup_root)
        if args.paths_file:
            paths = "".join(f"{path}\n" for path in sorted(report.added + report.updated))
            atomic_write(args.paths_file, paths.encode("utf-8"))
    except OSError as error:
        raise DistributeError(f"Could not save original backups: {error}") from error
    print(f"Backup: {report.describe()}")
    return 0


def merge_originals(args):
    incoming = read_posts(args.source)
    if not incoming:
        print("No scraped posts to merge.")
        return 0
    ensure_safe_checkout(args.repo, args.branch)
    reports = []

    def apply():
        reports.append(sync_posts(incoming, Path(args.repo) / args.posts_path))
        return reports[-1]

    authors = ""
    if args.authors_file and Path(args.authors_file).is_file():
        authors = " ".join(Path(args.authors_file).read_text(encoding="utf-8").split())
    message = f"feat: add new posts by {authors}" if authors else "feat: auto-add new blog posts via scraper"
    commit = commit_and_push(args.repo, args.branch, args.posts_path, apply, lambda _: message)
    report = reports[-1]
    print(f"Originals: {len(report.added)} added, {len(report.updated)} updated, {len(report.held)} held; "
          + (f"pushed {commit}" if commit else "nothing to commit"))
    for name in report.held:
        print(f"Kept the existing version of {name}; the scraped copy is less complete.")
    return 0


def mirror(args):
    ensure_safe_checkout(args.source_repo, args.source_branch)
    source_commit = checkout_remote_head(args.source_repo, args.source_branch, args.source_path)
    posts = read_posts(Path(args.source_repo) / args.source_path)
    if not posts:
        raise DistributeError("The source snapshot contains no posts; nothing was mirrored.")
    ensure_safe_checkout(args.repo, args.branch)
    reports = []

    def apply():
        reports.append(sync_posts(posts, Path(args.repo) / args.posts_path, args.prune, args.max_deletions))
        return reports[-1]

    message = f"chore(blog): sync posts from {args.source_name}@{source_commit[:7]}"
    commit = commit_and_push(args.repo, args.branch, args.posts_path, apply, lambda _: message)
    report = reports[-1]
    print(f"Mirror of {source_commit[:7]}: {report.describe()}; " + (f"pushed {commit}" if commit else "nothing to commit"))
    warn_unsynced(report)
    return 0


def mirror_dir(args):
    posts = read_posts(args.source)
    if not posts:
        raise DistributeError("The source directory contains no posts; nothing was mirrored.")
    report = sync_posts(posts, args.target, args.prune, args.max_deletions)
    print(f"Mirror: {report.describe()}")
    warn_unsynced(report)
    print(f"Mirror digest: {directory_digest(read_posts(args.target))}")
    return 0


def warn_unsynced(report):
    for name in report.held:
        print(f"::warning::{name} was not mirrored: the source copy is less complete than the mirrored one.")
    for name in report.extra:
        print(f"::warning::{name} exists only in the mirror.")


def collect_changes(repo, posts_path):
    """Return {filename: (committed bytes, working-tree bytes)} for modified posts."""
    changes = {}
    listing = git(repo, "diff", "--name-only", "-z", "HEAD", "--", posts_path).stdout
    for relative in filter(None, listing.split("\0")):
        path = Path(repo) / relative
        if Path(relative).parent != Path(posts_path) or not relative.lower().endswith(".md") or not path.is_file():
            continue
        committed = git(repo, "show", f"HEAD:{relative}", binary=True).stdout
        changes[path.name] = (committed, path.read_bytes())
    return changes


def push_translations(args):
    changes = collect_changes(args.repo, args.posts_path)
    if not changes:
        print("No new translations to push.")
        return 0
    ensure_safe_checkout(args.repo, args.branch, allow_dirty=True)
    results = []

    def apply():
        applied, skipped = [], []
        for name, (base, translated) in changes.items():
            path = Path(args.repo) / args.posts_path / name
            current = path.read_bytes() if path.is_file() else None
            if current == base:
                path.write_bytes(translated)
                applied.append(name)
            elif current != translated:
                # The post changed remotely after it was translated; the newer copy wins.
                skipped.append(name)
        results.append((applied, skipped))
        return applied

    commit = commit_and_push(args.repo, args.branch, args.posts_path, apply,
                             lambda applied: f"chore: auto translate blog posts ({len(applied)})")
    applied, skipped = results[-1]
    print(f"Translations: {len(applied)} applied, {len(skipped)} skipped; " + (f"pushed {commit}" if commit else "nothing to commit"))
    for name in skipped:
        print(f"::warning::{name} changed remotely during translation and was left as is.")
    return 0


def verify(args):
    ensure_safe_checkout(args.source_repo, args.source_branch)
    source_commit = checkout_remote_head(args.source_repo, args.source_branch, args.source_path)
    ensure_safe_checkout(args.repo, args.branch)
    mirror_commit = checkout_remote_head(args.repo, args.branch, args.posts_path)
    source = read_posts(Path(args.source_repo) / args.source_path)
    mirrored = read_posts(Path(args.repo) / args.posts_path)

    missing = sorted(set(source) - set(mirrored))
    extra = sorted(set(mirrored) - set(source))
    different = sorted(name for name in source if name in mirrored and source[name] != mirrored[name])
    pending = sorted(name for name, data in source.items() if post_rank(data) < 2)

    print(f"Source {source_commit[:7]}: {len(source)} posts, {len(pending)} without translation")
    print(f"Mirror {mirror_commit[:7]}: {len(mirrored)} posts, digest {directory_digest(mirrored)}")
    for label, names in (("missing from the mirror", missing), ("different in the mirror", different), ("only in the mirror", extra)):
        if names:
            shown = ", ".join(names[:20]) + (" ..." if len(names) > 20 else "")
            print(f"::error::{len(names)} posts {label}: {shown}")
    if missing or extra or different:
        return 1
    print("Both repositories hold identical posts.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    def target_options(command, repo_help):
        command.add_argument("--repo", required=True, help=repo_help)
        command.add_argument("--posts-path", required=True, help="Posts directory inside --repo.")
        command.add_argument("--branch", required=True, help="Branch of --repo to update.")

    def source_options(command):
        command.add_argument("--source-repo", required=True, help="Checkout of the authoritative blog repository.")
        command.add_argument("--source-path", required=True, help="Posts directory inside --source-repo.")
        command.add_argument("--source-branch", required=True, help="Authoritative branch of --source-repo.")

    def prune_options(command):
        command.add_argument("--prune", action="store_true", help="Delete mirrored posts that no longer exist in the source.")
        command.add_argument("--max-deletions", type=int, default=0, help="Abort when --prune would delete more posts than this.")

    command = commands.add_parser("backup-originals", help="Save untranslated originals in member directories.")
    command.add_argument("--source", required=True, help="Directory with freshly scraped Markdown files.")
    command.add_argument("--backup-root", required=True, help="Parent of the member directories.")
    command.add_argument("--paths-file", type=Path, help="Write the relative paths of changed backup files.")
    command.set_defaults(run=save_original_backups)

    command = commands.add_parser("merge-originals", help="Add scraped posts to the authoritative blog repository.")
    command.add_argument("--source", required=True, help="Directory with freshly scraped Markdown files.")
    command.add_argument("--authors-file", help="File with the author list used in the commit message.")
    target_options(command, "Checkout of the authoritative blog repository.")
    command.set_defaults(run=merge_originals)

    command = commands.add_parser("mirror", help="Reconcile the mirror with the authoritative blog repository.")
    source_options(command)
    command.add_argument("--source-name", default="227WiKi/blog", help="Repository name used in the commit message.")
    target_options(command, "Checkout of the mirror repository.")
    prune_options(command)
    command.set_defaults(run=mirror)

    command = commands.add_parser("mirror-dir", help="Reconcile a plain directory without touching Git.")
    command.add_argument("--source", required=True)
    command.add_argument("--target", required=True)
    prune_options(command)
    command.set_defaults(run=mirror_dir)

    command = commands.add_parser("push-translations", help="Commit and push translated posts left in the working tree.")
    target_options(command, "Checkout of the authoritative blog repository.")
    command.set_defaults(run=push_translations)

    command = commands.add_parser("verify", help="Check that both repositories hold identical posts.")
    source_options(command)
    target_options(command, "Checkout of the mirror repository.")
    command.set_defaults(run=verify)

    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except DistributeError as error:
        print(f"::error::{error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
