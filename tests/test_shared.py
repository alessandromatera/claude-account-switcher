import io
import json
import os
import shutil
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest import mock

from cas import cli, keychain, shared, syncing, transcripts
from cas.config import Config, Profile


class TwoMachines(unittest.TestCase):
    """Two homes with different usernames, one synced store (like a laptop and a desktop)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.homes = {"laptop": root / "Users" / "alice", "desktop": root / "Users" / "bob"}
        self.store = root / "synced-store"
        for h in self.homes.values():
            (h / ".claude" / "projects").mkdir(parents=True)
            (h / "code" / "Projects" / "X").mkdir(parents=True)
        self._saved = {k: os.environ.get(k) for k in ("HOME", "CAS_HOME", "CAS_HUB_DIR", "CAS_HUB_JSON")}
        self.settings = {"shared_store": str(self.store), "projects_root": "~/code"}

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    @contextmanager
    def on(self, name):
        os.environ["HOME"] = str(self.homes[name])
        for k in ("CAS_HOME", "CAS_HUB_DIR", "CAS_HUB_JSON"):
            os.environ.pop(k, None)
        with mock.patch.object(shared, "host", return_value=name):
            yield self.homes[name]

    def mem(self, name, project="Projects/X"):
        h = self.homes[name]
        key = transcripts.sanitize(str(h / "code" / project))
        d = h / ".claude" / "projects" / key / "memory"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def sync(self, name, **kw):
        with self.on(name):
            return shared.sync(self.settings, **kw)

    def test_memory_follows_the_project_across_machines(self):
        a, b = self.mem("laptop"), self.mem("desktop")
        (a / "MEMORY.md").write_text("- [A fact](a.md)\n")
        (a / "a.md").write_text("from laptop")
        (b / "MEMORY.md").write_text("- [B fact](b.md)\n")
        (b / "b.md").write_text("from desktop")
        (self.homes["laptop"] / ".claude" / "CLAUDE.md").write_text("# me\n")

        self.sync("laptop")
        self.assertEqual((self.store / "memory" / "Projects-X" / "a.md").read_text(), "from laptop")
        acts = self.sync("desktop")
        self.assertTrue(any("merged" in x for x in acts), acts)
        self.sync("laptop")

        for d in (a, b):
            self.assertEqual(sorted(p.name for p in d.iterdir()), ["MEMORY.md", "a.md", "b.md"])
            self.assertEqual(set((d / "MEMORY.md").read_text().splitlines()),
                             {"- [A fact](a.md)", "- [B fact](b.md)"})
        self.assertEqual((self.homes["desktop"] / ".claude" / "CLAUDE.md").read_text(), "# me\n")

        # deletion propagates
        (b / "a.md").unlink()
        self.sync("desktop")
        self.sync("laptop")
        self.assertFalse((a / "a.md").exists())
        # a no-op sync changes nothing
        self.assertEqual(self.sync("laptop"), [])

    def test_conflict_keeps_both_versions(self):
        a, b = self.mem("laptop"), self.mem("desktop")
        (a / "MEMORY.md").write_text("- [Note](note.md)\n")
        (a / "note.md").write_text("v1")
        self.sync("laptop")
        self.sync("desktop")
        (a / "note.md").write_text("laptop edit")
        (b / "note.md").write_text("desktop edit")
        os.utime(a / "note.md", (time.time() - 100, time.time() - 100))
        self.sync("desktop")
        acts = self.sync("laptop")
        self.assertTrue(any("edited on both" in x for x in acts), acts)
        self.assertEqual((a / "note.md").read_text(), "desktop edit")
        self.assertEqual((a / "note.conflict-laptop.md").read_text(), "laptop edit")
        self.assertIn("note.conflict-laptop.md", (a / "MEMORY.md").read_text())
        self.sync("desktop")
        self.assertEqual((b / "note.conflict-laptop.md").read_text(), "laptop edit")

    def _seed(self, n=8):
        a = self.mem("laptop")
        for i in range(n):
            (a / f"m{i}.md").write_text(f"memory {i}")
        self.sync("laptop")
        self.sync("desktop")
        return a, self.mem("desktop")

    def test_new_or_emptied_shared_folder_never_deletes_local_memory(self):
        a, b = self._seed()
        # pointed at a different (empty) folder
        self.settings["shared_store"] = str(self.store.parent / "other-store")
        acts = self.sync("laptop")
        self.assertTrue(any("folder changed" in x for x in acts), acts)
        self.assertEqual(len(list(a.glob("m*.md"))), 8)
        self.assertEqual(len(list((self.store.parent / "other-store" / "memory").rglob("m*.md"))), 8)
        # the shared folder wiped (sync client unlinked, folder deleted...)
        self.settings["shared_store"] = str(self.store)
        shutil.rmtree(self.store)
        self.sync("desktop")
        self.assertEqual(len(list(b.glob("m*.md"))), 8)
        self.assertEqual(len(list((self.store / "memory").rglob("m*.md"))), 8, "re-shared from this machine")

    def test_mass_disappearance_is_not_treated_as_deletion(self):
        a, b = self._seed()
        shared_dir = self.store / "memory" / "Projects-X"
        for i in range(6):
            (shared_dir / f"m{i}.md").unlink()
        acts = self.sync("laptop")
        self.assertTrue(any("vanished" in x for x in acts), acts)
        self.assertEqual(len(list(a.glob("m*.md"))), 8)
        self.assertEqual(len(list(shared_dir.glob("m*.md"))), 8, "pushed back")

    def test_a_wiped_claude_folder_never_deletes_from_the_shared_folder(self):
        def restart(h):  # Claude Code starts again on an empty ~/.claude
            (h / "projects" / "-new-project").mkdir(parents=True)
            (h / "projects" / "-new-project" / "x.jsonl").write_text("{}")
            (h / "settings.json").write_text("{}")

        for name, after in (("gone", lambda h: None), ("empty", lambda h: h.mkdir()), ("restarted", restart)):
            with self.subTest(name):
                a, h = self.mem("laptop"), self.homes["laptop"] / ".claude"
                (a / "MEMORY.md").write_text("- fact\n")
                (h / "CLAUDE.md").write_text("# me\n")
                for d in ("agents", "commands"):
                    (h / d).mkdir(exist_ok=True)
                    (h / d / "mine.md").write_text(d)
                self.sync("laptop")
                shutil.rmtree(h)
                after(h)
                acts = self.sync("laptop")
                self.assertTrue(any("wiped or replaced" in x for x in acts), acts)
                self.assertEqual((self.store / "user" / "CLAUDE.md").read_text(), "# me\n")
                self.assertEqual((h / "CLAUDE.md").read_text(), "# me\n", "restored here")
                self.assertEqual((h / "agents" / "mine.md").read_text(), "agents")
                self.assertEqual((a / "MEMORY.md").read_text(), "- fact\n")
                self.assertEqual(self.sync("laptop"), [], "and back to normal")

    def test_deleting_a_few_things_is_not_a_wiped_claude_folder(self):
        h = self.homes["laptop"] / ".claude"
        (self.mem("laptop") / "MEMORY.md").write_text("- fact\n")
        (h / "agents").mkdir()
        for f in ("CLAUDE.md", "settings.json", "agents/one.md"):
            (h / f).write_text("x")
        self.sync("laptop")
        (h / "CLAUDE.md").unlink()
        (h / "agents" / "one.md").unlink()
        self.sync("laptop")
        self.assertFalse((self.store / "user" / "CLAUDE.md").exists())
        self.assertFalse((self.store / "agents" / "one.md").exists())

    def test_shared_deletions_are_backed_up_on_both_machines(self):
        (self.mem("laptop") / "MEMORY.md").write_text("- a\n")
        (self.mem("laptop") / "a.md").write_text("a fact")
        (self.homes["laptop"] / ".claude" / "CLAUDE.md").write_text("# me\n")
        self.sync("laptop")
        self.sync("desktop")
        (self.mem("laptop") / "a.md").unlink()
        (self.homes["laptop"] / ".claude" / "CLAUDE.md").unlink()
        self.sync("laptop")
        self.sync("desktop")
        self.assertFalse((self.mem("desktop") / "a.md").exists())
        self.assertFalse((self.homes["desktop"] / ".claude" / "CLAUDE.md").exists())
        for name, h in self.homes.items():
            saved = [p.read_text() for p in (h / ".claude-accounts" / "backups").rglob("*") if p.is_file()]
            self.assertEqual(sorted(saved), ["# me\n", "a fact"], name)

    def test_removing_a_project_folder_does_not_delete_its_memory_everywhere(self):
        a = self.mem("laptop")
        (a / "MEMORY.md").write_text("- fact\n")
        (self.mem("laptop", "Projects/Y") / "MEMORY.md").write_text("- y\n")
        self.sync("laptop")
        shutil.rmtree(a.parent)  # e.g. to clear old conversations
        acts = self.sync("laptop")
        self.assertTrue(any("restored" in x for x in acts), acts)
        self.assertEqual((a / "MEMORY.md").read_text(), "- fact\n")
        self.assertTrue((self.store / "memory" / "Projects-X" / "MEMORY.md").exists())

    def test_files_that_became_symlinks_are_not_deleted_on_the_other_machine(self):
        h, dotfiles = self.homes["laptop"] / ".claude", self.homes["laptop"] / "dotfiles"
        (h / "agents").mkdir()
        dotfiles.mkdir()
        for f in ("CLAUDE.md", "agents/one.md"):
            (h / f).write_text("v1")
        self.sync("laptop")
        self.sync("desktop")
        for f in ("CLAUDE.md", "agents/one.md"):  # moved into a dotfiles folder
            shutil.move(str(h / f), str(dotfiles / Path(f).name))
            os.symlink(str(dotfiles / Path(f).name), str(h / f))
        self.sync("laptop")
        self.sync("desktop")
        d = self.homes["desktop"] / ".claude"
        self.assertEqual([(d / f).read_text() for f in ("CLAUDE.md", "agents/one.md")], ["v1", "v1"])
        # CLAUDE.md is still synced both ways, through the link
        (d / "CLAUDE.md").write_text("v2")
        self.sync("desktop")
        self.sync("laptop")
        self.assertTrue((h / "CLAUDE.md").is_symlink())
        self.assertEqual((dotfiles / "CLAUDE.md").read_text(), "v2")
        # a link whose target is away (unmounted disk) says nothing
        (dotfiles / "CLAUDE.md").rename(dotfiles / "away.md")
        self.sync("laptop")
        self.assertEqual((self.store / "user" / "CLAUDE.md").read_text(), "v2")

    def test_a_file_that_cannot_be_read_now_is_not_a_deletion(self):
        a, h = self.mem("laptop"), self.homes["laptop"] / ".claude"
        (a / "MEMORY.md").write_text("- a\n")
        (a / "a.md").write_text("a fact")
        (h / "CLAUDE.md").write_text("# me\n")
        self.sync("laptop")
        away = [self.store / "memory" / "Projects-X" / "a.md", self.store / "user" / "CLAUDE.md"]
        for p in away:  # like an online-only file while offline
            p.chmod(0)
        (a / "MEMORY.md").write_text("- a, edited\n")
        acts = self.sync("laptop")
        self.assertEqual(sum("can't be read" in x for x in acts), 2, acts)
        self.assertEqual((a / "a.md").read_text(), "a fact")
        self.assertEqual((h / "CLAUDE.md").read_text(), "# me\n")
        self.assertEqual((self.store / "memory" / "Projects-X" / "MEMORY.md").read_text(), "- a, edited\n",
                         "the others are still synced")
        for p in away:
            p.chmod(0o644)
        self.assertEqual(self.sync("laptop"), [])

    def test_icloud_placeholders_are_skipped(self):
        a, _ = self._seed(2)
        shared_dir = self.store / "memory" / "Projects-X"
        (shared_dir / "m0.md").rename(shared_dir / ".m0.md.icloud")
        acts = self.sync("laptop")
        self.assertTrue(any("iCloud" in x for x in acts), acts)
        self.assertTrue((a / "m0.md").exists())

    def test_an_evicted_shared_claude_md_is_not_a_deletion(self):
        h = self.homes["laptop"] / ".claude"
        (h / "CLAUDE.md").write_text("# me\n")
        self.sync("laptop")
        shared_md = self.store / "user" / "CLAUDE.md"
        shared_md.rename(shared_md.with_name(".CLAUDE.md.icloud"))
        acts = self.sync("laptop")
        self.assertTrue(any("iCloud" in x for x in acts), acts)
        self.assertEqual((h / "CLAUDE.md").read_text(), "# me\n")

    def test_projects_root_defaults_to_home(self):
        self.assertEqual(Config({}).settings["projects_root"], "~")

    def test_recorded_resets_are_shared_and_each_use_counted_once(self):
        from cas import resetlog

        for name in self.homes:
            with self.on(name):
                Config({"settings": self.settings}).save()
        acct = "acct-1"
        with self.on("laptop"):
            resetlog.set_count(acct, 4, "full", None)
        t = time.time()
        with self.on("desktop"):
            self.assertEqual(resetlog.merged(acct)["left"], 4, "recorded on the laptop, seen on the desktop")
            resetlog.note_use(acct, t + 50, t + 500)  # the desktop saw the drop late
        with self.on("laptop"):
            resetlog.note_use(acct, t + 100, t + 200)  # same reset, seen sooner
            self.assertEqual(resetlog.merged(acct)["left"], 3, "one reset, seen by both machines")
            resetlog.note_use(acct, t + 1000, t + 1100)  # a second one
        with self.on("desktop"):
            self.assertEqual(resetlog.merged(acct)["left"], 2)
            with mock.patch.object(resetlog.time, "time", return_value=t + 2000):
                resetlog.set_count(acct, 10, "full", None)  # re-read from claude.ai later: newest wins
        with self.on("laptop"):
            self.assertEqual(resetlog.merged(acct)["left"], 10)
        self.assertEqual(sorted(p.name for p in (self.store / "resets").iterdir()), ["desktop.json", "laptop.json"])

    def test_project_only_on_other_machine_is_created_here(self):
        (self.mem("laptop", "Projects/OnlyHere") / "MEMORY.md").write_text("- x\n")
        self.sync("laptop")
        self.sync("desktop")
        key = transcripts.sanitize(str(self.homes["desktop"] / "code" / "Projects/OnlyHere"))
        self.assertTrue((self.homes["desktop"] / ".claude" / "projects" / key / "memory" / "MEMORY.md").exists())

    def test_projects_outside_the_root_and_synced_skills_stay_local(self):
        h = self.homes["laptop"] / ".claude"
        (h / "projects" / "-tmp-elsewhere" / "memory").mkdir(parents=True)
        (h / "projects" / "-tmp-elsewhere" / "memory" / "MEMORY.md").write_text("private")
        (h / "skills" / "synced" / "org_acct").mkdir(parents=True)
        (h / "skills" / "synced" / "org_acct" / "SKILL.md").write_text("account-managed")
        (h / "skills" / "mine").mkdir(parents=True)
        (h / "skills" / "mine" / "SKILL.md").write_text("my skill")
        target = self.homes["laptop"] / "code" / "Projects" / "tone"
        target.mkdir()
        os.symlink(str(target), str(h / "skills" / "tone"))
        (self.homes["desktop"] / "code" / "Projects" / "tone").mkdir()
        self.sync("laptop")
        self.assertFalse((self.store / "skills" / "synced").exists())
        self.assertFalse(any("elsewhere" in str(p) for p in self.store.rglob("*")))
        self.sync("desktop")
        fh = self.homes["desktop"] / ".claude"
        self.assertEqual((fh / "skills" / "mine" / "SKILL.md").read_text(), "my skill")
        self.assertTrue((fh / "skills" / "tone").is_symlink())
        self.assertEqual(os.path.realpath(fh / "skills" / "tone"),
                         os.path.realpath(self.homes["desktop"] / "code" / "Projects" / "tone"))

    def _linked_skill(self):
        """A skill folder in code/, linked on both machines; returns the two links."""
        links = {}
        for name, h in self.homes.items():
            (h / "code" / "tone").mkdir()
            (h / "code" / "tone" / "SKILL.md").write_text(f"on {name}")
            (h / ".claude" / "skills").mkdir()
            links[name] = h / ".claude" / "skills" / "tone"
        links["laptop"].symlink_to(self.homes["laptop"] / "code" / "tone")
        for name in ("laptop", "desktop", "laptop"):
            self.sync(name)
        self.assertTrue(links["desktop"].is_symlink())
        return links["laptop"], links["desktop"]

    def test_a_deleted_skill_link_stays_deleted_on_both_machines(self):
        a, b = self._linked_skill()
        a.unlink()
        self.sync("laptop")
        self.assertFalse(a.is_symlink())
        acts = self.sync("desktop")
        self.assertTrue(any("skills/tone: link removed" in x for x in acts), acts)
        self.assertFalse(b.is_symlink())
        self.assertTrue((self.homes["desktop"] / "code" / "tone" / "SKILL.md").exists(), "only the link goes")
        self.assertEqual(self.sync("laptop") + self.sync("desktop"), [])
        base = self.homes["laptop"] / ".claude-accounts" / "shared-base" / "skills-links.json"
        self.assertEqual(json.loads(base.read_text()), {})
        b.symlink_to(self.homes["desktop"] / "code" / "tone")  # and can be made again
        self.sync("desktop")
        self.sync("laptop")
        self.assertTrue(a.is_symlink())

    def test_skill_links_this_machine_cannot_have_are_kept_for_the_others(self):
        a, b = self._linked_skill()
        (self.homes["laptop"] / "code" / "extra").mkdir()
        a.with_name("extra").symlink_to(self.homes["laptop"] / "code" / "extra")
        self.sync("laptop")
        self.sync("desktop")  # has no code/extra: not linked, and not a deletion either
        self.sync("laptop")
        self.assertTrue(a.with_name("extra").is_symlink())
        # another projects_root, where the link has no path: not a deletion
        self.settings["projects_root"] = "~/elsewhere"
        self.sync("desktop")
        self.settings["projects_root"] = "~/code"
        self.sync("laptop")
        self.assertTrue(a.is_symlink())

    def test_a_missing_or_damaged_link_list_deletes_no_links(self):
        a, b = self._linked_skill()
        manifest = self.store / "skills-links.json"
        for text in (None, "{half", "[]"):
            manifest.unlink() if text is None else manifest.write_text(text)
            self.sync("laptop")
            self.assertTrue(a.is_symlink(), text)
        manifest.unlink()
        a.unlink()
        b.unlink()
        self.sync("desktop")  # gone everywhere: nothing left to remember
        self.assertEqual(json.loads((self.homes["desktop"] / ".claude-accounts" / "shared-base" /
                                     "skills-links.json").read_text()), {})
        b.symlink_to(self.homes["desktop"] / "code" / "tone")
        self.sync("desktop")
        self.assertEqual(json.loads(manifest.read_text()), {"tone": "tone"}, "written again from this machine")

    def _relink(self, name, skill):
        h = self.homes[name]
        (h / "code" / skill).mkdir(exist_ok=True)
        link = h / ".claude" / "skills" / skill
        link.symlink_to(h / "code" / skill)
        return link

    def test_links_made_on_two_machines_at_once_both_survive(self):
        """The list is one file: a sync client keeps one machine's version and drops the other's."""
        self._linked_skill()
        manifest = self.store / "skills-links.json"
        before = manifest.read_text()
        foo = self._relink("laptop", "foo")
        self.sync("laptop")
        manifest.write_text(before)  # the desktop hasn't received the laptop's version...
        bar = self._relink("desktop", "bar")
        self.sync("desktop")  # ...and the one it writes wins
        self.sync("laptop")
        self.assertTrue(foo.is_symlink(), "nobody removed it")
        self.sync("desktop")
        self.assertTrue(bar.is_symlink())
        self.assertEqual(sorted(json.loads(manifest.read_text())), ["bar", "foo", "tone"])

    def test_a_link_deletion_survives_an_older_list(self):
        a, b = self._linked_skill()
        manifest = self.store / "skills-links.json"
        before = manifest.read_text()
        a.unlink()
        self.sync("laptop")
        manifest.write_text(before)
        self.sync("desktop")
        self.sync("laptop")
        self.assertFalse(a.is_symlink())
        self.assertFalse(b.is_symlink())
        self.assertEqual(json.loads(manifest.read_text()), {})

    def test_a_link_replaced_by_a_real_skill_keeps_both_project_folders_untouched(self):
        a, b = self._linked_skill()
        a.unlink()
        a.mkdir()
        (a / "SKILL.md").write_text("now a copy")
        self.sync("laptop")
        self.sync("desktop")
        self.assertFalse(b.is_symlink())
        self.assertEqual((b / "SKILL.md").read_text(), "now a copy")
        self.assertEqual((self.homes["desktop"] / "code" / "tone" / "SKILL.md").read_text(), "on desktop")
        self.sync("laptop")
        self.assertEqual((a / "SKILL.md").read_text(), "now a copy")

    def test_cas_sync_moves_an_edit_between_an_account_and_the_other_machine_at_once(self):
        from cas import profiles as prof

        md = {}
        for name, h in self.homes.items():
            with self.on(name):
                cfg = Config({"settings": self.settings})
                p = Profile(name="work", config_dir=h / ".claude-accounts" / "profiles" / "work")
                prof.create_dir(p)
                cfg.put(p)
                cfg.save()
                md[name] = p.dir / "CLAUDE.md"

        def cas_sync(name):
            with self.on(name), mock.patch.object(keychain, "settle", return_value=(None, [])), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(["sync"]), 0)
            return out.getvalue()

        md["laptop"].write_text("# edited in work on the laptop\n")
        cas_sync("laptop")
        cas_sync("desktop")
        self.assertEqual(md["desktop"].read_text(), "# edited in work on the laptop\n")
        self.assertIn("everything in sync", cas_sync("desktop"))

    def test_quick_hook_sync_only_touches_that_project(self):
        a = self.mem("laptop")
        other = self.mem("laptop", "Projects/Y")
        (a / "MEMORY.md").write_text("x")
        (other / "MEMORY.md").write_text("y")
        self.sync("laptop", quick=True, only_key=a.parent.name)
        self.assertTrue((self.store / "memory" / "Projects-X" / "MEMORY.md").exists())
        self.assertFalse((self.store / "memory" / "Projects-Y").exists())

    def test_hooks_install_remove_and_hook_entry_point_is_silent(self):
        with self.on("laptop") as h:
            settings = h / ".claude" / "settings.json"
            settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}))
            self.assertIn("installed", syncing.set_share_hooks(True))
            data = json.loads(settings.read_text())
            self.assertEqual(len(data["hooks"]["Stop"]), 2)
            self.assertIn("sync --hook --quick", data["hooks"]["Stop"][1]["hooks"][0]["command"])
            self.assertIn("SessionStart", data["hooks"])
            self.assertTrue(syncing.share_hooks_installed())
            self.assertIn("already", syncing.set_share_hooks(True))
            syncing.set_share_hooks(False)
            data = json.loads(settings.read_text())
            self.assertEqual(data["hooks"], {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]})

            cfg = Config({"settings": self.settings})
            (self.mem("laptop") / "MEMORY.md").write_text("z")
            with mock.patch("sys.stdin", io.StringIO(json.dumps({"transcript_path": "/x/y.jsonl", "cwd": "/"}))), \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(syncing.hook_sync(cfg, quick=False), 0)
            self.assertEqual(out.getvalue(), "", "SessionStart output would be injected into the conversation")
            self.assertTrue((self.store / "memory" / "Projects-X" / "MEMORY.md").exists())


if __name__ == "__main__":
    unittest.main()
