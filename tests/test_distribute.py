import contextlib
import io
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

import distribute
import translate
from post_contract import serialize_frontmatter

ORIGINAL = b"---\ntitle: a\n---\n<div><p>original body text</p></div>\n"
TRANSLATED = b"---\ntitle: a\ntranslated: true\n---\n<div>translated</div>\n"
EMPTY = b"---\ntitle: a\n---\n"
BLOG_POSTS = "source/_posts"
MIRROR_POSTS = "src/content/blog"
NEW_ID = "c" * 32
NEW_FILE = NEW_ID + ".md"
NEW_BODY = "<p>こんにちは</p>\n"
NEW_ORIGINAL = (serialize_frontmatter("記事", "2026-08-14", "南伊織") + NEW_BODY).encode("utf-8")
PROJECT = Path(__file__).resolve().parents[1]


def run(*argv):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return distribute.main([str(arg) for arg in argv])


class SyncPostsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.target = Path(directory.name)

    def test_adds_and_updates_without_losing_translations_or_history(self):
        for name, data in {"kept.md": TRANSLATED, "stale.md": EMPTY, "old.md": ORIGINAL}.items():
            (self.target / name).write_bytes(data)

        report = distribute.sync_posts({"kept.md": ORIGINAL, "stale.md": ORIGINAL, "new.md": ORIGINAL}, self.target)

        self.assertEqual((report.added, report.updated, report.held, report.extra),
                         (["new.md"], ["stale.md"], ["kept.md"], ["old.md"]))
        self.assertEqual(distribute.read_posts(self.target),
                         {"kept.md": TRANSLATED, "new.md": ORIGINAL, "old.md": ORIGINAL, "stale.md": ORIGINAL})

    def test_prune_refuses_to_delete_more_than_the_limit(self):
        for name in ("a.md", "b.md", "c.md"):
            (self.target / name).write_bytes(ORIGINAL)

        with self.assertRaises(distribute.DistributeError):
            distribute.sync_posts({"a.md": ORIGINAL}, self.target, prune=True, max_deletions=1)
        self.assertEqual(len(distribute.read_posts(self.target)), 3)

        report = distribute.sync_posts({"a.md": ORIGINAL, "b.md": ORIGINAL}, self.target, prune=True, max_deletions=1)
        self.assertEqual(report.deleted, ["c.md"])
        self.assertEqual(sorted(distribute.read_posts(self.target)), ["a.md", "b.md"])


class BackupTests(unittest.TestCase):
    def test_copies_original_bytes_and_reports_only_changed_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, backup = root / "output", root / "backup"
            source.mkdir()
            paths = root / "backup_paths.txt"
            (source / NEW_FILE).write_bytes(NEW_ORIGINAL)
            args = ("backup-originals", "--source", source, "--backup-root", backup, "--paths-file", paths)
            self.assertEqual(run(*args), 0)
            relative = f"minami/{NEW_FILE}"
            self.assertEqual((backup / relative).read_bytes(), NEW_ORIGINAL)
            self.assertEqual(paths.read_text(), relative + "\n")
            self.assertEqual(run(*args), 0)
            self.assertEqual(paths.read_text(), "")

    def test_rejects_translation_before_writing_any_member_files(self):
        frontmatter, body = translate.split_frontmatter(NEW_ORIGINAL.decode("utf-8"))
        for translated in (
            (translate.add_translated_tag(frontmatter) + body).encode("utf-8"),
            (frontmatter + '<div class="article-translated-cn">你好</div>').encode("utf-8"),
        ):
            with self.subTest(translated=translated), tempfile.TemporaryDirectory() as directory:
                incoming = {NEW_FILE: NEW_ORIGINAL, "f" * 32 + ".md": translated}
                with self.assertRaisesRegex(distribute.DistributeError, "translated post"):
                    distribute.backup_originals(incoming, directory)
                self.assertEqual(list(Path(directory).iterdir()), [])


class GitDistributionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        identity = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
                    "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        for patcher in (patch.dict(os.environ, identity), patch.object(distribute, "RETRY_DELAY_SECONDS", 0)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.blog = self.create("blog", "master", BLOG_POSTS, {"old.md": TRANSLATED})
        self.astro = self.create("astro", "dev", MIRROR_POSTS, {"old.md": TRANSLATED})

    def git(self, repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    def create(self, name, branch, posts_path, posts):
        remote = self.root / f"{name}.git"
        subprocess.run(["git", "init", "--quiet", "--bare", "-b", branch, str(remote)], check=True)
        self.commit(self.clone(remote, f"{name}-seed"), posts_path, posts)
        return self.clone(remote, name)

    def clone(self, remote, name):
        subprocess.run(["git", "clone", "--quiet", str(remote), str(self.root / name)], check=True, capture_output=True)
        return self.root / name

    def commit(self, repo, posts_path, posts):
        """Publish posts from another clone, as a concurrent writer would."""
        if self.git(repo, "ls-remote", "origin"):
            self.git(repo, "pull", "--quiet")
        for name, data in posts.items():
            path = repo / posts_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.git(repo, "add", "--all")
        self.git(repo, "commit", "--quiet", "-m", "seed")
        self.git(repo, "push", "--quiet", "origin", "HEAD")

    def remote_posts(self, name, branch, posts_path):
        checkout = self.root / f"{name}-seed"
        self.git(checkout, "pull", "--quiet")
        return distribute.read_posts(checkout / posts_path)

    def commits(self, repo, branch):
        self.git(repo, "fetch", "--quiet", "origin", branch)
        return int(self.git(repo, "rev-list", "--count", "FETCH_HEAD"))

    def mirror(self, *extra):
        return run("mirror", "--source-repo", self.blog, "--source-path", BLOG_POSTS, "--source-branch", "master",
                   "--repo", self.astro, "--posts-path", MIRROR_POSTS, "--branch", "dev", *extra)

    def verify(self):
        return run("verify", "--source-repo", self.blog, "--source-path", BLOG_POSTS, "--source-branch", "master",
                   "--repo", self.astro, "--posts-path", MIRROR_POSTS, "--branch", "dev")

    def merge(self, scraped):
        output = self.root / "blog_output"
        output.mkdir(exist_ok=True)
        for name, data in scraped.items():
            (output / name).write_bytes(data)
        return run("merge-originals", "--source", output, "--repo", self.blog, "--posts-path", BLOG_POSTS, "--branch", "master")

    def push_translations(self):
        return run("push-translations", "--repo", self.blog, "--posts-path", BLOG_POSTS, "--branch", "master")

    def test_workflow_backs_up_originals_before_final_push_to_wiki(self):
        spider = self.create("spider", "dev", ".", {"latest": b"0" * 32})
        output = spider / "blog_output"
        output.mkdir()
        (output / NEW_FILE).write_bytes(NEW_ORIGINAL)
        self.assertEqual(run("merge-originals", "--source", output, "--repo", self.blog,
                             "--posts-path", BLOG_POSTS, "--branch", "master"), 0)
        self.assertEqual(self.remote_posts("blog", "master", BLOG_POSTS), {NEW_FILE: NEW_ORIGINAL, "old.md": TRANSLATED})
        (spider / "latest").write_text(NEW_ID)
        (spider / "authors.txt").write_text("南伊織")

        workflow = yaml.safe_load((PROJECT / ".github/workflows/actions.yml").read_text())
        steps = workflow["jobs"]["scrape-and-upload"]["steps"]
        progress = next(step["run"] for step in steps if step.get("id") == "progress")
        python = f"{shlex.quote(sys.executable)} {shlex.quote(str(PROJECT / 'distribute.py'))}"
        progress = progress.replace("python distribute.py", python)
        with patch.dict(os.environ, {"RUNNER_TEMP": str(self.root)}):
            subprocess.run(["bash", "-e", "-c", progress], cwd=spider, check=True, capture_output=True)
            before = self.commits(spider, "dev")
            subprocess.run(["bash", "-e", "-c", progress], cwd=spider, check=True, capture_output=True)
            self.assertEqual(self.commits(spider, "dev"), before)

        backup_path = f"minami/{NEW_FILE}"
        spider_remote = self.root / "spider.git"
        expected_files = {"latest", backup_path}
        self.assertEqual(set(self.git(spider_remote, "ls-tree", "-r", "--name-only", "dev").splitlines()), expected_files)
        self.assertEqual(self.git(spider_remote, "show", "dev:latest"), NEW_ID)
        self.assertEqual(distribute.git(spider_remote, "show", f"dev:{backup_path}", binary=True).stdout, NEW_ORIGINAL)

        self.assertEqual(self.verify(), 1)
        self.assertEqual(self.mirror(), 0)
        self.assertEqual(self.verify(), 0)
        original = self.blog / BLOG_POSTS / NEW_FILE
        with patch.object(translate, "generate_translation", return_value=SimpleNamespace(text="<p>你好</p>")):
            self.assertIsNone(translate.process_single_file(original, model_name="gemini-4-hydrogen"))
        translated = original.read_bytes()
        self.assertIn(b'translation_model: "gemini-4-hydrogen"', translated)
        self.assertEqual(self.push_translations(), 0)
        self.assertEqual(self.mirror(), 0)
        self.assertEqual(self.remote_posts("astro", "dev", MIRROR_POSTS), {NEW_FILE: translated, "old.md": TRANSLATED})
        self.assertEqual(distribute.git(spider_remote, "show", f"dev:{backup_path}", binary=True).stdout, NEW_ORIGINAL)
        self.assertEqual(self.verify(), 0)

        before = self.commits(self.blog, "master"), self.commits(self.astro, "dev")
        self.assertEqual((self.merge({}), self.push_translations(), self.mirror()), (0, 0, 0))
        self.assertEqual((self.commits(self.blog, "master"), self.commits(self.astro, "dev")), before)

    def test_mirror_repairs_posts_from_earlier_runs_and_guards_deletions(self):
        self.commit(self.root / "blog-seed", BLOG_POSTS, {"missed.md": TRANSLATED})
        self.commit(self.root / "astro-seed", MIRROR_POSTS, {"gone-1.md": ORIGINAL, "gone-2.md": ORIGINAL})

        self.assertEqual(self.mirror("--prune", "--max-deletions", "1"), 1)
        self.assertEqual(sorted(self.remote_posts("astro", "dev", MIRROR_POSTS)), ["gone-1.md", "gone-2.md", "old.md"])

        self.assertEqual(self.mirror("--prune", "--max-deletions", "2"), 0)
        self.assertEqual(self.remote_posts("astro", "dev", MIRROR_POSTS), {"missed.md": TRANSLATED, "old.md": TRANSLATED})

    def test_rejected_push_is_reapplied_on_the_moved_branch(self):
        sync_posts, raced = distribute.sync_posts, []

        def racing_sync(*args, **kwargs):
            if not raced:
                raced.append(True)
                self.commit(self.root / "blog-seed", BLOG_POSTS, {"concurrent.md": ORIGINAL})
            return sync_posts(*args, **kwargs)

        with patch.object(distribute, "sync_posts", racing_sync):
            self.assertEqual(self.merge({"new.md": ORIGINAL}), 0)

        self.assertEqual(sorted(self.remote_posts("blog", "master", BLOG_POSTS)), ["concurrent.md", "new.md", "old.md"])

    def test_translation_does_not_overwrite_a_post_that_changed_remotely(self):
        self.merge({"a.md": ORIGINAL, "b.md": ORIGINAL})
        (self.blog / BLOG_POSTS / "a.md").write_bytes(TRANSLATED)
        (self.blog / BLOG_POSTS / "b.md").write_bytes(TRANSLATED)
        corrected = ORIGINAL.replace(b"original", b"corrected")
        self.commit(self.root / "blog-seed", BLOG_POSTS, {"b.md": corrected})

        self.assertEqual(self.push_translations(), 0)

        posts = self.remote_posts("blog", "master", BLOG_POSTS)
        self.assertEqual((posts["a.md"], posts["b.md"]), (TRANSLATED, corrected))

    def test_checkout_with_unpushed_work_is_left_alone(self):
        (self.blog / "notes.txt").write_text("local work")

        self.assertEqual(self.merge({"new.md": ORIGINAL}), 1)

        self.assertEqual((self.blog / "notes.txt").read_text(), "local work")
        self.assertNotIn("new.md", self.remote_posts("blog", "master", BLOG_POSTS))


if __name__ == "__main__":
    unittest.main()
